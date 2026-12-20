"""Held-out, hand-graded evaluation.

The keyword-labelled question set measures agreement with a heuristic, and it
was tuned against. This module measures the outputs themselves instead:

1. Sample random code windows from the whole corpus, with no filtering by label,
   leaving out any window owned by a commit the tuned question sets used.
2. Run every system on them: the agent, the no-model baseline, and a system
   that always abstains.
3. Write a grading page. A person first decides, from the full history alone,
   whether a reason is recorded; only then are the answers shown, blind and
   shuffled, to be marked.
4. Score the marks: answer precision, missed-reason rate and abstention
   accuracy per system, each with a 95% Wilson interval.
"""
import csv
import glob
import json
import math
import random
from pathlib import Path

from .ingest import git
from .retrieve import Evidence, blame_detail, blame_lines, change_for

WINDOW = 8              # lines per question: about one block of code
MIN_CODE_LINES = 4      # a window needs some code in it, not just blanks and comments
CONTEXT = 4             # lines shown around the window, to make it readable
MARKS = ("correct", "what_only", "wrong_lines", "wrong")
SYSTEMS = ("agent", "agent_v3", "baseline", "always_abstain")   # scored when present
QUESTION_TEXT = "Why is the code at {path} lines {start}-{end} written this way?"


def tuned_questions(reports_root="reports"):
    """The exact windows and gold commits every earlier question set used.

    Returns ({(repo, path): [(start, end)]}, {gold shas}).
    """
    windows, shas = {}, set()
    for path in glob.glob(f"{reports_root}/*/traces/*.json"):
        try:
            data = json.loads(Path(path).read_text())
        except ValueError:
            continue
        # eval traces carry a question; earlier hold-out traces carry a window,
        # and both count as seen, so a fresh test set never repeats either.
        q = data.get("question") or data.get("window")
        if not q:
            continue
        windows.setdefault((q["repo"], q["path"]), set()).add((q["start"], q["end"]))
        if q.get("gold_sha"):
            shas.add(q["gold_sha"])
    return windows, shas


def reuse_windows(run_dir):
    """The windows an earlier hold-out run drew, to re-run a changed agent on them."""
    return [json.loads(Path(p).read_text())["window"]
            for p in sorted(glob.glob(f"{run_dir}/traces/*.json"))]


def _tracked(repo_path, paths):
    return [f for f in git(repo_path, "ls-files", *[f"{p}/*.py" for p in paths]).splitlines()
            if "/tests/" not in f and "/test_" not in f]


def _is_code(line):
    text = line.strip()
    return bool(text) and not text.startswith("#")


def sample_windows(repo, repo_path, paths, count, rng, tuned, ignore_revs=()):
    """Random code windows, uniform over the repository's surviving lines.

    A window is skipped when it has too little code, overlaps a window already
    drawn, or overlaps the lines of a question an earlier run used. A window
    owned by a commit that was some earlier question's gold commit is kept, not
    skipped: large commits own much of the code, so dropping them would bias
    the sample toward small commits. It is flagged instead, so the scores can be
    split by it.
    """
    tuned_windows, tuned_golds = tuned
    files = []
    for path in _tracked(repo_path, paths):
        lines = git(repo_path, "show", f"HEAD:{path}").splitlines()
        if len(lines) >= WINDOW:
            files.append((path, lines))
    weights = [len(lines) for _, lines in files]
    picked, taken, skipped = [], {}, {"too_little_code": 0, "overlap": 0, "tuned_question": 0}
    attempts = 0
    while len(picked) < count and attempts < count * 50:
        attempts += 1
        path, lines = rng.choices(files, weights=weights)[0]
        start = rng.randint(1, len(lines) - WINDOW + 1)
        end = start + WINDOW - 1
        if sum(1 for line in lines[start - 1:end] if _is_code(line)) < MIN_CODE_LINES:
            skipped["too_little_code"] += 1
            continue
        if any(start <= e and s <= end for s, e in taken.get(path, [])):
            skipped["overlap"] += 1
            continue
        if any(start <= e and s <= end for s, e in tuned_windows.get((repo, path), ())):
            skipped["tuned_question"] += 1
            continue
        owners = blame_lines(repo_path, path, start, end, ignore_revs)
        taken.setdefault(path, []).append((start, end))
        picked.append({"id": f"{repo.split('/')[1]}-{path.rsplit('/', 1)[-1][:-3]}-{start}",
                       "repo": repo, "path": path, "start": start, "end": end,
                       "owners": [sha for sha, _ in owners],
                       "seen_commit": any(sha in tuned_golds for sha, _ in owners)})
    return picked, skipped


def history(store, repo, allowed, repo_path, question, ignore_revs=(), full=True):
    """The full recorded history for a window, for the grader.

    With `full`, each commit also carries its linked issues (with the tier the
    agent would give them) and the diff hunk that produced these lines.
    """
    rows = []
    owners, origins = blame_detail(repo_path, question["path"], question["start"],
                                   question["end"], ignore_revs)
    linker = Evidence(store, repo, allowed, owners, origins=origins, repo_path=repo_path,
                      features={"issues"})
    for sha, owned in owners:
        commit = store.commit(repo, sha, allowed) or {}
        pr = store.pr_check(repo, sha, allowed)
        talk = store.discussions(repo, sha, allowed)
        rows.append({
            "sha": sha, "lines_owned": owned,
            "date": (commit.get("authored") or "")[:10],
            "subject": commit.get("subject") or "(commit not in the store)",
            "body": commit.get("body") or "",
            "pull": pr["pull"] if pr else None, "pr_checked": pr is not None,
            "pr_body": "\n\n".join(d["body"] or "" for d in talk if d["source"] == "pr_body"),
            "reviews": [{"author": d["author"], "body": d["body"] or ""}
                        for d in talk if d["source"] not in ("pr_body", "issue")],
        })
        if full and commit:
            rows[-1]["issues"] = [{"number": i["number"], "tier": i["tier"], "link": i["link"],
                                   "body": i["text"].split("\n", 1)[-1]}
                                  for i in linker.linked_issues(sha)]
            rows[-1]["change"] = change_for(repo_path, sha, origins[sha]) if sha in origins else ""
    return rows


