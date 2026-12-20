"""Build demo/data.json from a finished hold-out run (default: reports/test-final).

Every value comes from the run's own files: the windows and history the grader
saw, the agent's traced result, and the judge's verdicts. Nothing is re-run.

    python demo/build_data.py [run_dir]
"""
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from archaeology.llm_grader import load_items  # noqa: E402

BODY, PR = 700, 1100


def clip(text, limit):
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


def outcome(reason, agent_kind, mark):
    if agent_kind == "answer":
        return "found" if mark == "correct" else "over"
    return "missed" if reason == "yes" else "abstain"


def main(run_dir):
    run = ROOT / run_dir
    items = {i["id"]: i for i in load_items(run)}
    key = json.loads((run / "key.json").read_text())
    grades = {r["id"]: r for r in csv.DictReader(open(run / "judge-grades.csv"))}
    details = {d["id"]: d for d in json.loads((run / "judge-details.json").read_text())}
    report = json.loads((run / "judge-graded.json").read_text())

    rows = []
    for qid, item in items.items():
        trace = json.loads((run / "traces" / f"{qid}.json").read_text())["results"]
        agent, baseline = trace["agent"], trace["baseline"]
        grade, detail = grades[qid], details.get(qid, {})
        letter = next((l for l, s in key[qid]["letters"].items() if "agent" in s), None)
        critiques = {m["letter"]: m["critique"] for m in (detail.get("step2") or {}).get("marks", [])}
        mark = grade.get(letter, "") if letter else ""
        rows.append({
            "id": qid, "repo": item["repo"], "path": item["path"],
            "start": item["start"], "end": item["end"],
            "code": item["code"],
            "history": [{"sha": c["sha"][:8], "date": c["date"], "lines": c["lines_owned"],
                         "subject": c["subject"], "body": clip(c["body"], BODY),
                         "pull": c["pull"], "pr": clip(c["pr_body"], PR),
                         "reviews": len(c["reviews"])} for c in item["history"]],
            "agent": {"kind": agent["kind"] if agent["kind"] in ("answer", "abstain") else "abstain",
                      "text": agent["text"],
                      "citations": [{"sha": c["sha"][:8], "quote": c["quote"], "tier": c.get("tier", "")}
                                    for c in agent.get("citations", [])],
                      "steps": agent.get("steps", 0), "rejected": agent.get("rejected_quotes", 0)},
            "baseline": baseline["text"],
            "judge": {"reason": grade["reason"], "quote": grade.get("reason_quote", ""),
                      "sha": (grade.get("reason_sha") or "")[:8],
                      "why": (detail.get("step1") or {}).get("critique", ""),
                      "mark": mark, "critique": critiques.get(letter, "")},
            "outcome": outcome(grade["reason"], agent["kind"], mark),
        })
    rows.sort(key=lambda r: r["id"])

    def pct(metric, system="agent"):
        v = report["systems"][system][metric]
        return {"value": v["value"], "low": v["low"], "high": v["high"]}

    out = {
        "run": run_dir,
        "summary": {
            "questions": len(rows),
            "prevalence": report["reason_prevalence"]["value"],
            "agent": {m: pct(m) for m in ("reason_recall", "answer_precision", "abstention_accuracy")},
            "baseline": {m: pct(m, "baseline") for m in ("reason_recall", "answer_precision", "abstention_accuracy")},
        },
        "questions": rows,
    }
    (ROOT / "demo" / "data.json").write_text(json.dumps(out, separators=(",", ":")))
    print(f"wrote demo/data.json: {len(rows)} questions")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "reports/test-final")
