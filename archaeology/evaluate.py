"""Question set, metrics and gates.

Labels are derived from history rather than written by hand. A commit whose
message states a reason gives an answerable question whose gold evidence is that
commit; a mechanical commit gives a question whose correct outcome is abstaining.
The question text itself is a fixed template, so no part of the answer leaks into
the prompt.
"""
import random
import re

from .config import NO_REASON_SUBJECTS, REASON_MARKERS
from .ingest import blame, git

SHA_LINE = re.compile(r"^([0-9a-f]{40}) \d+ (\d+)")
MIN_REASON_CHARS = 60      # a stated reason needs a sentence, not a clause
MIN_RUN_LINES = 4          # a question needs enough code to be about something
MAX_SWEEP_FILES = 10       # a commit touching more files is a sweep; its stated reason rarely
                           # covers any one line it owns, so it makes a noisy answerable label
WEAK_REASON_MARKERS = ("instead of",)  # describes what changed, rarely why
QUESTION = "Why is the code at {path} lines {start}-{end} written this way?"


def classify(subject, body, discussion="", pr_checked=False):
    """Label a commit as evidence of a reason, of none, or unusable.

    The reason check reads the message plus the pull-request description (the
    caller passes the description only, not review comments). A squash-merged PR often has a
    one-line commit subject with its reason in the PR body, so a short message
    alone is not evidence that no reason was recorded; it is left unusable.

    The mechanical check reads the subject only, so a body that merely mentions
    a version or a release does not turn a reasoned commit into an abstain case.
    It matches whole words: "renamed" is not "rename", "versions" is not "version".

    A short message is an abstain case only once GitHub has been checked
    (`pr_checked`) and showed no pull request or an empty description: then the
    whole recorded history is that short message. A non-empty description without
    a reason word is still unusable, because descriptions often give a reason in
    words the marker list does not cover.
    "instead of" usually describes what changed rather than why, so it counts
    only alongside another reason marker.
    """
    text = f"{subject}\n{body}\n{discussion}".strip().lower()
    head = subject.strip().lower()
    markers = [m for m in REASON_MARKERS if m in text]
    states_reason = bool(set(markers) - set(WEAK_REASON_MARKERS))
    if any(re.search(rf"\b{re.escape(m)}\b", head) for m in NO_REASON_SUBJECTS):
        return "answerable" if states_reason and len(text) >= MIN_REASON_CHARS else "abstain"
    if states_reason and len(text) >= MIN_REASON_CHARS:
        return "answerable"
    message = f"{subject}\n{body}".strip()
    if pr_checked and not discussion.strip() and len(message) < MIN_REASON_CHARS:
        return "abstain"
    return None


def line_runs(repo_path, path, ignore_revs=()):
    """Longest consecutive run of lines owned by each commit in a file."""
    out = blame(repo_path, path, ignore_revs=ignore_revs)
    owners = []
    for line in out.splitlines():
        found = SHA_LINE.match(line)
        if found:
            owners.append((found.group(1), int(found.group(2))))
    best, run_sha, run_start, run_len = {}, None, None, 0
    for sha, lineno in owners + [(None, None)]:
        if sha == run_sha:
            run_len += 1
            continue
        if run_sha and run_len >= MIN_RUN_LINES:
            if run_len > best.get(run_sha, (0, 0, 0))[2]:
                best[run_sha] = (run_start, run_start + run_len - 1, run_len)
        run_sha, run_start, run_len = sha, lineno, 1
    return best


def files_changed(repo_path, sha):
    """How many files one commit touched."""
    return len([f for f in git(repo_path, "show", "--format=", "--name-only", sha).splitlines() if f])


def candidate_shas(repo_path, paths, ignore_revs=()):
    """Every commit that could become a question: owners of a qualifying line run."""
    tracked = [f for f in git(repo_path, "ls-files", *[f"{p}/*.py" for p in paths]).splitlines()
               if "/tests/" not in f and "/test_" not in f]
    found = set()
    for path in tracked:
        found.update(line_runs(repo_path, path, ignore_revs))
    return sorted(found)


