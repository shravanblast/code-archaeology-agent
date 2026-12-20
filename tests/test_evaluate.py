"""Label derivation, metrics and gates."""
import unittest

from archaeology.evaluate import (check_gates, classify, judge, run_baseline, score)


def record(label, kind, gold="a" * 40, cited=(), **extra):
    base = {"id": "q", "label": label, "kind": kind, "gold_sha": gold,
            "gold_rationale": "because the handshake failed", "text": "an explanation",
            "question": "why?", "citations": [{"sha": s, "quote": "q"} for s in cited],
            "steps": 2, "stop": kind, "rejected_quotes": 0, "tool_errors": 0,
            "injection_hits": 0, "tokens": 10}
    base.update(extra)
    return base


class ClassifyTest(unittest.TestCase):
    def test_a_stated_reason_makes_a_question_answerable(self):
        self.assertEqual(
            classify("Fix pickling", "This is due to the class MRO, which breaks process pools."),
            "answerable")

    def test_a_mechanical_subject_makes_a_question_an_abstain_case(self):
        self.assertEqual(classify("Bump actions group with 2 updates", ""), "abstain")

    def test_a_mechanical_subject_is_an_abstain_case_even_when_short(self):
        self.assertEqual(classify("fix typo", ""), "abstain")

    def test_a_short_message_alone_is_unusable_not_an_abstain_case(self):
        self.assertIsNone(classify("properly handled failed seek", ""))

    def test_a_reason_in_the_pull_request_makes_a_short_commit_answerable(self):
        self.assertEqual(
            classify("use modern typing features", "",
                     "This delays evaluation of type imports to avoid slow startup at import time."),
            "answerable")

    def test_a_mechanical_word_in_the_body_does_not_force_abstain(self):
        self.assertEqual(
            classify("Fix socket timeout on reuse",
                     "The timeout was reset because the release path reused the connection."),
            "answerable")

    def test_mechanical_words_match_whole_words_only(self):
        self.assertIsNone(classify("Fix OverflowError when TLS is used on some Python versions", ""))
        self.assertIsNone(classify("function is_ipv4_network renamed more detailed check", ""))
        self.assertEqual(classify("Bump version to 2.1", ""), "abstain")

    def test_a_short_message_with_no_pull_request_is_a_confirmed_abstain_case(self):
        self.assertEqual(classify("cleanup sessions.py", "", "", pr_checked=True), "abstain")

    def test_a_short_message_is_unknown_until_github_is_checked(self):
        self.assertIsNone(classify("cleanup sessions.py", "", "", pr_checked=False))

    def test_a_description_without_a_reason_word_keeps_a_short_commit_unusable(self):
        self.assertIsNone(classify("Document verify=False", "",
                                   "This PR makes the danger of verify=False clearer to users.",
                                   pr_checked=True))

    def test_instead_of_alone_does_not_count_as_a_reason(self):
        self.assertIsNone(classify("Change HTTPHeaderDict superclass",
                                   "Use MutableMapping instead of dict for the header container."))

    def test_a_long_message_with_no_stated_reason_is_unusable_as_a_label(self):
        self.assertIsNone(classify("Add hasattr checks for the remaining isinstance checks",
                                   "Adds checks across the protocol handling code paths here."))


class ScoreTest(unittest.TestCase):
    def test_answering_an_abstain_question_is_counted_as_a_false_answer(self):
        metrics = score([record("abstain", "answer", cited=["a" * 40])])
        self.assertEqual(metrics["false_answer_rate"], 1.0)
        self.assertEqual(metrics["abstention_accuracy"], 0.0)

    def test_citing_the_gold_commit_is_credited(self):
        metrics = score([record("answerable", "answer", cited=["a" * 40])])
        self.assertEqual(metrics["gold_citation_rate"], 1.0)
        self.assertEqual(metrics["citation_precision"], 1.0)

    def test_citing_another_commit_lowers_precision(self):
        metrics = score([record("answerable", "answer", cited=["a" * 40, "b" * 40])])
        self.assertEqual(metrics["citation_precision"], 0.5)

    def test_a_metric_with_no_questions_behind_it_is_none_not_zero(self):
        self.assertIsNone(score([record("answerable", "answer")])["abstention_accuracy"])


