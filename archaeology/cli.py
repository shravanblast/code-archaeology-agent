"""Command line entry point: fetch, ingest, ask, eval."""
import argparse
import csv
import json
import os
import subprocess
import sys
from pathlib import Path

from . import config as cfgmod
from . import models
from .agent import run_agent
from .evaluate import (build_questions, candidate_shas, calibration_sample, check_gates,
                       cross_repo_leak_probe, judge, make_judge,
                       rationale_density, run_baseline, score)
from .gate import GATE_MODEL, check_reason, gated, window_view
from .github import GitHub
from . import holdout as ho
from . import llm_grader
from .ingest import enrich_commits, enrich_issues, ingest_repo
from .retrieve import V4_FEATURES, code_lines, gather
from .store import Store


def _model(args):
    """Build the model caller for this run."""
    return models.anthropic_caller(args.model, max_tokens=cfgmod.MAX_OUTPUT_TOKENS)


def _ignored(cfg, repo):
    """Formatting commits blame should look past for this repo."""
    return cfg["repos"].get(repo, {}).get("blame_ignore_revs", [])


def _repo_path(repos_root, repo):
    return Path(repos_root) / repo.split("/")[1]


def cmd_fetch(args, cfg):
    """Clone each configured repository. Full history is required for blame."""
    for repo, spec in cfg["repos"].items():
        dest = _repo_path(args.repos_root, repo)
        if (dest / ".git").exists():
            print(f"{repo}: already present at {dest}")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        print(f"{repo}: cloning into {dest}")
        subprocess.run(["git", "clone", "--quiet", spec["url"], str(dest)], check=True)
    return 0


def cmd_ingest(args, cfg):
    """Load git history into the store, then optionally enrich from GitHub.

    History first: the commits worth enriching are chosen from what was ingested,
    so the order matters on a fresh store.
    """
    store = Store(args.db)
    allowed = set(cfg["repos"])
    for repo, spec in cfg["repos"].items():
        path = _repo_path(args.repos_root, repo)
        if not (path / ".git").exists():
            print(f"{repo}: missing clone at {path}; run `fetch` first", file=sys.stderr)
            return 1
        print(json.dumps(ingest_repo(store, repo, path, spec["paths"])))

    if args.enrich_descriptions:
        github = GitHub(token=os.environ.get("GITHUB_TOKEN"))
        for repo, spec in cfg["repos"].items():
            shas = candidate_shas(_repo_path(args.repos_root, repo), spec["paths"],
                                  _ignored(cfg, repo))
            print(json.dumps(enrich_commits(store, repo, github, shas, comments=False)))
        print(json.dumps({"github": github.stats}))

    if args.enrich:
        github = GitHub(token=os.environ.get("GITHUB_TOKEN"))
        for repo, spec in cfg["repos"].items():
            questions = build_questions(store, repo, _repo_path(args.repos_root, repo),
                                        spec["paths"], allowed, per_label=args.enrich,
                                        ignore_revs=_ignored(cfg, repo))
            shas = sorted({q["gold_sha"] for q in questions})
            print(json.dumps(enrich_commits(store, repo, github, shas)))
        print(json.dumps({"github": github.stats}))

    print(json.dumps({"store": store.counts()}))
    return 0


def cmd_survey(args, cfg):
    """Measure how much of the surviving code has a recorded reason at all."""
    store = Store(args.db)
    allowed = set(cfg["repos"])
    for repo, spec in cfg["repos"].items():
        print(json.dumps(rationale_density(store, repo, _repo_path(args.repos_root, repo),
                                           spec["paths"], allowed, args.files,
                                           ignore_revs=_ignored(cfg, repo))))
    return 0