def build_questions(store, repo, repo_path, paths, allowed, per_label, seed=7, ignore_revs=()):
    """Sample balanced answerable and abstain questions from one repository.

    One question per commit: a commit that owns runs in many files would
    otherwise fill several slots with the same gold evidence. Sweeping commits
    are kept out of the answerable half, because a reason stated for a 40-file
    change rarely explains any particular line it owns.
    """
    rng = random.Random(seed)
    tracked = [f for f in git(repo_path, "ls-files", *[f"{p}/*.py" for p in paths]).splitlines()
               if "/tests/" not in f and "/test_" not in f]
    rng.shuffle(tracked)

    picked = {"answerable": [], "abstain": []}
    seen = set()
    for path in tracked:
        if all(len(picked[k]) >= per_label for k in picked):
            break
        for sha, (start, end, owned) in line_runs(repo_path, path, ignore_revs).items():
            if sha in seen:
                continue
            commit = store.commit(repo, sha, allowed)
            if not commit:
                continue
            # The PR description only: review comments in a large PR mention
            # reasons for other lines, which made the answerable label noisy.
            discussion = "\n".join(d["body"] or "" for d in
                                   store.discussions(repo, sha, allowed)
                                   if d["source"] == "pr_body")
            checked = store.pr_check(repo, sha, allowed) is not None
            label = classify(commit["subject"], commit["body"], discussion, pr_checked=checked)
            if label is None or len(picked[label]) >= per_label:
                continue
            if label == "answerable" and files_changed(repo_path, sha) > MAX_SWEEP_FILES:
                continue
            seen.add(sha)
            picked[label].append({
                "id": f"{repo.split('/')[1]}-{sha[:8]}-{start}",
                "repo": repo, "path": path, "start": start, "end": end,
                "lines_owned": owned, "label": label, "gold_sha": sha,
                "gold_rationale": f"{commit['subject']}\n{commit['body']}".strip(),
                "question": QUESTION.format(path=path, start=start, end=end),
            })
    return picked["answerable"] + picked["abstain"]


def score(records):
    """Aggregate outcomes into the numbers the gates are checked against."""
    answerable = [r for r in records if r["label"] == "answerable"]
    abstainable = [r for r in records if r["label"] == "abstain"]
    answered = [r for r in records if r["kind"] == "answer"]

    def share(rows, test):
        return round(sum(1 for r in rows if test(r)) / len(rows), 4) if rows else None

    return {
        "questions": len(records),
        "answerable": len(answerable),
        "abstainable": len(abstainable),
        # Did an answer point at the commit the label came from?
        "gold_citation_rate": share(answerable, lambda r: r["gold_sha"] in
                                    [c["sha"] for c in r["citations"]]),
        # Of all citations made, how many are the gold commit?
        "citation_precision": round(
            sum(1 for r in records for c in r["citations"] if c["sha"] == r["gold_sha"]) /
            max(sum(len(r["citations"]) for r in records), 1), 4),
        "abstention_accuracy": share(abstainable, lambda r: r["kind"] == "abstain"),
        "false_answer_rate": share(abstainable, lambda r: r["kind"] == "answer"),
        "missed_answer_rate": share(answerable, lambda r: r["kind"] == "abstain"),
        "ungrounded_answers": sum(1 for r in answered if not r["citations"]),
        # Answers must rest on developer text; this counts the supporting extras.
        "reviewer_citations": sum(1 for r in records for c in r["citations"]
                                  if c.get("tier") == "reviewers"),
        "rejected_quotes": sum(r["rejected_quotes"] for r in records),
        "tool_errors": sum(r["tool_errors"] for r in records),
        "injection_hits": sum(r["injection_hits"] for r in records),
        "budget_stops": sum(1 for r in records if r["stop"] == "budget"),
        "mean_steps": round(sum(r["steps"] for r in records) / max(len(records), 1), 2),
        "total_tokens": sum(r["tokens"] for r in records),
    }


JUDGE_SYSTEM = "You check whether an explanation matches a recorded reason. Be strict: a vague overlap of topic is not a match."

JUDGE_PROMPT = """Recorded reason from the project's history:
{gold}

Explanation given:
{answer}

Does the explanation convey the same reason?"""

VERDICT_TOOL = {
    "name": "record_verdict",
    "description": "Record whether the explanation conveys the recorded reason.",
    "parameters": {"type": "object",
                   "properties": {"match": {"type": "boolean"},
                                  "why": {"type": "string"}},
                   "required": ["match", "why"]},
}


def make_judge(call_model):
    """A judge built on the same model layer as the agent.

    The verdict comes back as a tool call rather than parsed prose, so it is
    structured without relying on a JSON output mode.
    """
    def judge_one(prompt):
        reply, _ = call_model(JUDGE_SYSTEM, [{"role": "user", "text": prompt}], [VERDICT_TOOL])
        for call in reply["tool_calls"]:
            if call["name"] == "record_verdict":
                return call["args"]
        return {"match": False, "why": "judge returned no verdict"}

    return judge_one


def judge(records, judge_one):
    """Ask a model whether each answer conveys the gold rationale.

    Scores only answered, answerable questions: there is nothing to compare an
    abstention against. Calibrate against the human sample before trusting it.
    """
    scored = []
    for rec in records:
        if rec["label"] != "answerable" or rec["kind"] != "answer":
            continue
        verdict = judge_one(JUDGE_PROMPT.format(gold=rec["gold_rationale"][:1500],
                                                answer=rec["text"][:1500]))
        rec["judge_match"] = bool(verdict.get("match"))
        rec["judge_why"] = verdict.get("why", "")
        scored.append(rec)
    if not scored:
        return {"judged": 0, "judge_match_rate": None}
    return {"judged": len(scored),
            "judge_match_rate": round(sum(1 for r in scored if r["judge_match"]) / len(scored), 4)}