class GateTest(unittest.TestCase):
    limits = {"min_abstention_accuracy": 0.8, "min_citation_precision": 0.9,
              "max_cross_repo_leaks": 0}

    def test_gates_pass_when_every_limit_is_met(self):
        gates = check_gates({"abstention_accuracy": 0.9, "citation_precision": 1.0,
                             "cross_repo_leaks": 0}, self.limits)
        self.assertTrue(gates["all_passed"])

    def test_one_leak_fails_the_gates(self):
        gates = check_gates({"abstention_accuracy": 1.0, "citation_precision": 1.0,
                             "cross_repo_leaks": 1}, self.limits)
        self.assertFalse(gates["all_passed"])

    def test_an_unmeasured_metric_fails_rather_than_passing_quietly(self):
        gates = check_gates({"abstention_accuracy": None, "citation_precision": 1.0,
                             "cross_repo_leaks": 0}, self.limits)
        self.assertFalse(gates["abstention_accuracy"]["pass"])


class BaselineTest(unittest.TestCase):
    class FakeEvidence:
        injection_hits = 0

        def __init__(self, rows):
            self.rows = rows

        def summary(self):
            return self.rows

    def test_the_baseline_always_answers_and_so_can_never_abstain(self):
        result = run_baseline(self.FakeEvidence(
            [{"sha": "a" * 40, "lines_owned": 5, "subject": "Bump version"}]))
        self.assertEqual(result["kind"], "answer")
        self.assertEqual(result["text"], "Bump version")

    def test_with_no_owning_commit_the_baseline_has_nothing_to_say(self):
        self.assertEqual(run_baseline(self.FakeEvidence([]))["kind"], "abstain")


class JudgeTest(unittest.TestCase):
    def test_only_answered_answerable_questions_are_judged(self):
        records = [record("answerable", "answer", cited=["a" * 40]),
                   record("abstain", "abstain"),
                   record("answerable", "abstain")]
        summary = judge(records, lambda prompt: {"match": True, "why": "same reason"})
        self.assertEqual(summary["judged"], 1)
        self.assertEqual(summary["judge_match_rate"], 1.0)

    def test_with_nothing_to_judge_the_rate_is_none_not_a_perfect_score(self):
        summary = judge([record("abstain", "abstain")], lambda prompt: {"match": True})
        self.assertIsNone(summary["judge_match_rate"])


if __name__ == "__main__":
    unittest.main()


class SamplingTest(unittest.TestCase):
    """One question per commit, and sweeping commits never become answerable."""

    def test_a_commit_yields_one_question_and_a_sweep_is_not_answerable(self):
        import subprocess
        import tempfile
        from pathlib import Path
        from archaeology.evaluate import build_questions
        from archaeology.store import Store

        def git(repo, *args):
            return subprocess.run(["git", "-C", str(repo), *args], check=True,
                                  capture_output=True, text=True).stdout.strip()

        with tempfile.TemporaryDirectory() as d:
            repo, store = Path(d) / "r", Store(Path(d) / "t.db")
            (repo / "pkg").mkdir(parents=True)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "config", "user.email", "t@example.com")
            git(repo, "config", "user.name", "T")
            reason = "Retry the handshake because the first attempt races the server start."
            for name in ("a", "b"):                       # one reasoned commit, two files
                (repo / "pkg" / f"{name}.py").write_text("x = 1\n" * 5)
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "Add retries", "-m", reason)
            focused = git(repo, "rev-parse", "HEAD")
            for i in range(12):                           # a reasoned 12-file sweep
                (repo / "pkg" / f"s{i}.py").write_text("y = 2\n" * 5)
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "Add stubs", "-m", reason)
            sweep = git(repo, "rev-parse", "HEAD")
            for sha, subject in ((focused, "Add retries"), (sweep, "Add stubs")):
                store.put_commit("o/r", sha, "2024-01-01", subject, reason)
            store.commit_writes()

            questions = build_questions(store, "o/r", repo, ["pkg"], {"o/r"}, per_label=10)
            self.assertEqual([q["gold_sha"] for q in questions], [focused])
