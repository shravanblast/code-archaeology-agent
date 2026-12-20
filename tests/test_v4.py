"""Agent v4's reading aids: linked issues, the diff behind the lines, the answer check.

Each guarantee is tested without a network: a real git repository for diffs, a
temporary store for issues, and scripted model replies for the agent and checker.
"""
import subprocess
import tempfile
import unittest
from pathlib import Path

from archaeology.agent import MAX_VERIFY_REJECTIONS, run_agent
from archaeology.retrieve import V4_FEATURES, Evidence, blame_detail, change_for, issue_refs
from archaeology.store import Store

SHA = "a" * 40


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def call(name, args, i=0):
    return {"text": "", "tool_calls": [{"id": f"c{i}", "name": name, "args": args}]}


def model(agent_replies, verdicts=()):
    """Scripted agent replies; the checker (told apart by its tool) gets `verdicts` in order."""
    agent, checks = iter(agent_replies), iter(verdicts)

    def caller(system, messages, tools):
        if tools and tools[0]["name"] == "record_check":
            verdict = next(checks)
            return {"text": "", "tool_calls": [{"id": "v", "name": "record_check",
                                                "args": {"verdict": verdict, "explanation": "x"}}]}, 3
        return next(agent), 5
    return caller


class IssueRefsTest(unittest.TestCase):
    def test_closing_words_mark_an_adopted_issue(self):
        self.assertEqual(issue_refs("Fixes #12. Related to #40."), [(12, True), (40, False)])

    def test_the_pull_requests_own_number_is_skipped(self):
        self.assertEqual(issue_refs("Merge pull request #7 (closes #3)", own_pull=7), [(3, True)])

    def test_urls_and_gh_references_count(self):
        refs = issue_refs("resolves https://github.com/o/r/issues/99 and GH-5")
        self.assertEqual(refs, [(99, True), (5, False)])

    def test_html_entities_and_paths_are_not_issues(self):
        self.assertEqual(issue_refs("use &#39; and a/b#3 anchors"), [])


class LinkedIssueTierTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "t.db")

    def tearDown(self):
        self.dir.cleanup()

    def evidence(self, subject, features=V4_FEATURES, pr_author="dev", issue_author="reporter"):
        self.store.put_commit("a/b", SHA, "2024-01-01", subject, "")
        self.store.put_discussion("a/b", SHA, "pr_body", "50", pr_author, "Small change.")
        self.store.put_discussion("a/b", SHA, "issue", "12", issue_author,
                                  "Session hangs\n\nThe client hangs forever when the server never answers.")
        self.store.commit_writes()
        return Evidence(self.store, "a/b", {"a/b"}, [(SHA, 4)], features=features)

    def test_an_issue_linked_with_fixes_is_developer_evidence(self):
        tiers = self.evidence("Add a read timeout, fixes #12").tiers_for(SHA)
        self.assertIn("hangs forever", tiers["developer"])

    def test_a_mentioned_issue_only_supports(self):
        tiers = self.evidence("Add a read timeout (see #12)").tiers_for(SHA)
        self.assertNotIn("hangs forever", tiers["developer"])
        self.assertIn("hangs forever", tiers["reviewers"])

    def test_an_issue_the_author_opened_is_developer_evidence(self):
        tiers = self.evidence("Add a read timeout (see #12)", issue_author="dev").tiers_for(SHA)
        self.assertIn("hangs forever", tiers["developer"])

    def test_v3_sees_no_issues_at_all(self):
        tiers = self.evidence("Add a read timeout, fixes #12", features=frozenset()).tiers_for(SHA)
        self.assertNotIn("hangs forever", tiers["developer"] + tiers["reviewers"])

    def test_v3_search_never_returns_issue_text(self):
        self.evidence("Add a read timeout, fixes #12")
        self.assertEqual(self.store.search(["hangs"], {"a/b"}, 5), [])
        self.assertTrue(self.store.search(["hangs"], {"a/b"}, 5, include_issues=True))


class DiffTest(unittest.TestCase):
    """A file whose lines come from two commits: each commit's own hunk is shown."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        repo = cls.repo = Path(cls.dir.name)
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "t@example.com")
        git(repo, "config", "user.name", "T")
        (repo / "m.py").write_text("".join(f"line{i}\n" for i in range(1, 41)))
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "start")
        lines = (repo / "m.py").read_text().splitlines()
        lines[29] = "timeout = 30  # new"
        lines[2] = "header = 1  # unrelated"
        (repo / "m.py").write_text("\n".join(lines) + "\n")
        git(repo, "commit", "-qam", "Add timeout")
        cls.second = git(repo, "rev-parse", "HEAD")

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def test_only_the_hunk_behind_the_asked_lines_is_shown(self):
        owners, origins = blame_detail(self.repo, "m.py", 30, 30)
        self.assertEqual(owners[0][0], self.second)
        change = change_for(self.repo, self.second, origins[self.second])
        self.assertIn("+timeout = 30", change)
        self.assertNotIn("header", change)


class VerifierTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "t.db")
        self.store.put_commit("a/b", SHA, "2024-01-01", "Add a timeout",
                              "Without it the client hangs when the server stalls.")
        self.store.commit_writes()

    def tearDown(self):
        self.dir.cleanup()

    def run_v4(self, replies, verdicts):
        evidence = Evidence(self.store, "a/b", {"a/b"}, [(SHA, 3)], features=V4_FEATURES)
        return run_agent(evidence, "Why?", "timeout = 30", model(replies, verdicts))

    def test_a_change_only_answer_is_sent_back_then_a_motive_is_accepted(self):
        result = self.run_v4([
            call("cite", {"sha": SHA, "quote": "Add a timeout"}),
            call("answer", {"text": "It adds a timeout."}),
            call("cite", {"sha": SHA, "quote": "the client hangs when the server stalls"}),
            call("answer", {"text": "To stop the client hanging when the server stalls."}),
        ], ["change_only", "motive"])
        self.assertEqual(result["kind"], "answer")
        self.assertEqual(result["verify_rejections"], 1)
        self.assertGreater(result["tokens"], 0)

    def test_after_two_refusals_the_agent_must_abstain(self):
        replies = [call("cite", {"sha": SHA, "quote": "Add a timeout"})]
        replies += [call("answer", {"text": "It adds a timeout."})] * (MAX_VERIFY_REJECTIONS + 1)
        replies += [call("abstain", {"reason": "only says what changed"})]
        result = self.run_v4(replies, ["change_only"] * MAX_VERIFY_REJECTIONS)
        self.assertEqual(result["kind"], "abstain")
        self.assertEqual(result["verify_rejections"], MAX_VERIFY_REJECTIONS)

    def test_v3_never_calls_the_checker(self):
        evidence = Evidence(self.store, "a/b", {"a/b"}, [(SHA, 3)])
        result = run_agent(evidence, "Why?", "timeout = 30", model([
            call("cite", {"sha": SHA, "quote": "Add a timeout"}),
            call("answer", {"text": "It adds a timeout."})], verdicts=[]))
        self.assertEqual((result["kind"], result["verify_rejections"]), ("answer", 0))


if __name__ == "__main__":
    unittest.main()