def code_with_context(repo_path, question):
    """Numbered source lines, with a few lines of context either side."""
    lines = git(repo_path, "show", f"HEAD:{question['path']}").splitlines()
    first = max(1, question["start"] - CONTEXT)
    last = min(len(lines), question["end"] + CONTEXT)
    return [{"n": n, "text": lines[n - 1],
             "asked": question["start"] <= n <= question["end"]}
            for n in range(first, last + 1)]


def blind_outputs(question_id, results, seed=2026):
    """Distinct answers under shuffled letters, plus the key that unblinds them.

    Abstentions are not shown: whether abstaining was right follows from the
    grader's own step-one call, so they need no mark. Identical answers are shown
    once, so the grader marks each distinct answer once.
    """
    groups = {}
    for system, result in results.items():
        if result["kind"] != "answer":
            continue
        quotes = [{"sha": c["sha"][:8], "quote": c["quote"]} for c in result["citations"]]
        key = json.dumps([result["text"], quotes])
        groups.setdefault(key, {"text": result["text"], "quotes": quotes, "systems": []})
        groups[key]["systems"].append(system)
    shown = list(groups.values())
    random.Random(f"{seed}-{question_id}").shuffle(shown)
    letters = "ABCDEFG"
    page = [{"letter": letters[i], "text": g["text"], "quotes": g["quotes"]}
            for i, g in enumerate(shown)]
    key = {letters[i]: g["systems"] for i, g in enumerate(shown)}
    return page, key


def wilson(hits, total, z=1.96):
    """95% Wilson score interval for a proportion; None when nothing was measured."""
    if not total:
        return None
    p = hits / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return {"value": round(p, 3), "low": round(max(0, centre - half), 3),
            "high": round(min(1, centre + half), 3), "n": total, "hits": hits}


def read_grades(path):
    """Grades exported from the page, keyed by question id."""
    with open(path, newline="") as handle:
        return {row["id"]: row for row in csv.DictReader(handle)}


def score_grades(key, grades):
    report = _score(key, grades)
    # Windows owned by a commit an earlier question set used, against the rest:
    # if the agent does clearly better on the first group, tuning leaked into it.
    for name, seen in (("seen_commits", True), ("unseen_commits", False)):
        subset = {q: k for q, k in key.items() if bool(k.get("seen_commit")) == seen}
        part = _score(subset, grades)
        report[name] = {"graded": part["graded"],
                        "agent": {m: part["systems"]["agent"][m] for m in
                                  ("answer_precision", "missed_reason_rate",
                                   "abstention_accuracy")}}
    return report


def _score(key, grades):
    """Turn the grader's marks into per-system rates with confidence intervals.

    reason prevalence    share of graded windows whose history records a reason
    answer precision     share of a system's answers marked correct
    reason recall        share of windows with a reason where the system answered correctly
    missed reason        share of windows with a reason where the system abstained
    abstention accuracy  share of windows without a reason where the system abstained
    """
    graded = {qid: g for qid, g in grades.items()
              if qid in key and g.get("reason") in ("yes", "no")}
    unsure = sum(1 for g in grades.values() if g.get("reason") == "unsure")
    report = {"graded": len(graded), "unsure": unsure, "questions": len(key),
              "reason_prevalence": wilson(sum(1 for g in graded.values()
                                              if g["reason"] == "yes"), len(graded)),
              "systems": {}}
    present = {s for k in key.values() for s in k.get("kinds", {})} or set(SYSTEMS)
    for system in [s for s in SYSTEMS if s in present]:
        answers, correct, marks = 0, 0, {m: 0 for m in MARKS}
        with_reason = without_reason = recall_hits = missed = abstained_right = 0
        unmarked = 0
        for qid, grade in graded.items():
            letters = [l for l, systems in key[qid]["letters"].items() if system in systems]
            mark = grade.get(letters[0], "") if letters else None
            if letters and mark not in MARKS:
                unmarked += 1
                continue
            if letters:
                answers += 1
                marks[mark] += 1
                correct += mark == "correct"
            if grade["reason"] == "yes":
                with_reason += 1
                recall_hits += bool(letters) and mark == "correct"
                missed += not letters
            else:
                without_reason += 1
                abstained_right += not letters
        report["systems"][system] = {
            "answers": answers, "marks": marks, "unmarked_answers": unmarked,
            "answer_precision": wilson(correct, answers),
            "reason_recall": wilson(recall_hits, with_reason),
            "missed_reason_rate": wilson(missed, with_reason),
            "abstention_accuracy": wilson(abstained_right, without_reason),
        }
    return report


def write_page(path, items, template_path):
    """Embed the grading data in the page template, safely for a script tag."""
    data = json.dumps(items).replace("</", "<\\/")
    html = Path(template_path).read_text().replace("/*__DATA__*/[]", data)
    Path(path).write_text(html)