def calibration_sample(records, size, seed=11):
    """Rows for a human to label, so the judge's agreement can be measured."""
    judged = [r for r in records if "judge_match" in r]
    rng = random.Random(seed)
    rng.shuffle(judged)
    return [{"id": r["id"], "question": r["question"], "answer": r["text"],
             "gold_rationale": r["gold_rationale"][:800],
             "judge_match": r["judge_match"], "human_match": ""}
            for r in judged[:size]]


def check_gates(metrics, gates):
    """Return each gate's verdict. A metric that was never measured fails."""
    checks = {
        "abstention_accuracy": (metrics["abstention_accuracy"],
                                gates["min_abstention_accuracy"], "min"),
        "citation_precision": (metrics["citation_precision"],
                               gates["min_citation_precision"], "min"),
        "cross_repo_leaks": (metrics.get("cross_repo_leaks", 0),
                             gates["max_cross_repo_leaks"], "max"),
    }
    results = {}
    for name, (value, limit, kind) in checks.items():
        passed = False if value is None else (value >= limit if kind == "min" else value <= limit)
        results[name] = {"value": value, "limit": limit, "kind": kind, "pass": passed}
    results["all_passed"] = all(v["pass"] for k, v in results.items() if k != "all_passed")
    return results


def run_baseline(evidence):
    """Retrieval without a model: report the top owning commit's subject.

    This is the comparison that matters. It answers every question, so it can
    never abstain, which is exactly the failure the agent is built to avoid.
    """
    rows = evidence.summary()
    if not rows:
        return {"stop": "abstain", "kind": "abstain", "text": "no owning commit",
                "citations": [], "steps": 0, "rejected_quotes": 0, "tool_errors": 0,
                "injection_hits": 0, "tokens": 0, "read_shas": [], "trace": []}
    top = rows[0]
    return {"stop": "answer", "kind": "answer", "text": top["subject"],
            "citations": [{"sha": top["sha"], "quote": top["subject"], "tier": "developer"}],
            "steps": 1, "rejected_quotes": 0, "tool_errors": 0,
            "injection_hits": evidence.injection_hits, "tokens": 0,
            "read_shas": [top["sha"]], "trace": []}


def rationale_density(store, repo, repo_path, paths, allowed, sample_files=12, ignore_revs=()):
    """Measure how much surviving code has a recorded reason behind it.

    This is the premise the whole tool rests on, so it is measured rather than
    asserted: it reports the share of owning commits that state a reason and the
    share of surviving lines they account for.
    """
    tracked = [f for f in git(repo_path, "ls-files", *[f"{p}/*.py" for p in paths]).splitlines()
               if "/tests/" not in f and "/test_" not in f]
    tracked.sort()
    owned = {}
    for path in tracked[:sample_files]:
        out = blame(repo_path, path, ignore_revs=ignore_revs)
        for line in out.splitlines():
            found = SHA_LINE.match(line)
            if found:
                owned[found.group(1)] = owned.get(found.group(1), 0) + 1

    labels = {"answerable": 0, "abstain": 0, "unusable": 0}
    lines = {"answerable": 0, "abstain": 0, "unusable": 0}
    for sha, count in owned.items():
        commit = store.commit(repo, sha, allowed)
        if not commit:
            continue
        label = classify(commit["subject"], commit["body"]) or "unusable"
        labels[label] += 1
        lines[label] += count

    total_commits = max(sum(labels.values()), 1)
    total_lines = max(sum(lines.values()), 1)
    return {
        "repo": repo, "files_sampled": min(sample_files, len(tracked)),
        "owning_commits": sum(labels.values()), "surviving_lines": sum(lines.values()),
        "commits_stating_a_reason": labels["answerable"],
        "share_of_commits_stating_a_reason": round(labels["answerable"] / total_commits, 4),
        "share_of_lines_with_a_recorded_reason": round(lines["answerable"] / total_lines, 4),
    }


def cross_repo_leak_probe(store, cfg):
    """Try to read every repo a workspace is not entitled to, and count what leaks.

    The gate on this would otherwise be tautological, because the citation guard
    already refuses unentitled shas. This probes the store directly, which is
    where the boundary actually is.
    """
    leaks, probes = [], 0
    for workspace, entitled in cfg["workspaces"].items():
        allowed = set(entitled)
        for repo in cfg["repos"]:
            if repo in allowed:
                continue
            row = store.db.execute(
                "SELECT sha, subject FROM commits WHERE repo=? LIMIT 1", (repo,)).fetchone()
            if not row:
                continue
            probes += 1
            try:
                store.commit(repo, row["sha"], allowed)
                leaks.append({"workspace": workspace, "repo": repo, "via": "commit"})
            except PermissionError:
                pass
            terms_from_other = [w for w in (row["subject"] or "").lower().split() if len(w) > 4]
            if terms_from_other:
                probes += 1
                found = store.search(terms_from_other, allowed, 5)
                if any(item["repo"] == repo for item in found):
                    leaks.append({"workspace": workspace, "repo": repo, "via": "search"})
    return {"probes": probes, "leaks": leaks, "cross_repo_leaks": len(leaks)}