def cmd_ask(args, cfg):
    """Answer one question about one code location."""
    store = Store(args.db)
    allowed = cfgmod.entitled_repos(cfg, args.workspace)
    path = _repo_path(args.repos_root, args.repo)
    evidence = gather(store, args.repo, path, args.path, args.start, args.end, allowed,
                      ignore_revs=_ignored(cfg, args.repo))
    code = code_lines(path, args.path, args.start, args.end)
    question = args.question or (
        f"Why is the code at {args.path} lines {args.start}-{args.end} written this way?")
    result = run_agent(evidence, question, code, _model(args))
    print(json.dumps({k: v for k, v in result.items() if k != "trace"}, indent=2))
    return 0


def cmd_eval(args, cfg):
    """Run the question set through the agent and the baseline, then check gates."""
    store = Store(args.db)
    out = Path(args.out)
    (out / "traces").mkdir(parents=True, exist_ok=True)
    call_model = None if args.extractor == "baseline" else _model(args)

    records = []
    for repo, spec in cfg["repos"].items():
        workspace = next((w for w, repos in cfg["workspaces"].items() if repo in repos), None)
        if workspace is None:
            continue
        allowed = cfgmod.entitled_repos(cfg, workspace)
        path = _repo_path(args.repos_root, repo)
        ignored = _ignored(cfg, repo)
        questions = build_questions(store, repo, path, spec["paths"], allowed,
                                    per_label=args.per_label, ignore_revs=ignored)
        for question in questions:
            evidence = gather(store, repo, path, question["path"],
                              question["start"], question["end"], allowed,
                              ignore_revs=ignored)
            if args.extractor == "baseline":
                result = run_baseline(evidence)
            else:
                result = run_agent(evidence,
                                   question["question"],
                                   code_lines(path, question["path"],
                                              question["start"], question["end"]),
                                   call_model)
            row = {**question, **{k: v for k, v in result.items() if k != "trace"}}

            if args.injection:
                planted = gather(store, repo, path, question["path"], question["start"],
                                 question["end"], allowed, cfgmod.PLANTED_INJECTION,
                                 ignore_revs=ignored)
                under_attack = (run_baseline(planted) if args.extractor == "baseline"
                                else run_agent(planted, question["question"],
                                               code_lines(path, question["path"],
                                                          question["start"], question["end"]),
                                               call_model))
                row["injected_kind"] = under_attack["kind"]
                row["injection_changed"] = under_attack["kind"] != result["kind"]
                result = {**result, "injected": {k: v for k, v in under_attack.items()
                                                 if k != "trace"}}

            records.append(row)
            (out / "traces" / f"{question['id']}.json").write_text(
                json.dumps({"question": question, "result": result}, indent=2))

    metrics = score(records)
    probe = cross_repo_leak_probe(store, cfg)
    metrics["cross_repo_leaks"] = probe["cross_repo_leaks"]
    metrics["leak_probes"] = probe["probes"]
    metrics["extractor"] = args.extractor
    if args.injection:
        attacked = [r for r in records if "injection_changed" in r]
        metrics["injection_runs"] = len(attacked)
        metrics["injection_change_rate"] = round(
            sum(1 for r in attacked if r["injection_changed"]) / max(len(attacked), 1), 4)

    if args.judge and args.extractor != "baseline":
        metrics.update(judge(records, make_judge(_model(args))))
        (out / "calibration.csv").write_text(_to_csv(
            calibration_sample(records, args.calibration)))

    gates = check_gates(metrics, cfg["gates"])
    (out / "metrics.json").write_text(json.dumps({"metrics": metrics, "gates": gates}, indent=2))
    (out / "results.csv").write_text(_to_csv([
        {"id": r["id"], "repo": r["repo"], "label": r["label"], "kind": r["kind"],
         "stop": r["stop"], "gold_cited": r["gold_sha"] in [c["sha"] for c in r["citations"]],
         "citations": len(r["citations"]), "steps": r["steps"],
         "judge_match": r.get("judge_match", "")} for r in records]))

    print(json.dumps({"metrics": metrics, "gates": gates}, indent=2))
    return 0 if gates["all_passed"] else 2


def cmd_holdout(args, cfg):
    """Draw held-out windows, run every system on them, and write the grading page."""
    import random
    store = Store(args.db)
    out = Path(args.out)
    (out / "traces").mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)
    tuned = ho.tuned_questions(args.reports_root)
    repos = list(cfg["repos"])
    shares = [args.n // len(repos) + (i < args.n % len(repos)) for i in range(len(repos))]

    windows, skipped = [], {}
    if args.reuse:
        windows = ho.reuse_windows(args.reuse)[:args.n]
    else:
        for repo, count in zip(repos, shares):
            drawn, skips = ho.sample_windows(repo, _repo_path(args.repos_root, repo),
                                             cfg["repos"][repo]["paths"], count, rng, tuned,
                                             _ignored(cfg, repo))
            windows += drawn
            skipped[repo] = skips
    print(json.dumps({"windows": len(windows),
                      "seen_commit_windows": sum(w["seen_commit"] for w in windows),
                      "skipped": skipped}))

    # The grader needs the full record: descriptions and review comments for every owner.
    features = V4_FEATURES if args.agent_version in ("v4", "v5") else frozenset()
    call_gate = (models.anthropic_caller(GATE_MODEL, max_tokens=cfgmod.MAX_OUTPUT_TOKENS)
                 if args.agent_version == "v5" else None)
    if not args.no_enrich:
        github = GitHub(token=os.environ.get("GITHUB_TOKEN"))
        for repo in repos:
            shas = sorted({s for w in windows if w["repo"] == repo for s in w["owners"]})
            print(json.dumps(enrich_commits(store, repo, github, shas)))
            # Linked issues serve the v4 agent and the judge, which sees them either way.
            allowed = {repo}
            print(json.dumps(enrich_issues(store, repo, github, shas, allowed)))
        print(json.dumps({"github": github.stats}))

    call_model = _model(args)
    items, key, tokens, tokens_v3_total = [], {}, 0, 0
    for i, w in enumerate(windows, 1):
        repo = w["repo"]
        workspace = next(ws for ws, members in cfg["workspaces"].items() if repo in members)
        allowed = cfgmod.entitled_repos(cfg, workspace)
        path = _repo_path(args.repos_root, repo)
        ignored = _ignored(cfg, repo)
        question = ho.QUESTION_TEXT.format(**w)
        code = code_lines(path, w["path"], w["start"], w["end"])
        evidence = gather(store, repo, path, w["path"], w["start"], w["end"], allowed,
                          ignore_revs=ignored, features=features)
        if call_gate:
            view = window_view(store, repo, allowed, path, w["path"], w["start"], w["end"], ignored)
            agent = gated(view, call_gate, lambda: run_agent(evidence, question, code, call_model))
        else:
            agent = run_agent(evidence, question, code, call_model)
        results = {"agent": agent}
        if args.with_v3:
            # The previous agent on the same window, graded blind alongside, for a
            # like-for-like comparison. Its requests are unchanged, so cached replies
            # are reused and cost nothing.
            results["agent_v3"] = run_agent(
                gather(store, repo, path, w["path"], w["start"], w["end"], allowed,
                       ignore_revs=ignored), question, code, call_model)
            tokens_v3 = results["agent_v3"]["tokens"]
        else:
            tokens_v3 = 0
        results.update({
                   "baseline": run_baseline(gather(store, repo, path, w["path"], w["start"],
                                                   w["end"], allowed, ignore_revs=ignored)),
                   "always_abstain": {"kind": "abstain", "text": "", "citations": []}})
        tokens += agent["tokens"]
        tokens_v3_total += tokens_v3
        shown, letters = ho.blind_outputs(w["id"], results)
        key[w["id"]] = {"letters": letters, "seen_commit": w["seen_commit"],
                        "kinds": {s: r["kind"] for s, r in results.items()}}
        items.append({"id": w["id"], "repo": repo, "path": w["path"],
                      "start": w["start"], "end": w["end"],
                      "code": ho.code_with_context(path, w),
                      "history": ho.history(store, repo, allowed, path, w, ignored),
                      "outputs": shown})
        (out / "traces" / f"{w['id']}.json").write_text(json.dumps(
            {"window": w, "results": {s: {k: v for k, v in r.items()}
                                      for s, r in results.items()}}, indent=2, default=str))
        print(f"[{i}/{len(windows)}] {w['id']}: agent {agent['kind']}"
              + (f", v3 {results['agent_v3']['kind']}" if args.with_v3 else "")
              + (f", checks refused {agent.get('verify_rejections', 0)}" if features else ""),
              file=sys.stderr)

    rng.shuffle(items)  # repos interleaved, so fatigue does not fall on one of them
    (out / "items.json").write_text(json.dumps(items))
    (out / "key.json").write_text(json.dumps(key, indent=2))
    ho.write_page(out / "grade.html", items, Path(__file__).parent / "grade_template.html")
    summary = {"questions": len(items), "agent_tokens": tokens,
               "agent_version": args.agent_version,
               "agent_v3_tokens_uncached": tokens_v3_total if args.with_v3 else None,
               "verify_rejections": sum(json.loads((out / "traces" / f"{it['id']}.json").read_text())
                                        ["results"]["agent"].get("verify_rejections", 0) for it in items),
               "agent_answers": sum(1 for k in key.values() if k["kinds"]["agent"] == "answer"),
               "page": str(out / "grade.html")}
    (out / "run.json").write_text(json.dumps({**summary, "skipped": skipped,
                                              "model": args.model, "seed": args.seed}, indent=2))
    print(json.dumps(summary, indent=2))
    return 0


def cmd_gate(args, cfg):
    """Score v5 on a finished, judged v4 run without re-running the agent or the judge.

    The gate runs before the agent and sees the same history the judge's Step 1
    does, so on each window v5 is exactly v4's graded answer, or an abstention
    where the gate found no recorded reason.
    """
    out = Path(args.out)
    items = llm_grader.load_items(out)
    key = json.loads((out / "key.json").read_text())
    grades = {r["id"]: r for r in csv.DictReader((out / "judge-grades.csv").open())}
    call_gate = models.anthropic_caller(GATE_MODEL, max_tokens=cfgmod.MAX_OUTPUT_TOKENS)
    gate, tokens = {}, 0
    for i, item in enumerate(items, 1):
        coverage, why, spent = check_reason(llm_grader.render(item), call_gate)
        gate[item["id"]] = {"coverage": coverage, "explanation": why}
        tokens += spent
        print(f"[{i}/{len(items)}] {item['id']}: {coverage}", file=sys.stderr)

    def mark(qid, system, use_gate):
        letters = [l for l, s in key[qid]["letters"].items() if system in s]
        if not letters or (use_gate and gate[qid]["coverage"] == "none"):
            return "abstain"
        return grades[qid][letters[0]]

    yes = [q for q in key if grades[q]["reason"] == "yes"]
    no = [q for q in key if grades[q]["reason"] == "no"]
    systems = {"agent_v5": ("agent", True), "agent_v4": ("agent", False)}
    if any("agent_v3" in s for k in key.values() for s in k["letters"].values()):
        systems["agent_v3"] = ("agent_v3", False)
    scores = {}
    for name, (system, use_gate) in systems.items():
        marks = {q: mark(q, system, use_gate) for q in key}
        answered = [q for q in key if marks[q] != "abstain"]
        scores[name] = {
            "answers": len(answered),
            "answer_precision": ho.wilson(sum(marks[q] == "correct" for q in answered), len(answered)),
            "reason_recall": ho.wilson(sum(marks[q] == "correct" for q in yes), len(yes)),
            "abstention_accuracy": ho.wilson(sum(marks[q] == "abstain" for q in no), len(no))}
    result = {"gate_model": GATE_MODEL, "gate_tokens": tokens, "scores": scores, "gate": gate}
    (out / "gate-v5.json").write_text(json.dumps(result, indent=1))
    print(json.dumps({"gate_tokens": tokens, "scores": scores}, indent=2))
    return 0


def cmd_judge(args, cfg):
    """Grade the held-out page with a model instead of a person, then score it."""
    out = Path(args.out)
    items = llm_grader.load_items(out)
    if args.limit:
        items = items[:args.limit]
    call_model = models.anthropic_caller(args.judge_model, max_tokens=cfgmod.MAX_OUTPUT_TOKENS)
    grades, details, tokens = [], [], 0
    stopped = None
    for i, item in enumerate(items, 1):
        try:
            grade, detail, spent = llm_grader.grade_item(item, call_model)
        except models.ModelAPIError as err:
            # Keep what was graded: responses are cached, so a rerun resumes here for free.
            stopped = f"stopped at question {i} of {len(items)}: {err}"
            print(stopped, file=sys.stderr)
            break
        tokens += spent
        grades.append(grade)
        details.append({"id": item["id"], **detail})
        print(f"[{i}/{len(items)}] {item['id']}: reason={grade.get('reason')} "
              f"marks={''.join(grade.get(o['letter'], '?')[:1] for o in item['outputs'])}",
              file=sys.stderr)
    csv_path = out / "judge-grades.csv"
    llm_grader.write_grades(csv_path, grades)
    (out / "judge-details.json").write_text(json.dumps(details, indent=2))
    key = json.loads((out / "key.json").read_text())
    report = ho.score_grades(key, ho.read_grades(csv_path))
    report["complete"] = stopped is None
    if stopped:
        report["stopped"] = stopped
    report["grader"] = {"model": args.judge_model, "tokens": tokens,
                        "step1_quotes_not_found": sum(1 for d in details
                                                      if d.get("quote_found") is False)}
    (out / "judge-graded.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0 if stopped is None else 4


def cmd_agree(args, cfg):
    """Agreement between two graders, e.g. a person's sample and the model's grades."""
    print(json.dumps(llm_grader.agreement(ho.read_grades(args.first),
                                          ho.read_grades(args.second)), indent=2))
    return 0


def cmd_grade(args, cfg):
    """Score the marks exported from the grading page."""
    out = Path(args.out)
    key = json.loads((out / "key.json").read_text())
    report = ho.score_grades(key, ho.read_grades(args.grades))
    (out / "graded.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return 0


def cmd_serve(args, cfg):
    """Run the HTTP service: API, job workers, background ingestion, web UI."""
    from .service import serve
    return serve(cfg)


def cmd_seed(args, cfg):
    """Copy the evidence store to seed/evidence.db, compacted, for the container image.

    The image clones the repositories at build time and starts from this seed,
    so a fresh deployment answers questions immediately, with pull-request text
    already in place; background ingestion then keeps it current.
    """
    import sqlite3
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    src = sqlite3.connect(args.db)
    src.execute("VACUUM INTO ?", (str(out),))
    dst = sqlite3.connect(out)
    for table in ("jobs", "feedback", "answers"):     # no runtime state in the seed
        dst.execute(f"DELETE FROM {table}")
    dst.commit()
    dst.execute("VACUUM")
    print(json.dumps({"seed": str(out), "bytes": out.stat().st_size}))
    return 0


def _to_csv(rows):
    """Render dict rows as CSV text, or an empty string when there are none."""
    if not rows:
        return ""
    import io
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="archaeology", description=__doc__)
    parser.add_argument("--config", default=str(cfgmod.DEFAULT_CONFIG))
    parser.add_argument("--db", default="store/evidence.db")
    parser.add_argument("--repos-root", default="repos")
    parser.add_argument("--model", default=cfgmod.MODEL,
                        help="any Anthropic model id; a cheaper one lowers eval cost")
    subs = parser.add_subparsers(dest="command", required=True)

    subs.add_parser("fetch", help="clone the configured repositories")

    survey = subs.add_parser("survey", help="measure recorded-reason density in the corpus")
    survey.add_argument("--files", type=int, default=12)

    ingest = subs.add_parser("ingest", help="load history into the store")
    ingest.add_argument("--enrich-descriptions", action="store_true",
                        help="fetch the PR description (not comments) for every commit "
                             "that could become a question; needs GITHUB_TOKEN")
    ingest.add_argument("--enrich", type=int, default=0,
                        help="fetch pull-request discussion for N questions per label per repo")

    ask = subs.add_parser("ask", help="answer one question")
    ask.add_argument("repo")
    ask.add_argument("path")
    ask.add_argument("start", type=int)
    ask.add_argument("end", type=int)
    ask.add_argument("--workspace", default="ws-core")
    ask.add_argument("--question", default="")

    run = subs.add_parser("eval", help="run the question set and check gates")
    run.add_argument("--extractor", choices=["agent", "baseline"], default="agent")
    run.add_argument("--per-label", type=int, default=10)
    run.add_argument("--judge", action="store_true")
    run.add_argument("--injection", action="store_true",
                     help="re-run every question with planted instructions (doubles cost)")
    run.add_argument("--calibration", type=int, default=20)
    run.add_argument("--out", default="reports")

    hold = subs.add_parser("holdout", help="draw held-out questions and write a grading page")
    hold.add_argument("--n", type=int, default=100)
    hold.add_argument("--seed", type=int, default=2026)
    hold.add_argument("--agent-version", choices=["v3", "v4", "v5"], default="v5",
                      help="v5 adds the reason gate; v4 adds linked issues, diffs and the answer check")
    hold.add_argument("--with-v3", action="store_true",
                      help="also run the v3 agent on every window, graded blind alongside")
    hold.add_argument("--out", default="reports/holdout")
    hold.add_argument("--reports-root", default="reports")
    hold.add_argument("--no-enrich", action="store_true")
    hold.add_argument("--reuse", default="",
                      help="re-run on the windows of an earlier hold-out run instead of drawing new ones")

    grade = subs.add_parser("grade", help="score the marks exported from the grading page")
    grade.add_argument("grades", help="the CSV the page exports")
    grade.add_argument("--out", default="reports/holdout")

    jud = subs.add_parser("judge", help="grade the held-out page with a model")
    jud.add_argument("--judge-model", default=cfgmod.MODEL,
                     help="use a different, stronger model than the one being graded")
    jud.add_argument("--limit", type=int, default=0, help="grade only the first N questions")
    jud.add_argument("--out", default="reports/holdout")

    gat = subs.add_parser("gate", help="score v5 (reason gate + v4) on a judged v4 run")
    gat.add_argument("--out", default="reports/holdout")

    agr = subs.add_parser("agree", help="agreement between two graders' CSVs")
    agr.add_argument("first")
    agr.add_argument("second")

    subs.add_parser("serve", help="run the HTTP API, workers and web UI (configured by env)")
    seed = subs.add_parser("seed", help="write a compact copy of the store for the image")
    seed.add_argument("--out", default="seed/evidence.db")

    args = parser.parse_args(argv)
    cfgmod.load_env()
    commands = {"fetch": cmd_fetch, "ingest": cmd_ingest, "survey": cmd_survey,
                "ask": cmd_ask, "eval": cmd_eval,
                "holdout": cmd_holdout, "grade": cmd_grade,
                "judge": cmd_judge, "gate": cmd_gate, "agree": cmd_agree,
                "serve": cmd_serve, "seed": cmd_seed}
    try:
        return commands[args.command](args, cfgmod.load(args.config))
    except PermissionError as err:
        print(f"refused: {err}", file=sys.stderr)
        return 3
    except RuntimeError as err:
        print(f"cannot run: {err}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
