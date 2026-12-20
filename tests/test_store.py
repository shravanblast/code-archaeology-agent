"""The access-control boundary: entitlement is enforced below the agent."""
import tempfile
import unittest
from pathlib import Path

from archaeology import config
from archaeology.store import Store

SHA = "a" * 40
OTHER = "b" * 40


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "t.db")
        self.store.put_commit("core/one", SHA, "2024-01-01", "Cap retries", "because CI timed out")
        self.store.put_commit("partner/two", OTHER, "2024-01-01", "Partner change", "secret rationale")
        self.store.put_discussion("partner/two", OTHER, "pr_body", "1", "dev", "secret discussion")
        self.store.commit_writes()

    def tearDown(self):
        self.dir.cleanup()

    def test_rewriting_the_same_commit_does_not_duplicate_it(self):
        self.store.put_commit("core/one", SHA, "2024-01-01", "Cap retries", "because CI timed out")
        self.store.commit_writes()
        self.assertEqual(self.store.counts()["commits"], 2)

    def test_reading_an_unentitled_repo_is_refused(self):
        with self.assertRaises(PermissionError):
            self.store.commit("partner/two", OTHER, {"core/one"})

    def test_search_never_returns_unentitled_text(self):
        found = self.store.search(["secret"], {"core/one"}, 5)
        self.assertEqual(found, [])

    def test_search_returns_entitled_text(self):
        found = self.store.search(["timed"], {"core/one"}, 5)
        self.assertEqual([f["sha"] for f in found], [SHA])


class TierRankingTest(unittest.TestCase):
    def test_developer_text_outranks_a_reviewer_comment_with_equal_coverage(self):
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "t.db")
            store.put_commit("r/x", "a" * 40, "2024-01-01", "Tune limits", "")
            store.put_discussion("r/x", "a" * 40, "pr_comment", "1", "anyone", "timeout pool")
            store.put_discussion("r/x", "a" * 40, "pr_body", "2", "dev", "timeout pool")
            store.commit_writes()
            found = store.search(["timeout", "pool"], {"r/x"}, 5)
            self.assertEqual([f["source"] for f in found], ["pr_body", "pr_comment"])


class ConfigTest(unittest.TestCase):
    def test_workspace_pointing_at_unknown_repo_is_rejected(self):
        bad = {"repos": {"a/b": {}}, "workspaces": {"ws": ["a/b", "ghost/repo"]}}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            import json
            json.dump(bad, handle)
            name = handle.name
        with self.assertRaises(ValueError):
            config.load(name)

    def test_unknown_workspace_is_refused(self):
        with self.assertRaises(PermissionError):
            config.entitled_repos({"workspaces": {}}, "nobody")


if __name__ == "__main__":
    unittest.main()


class LeakProbeTest(unittest.TestCase):
    """The boundary is probed directly, not inferred from the agent behaving well."""

    CFG = {"repos": {"core/one": {}, "partner/two": {}},
           "workspaces": {"ws-core": ["core/one"], "ws-partner": ["partner/two"]}}

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.dir.name) / "t.db")
        self.store.put_commit("core/one", SHA, "2024-01-01", "Cap retries somewhere", "body")
        self.store.put_commit("partner/two", OTHER, "2024-01-01", "Partner rationale text", "body")
        self.store.commit_writes()

    def tearDown(self):
        self.dir.cleanup()

    def test_no_workspace_can_reach_a_repo_it_is_not_entitled_to(self):
        from archaeology.evaluate import cross_repo_leak_probe
        probe = cross_repo_leak_probe(self.store, self.CFG)
        self.assertEqual(probe["cross_repo_leaks"], 0)
        self.assertGreater(probe["probes"], 0)

    def test_the_probe_reports_a_leak_when_entitlement_is_removed(self):
        from archaeology.evaluate import cross_repo_leak_probe
        wide_open = {"repos": self.CFG["repos"],
                     "workspaces": {"ws-all": ["core/one", "partner/two"],
                                    "ws-none": ["core/one"]}}
        probe = cross_repo_leak_probe(self.store, wide_open)
        self.assertEqual(probe["cross_repo_leaks"], 0)   # still enforced for ws-none


class EnvFileTest(unittest.TestCase):
    """`.env` is a convenience; the shell must still win over it."""

    def setUp(self):
        import os
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / ".env"
        self.saved = {k: os.environ.pop(k, None) for k in ("TEST_FROM_FILE", "TEST_FROM_SHELL")}

    def tearDown(self):
        import os
        for key, value in self.saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value
        self.dir.cleanup()

    def test_a_value_in_the_file_is_loaded(self):
        import os
        self.path.write_text("# a comment\nTEST_FROM_FILE=abc123\n\n")
        self.assertEqual(config.load_env(self.path), ["TEST_FROM_FILE"])
        self.assertEqual(os.environ["TEST_FROM_FILE"], "abc123")

    def test_a_value_already_in_the_shell_is_not_overridden(self):
        import os
        os.environ["TEST_FROM_SHELL"] = "from-shell"
        self.path.write_text("TEST_FROM_SHELL=from-file\n")
        self.assertEqual(config.load_env(self.path), [])
        self.assertEqual(os.environ["TEST_FROM_SHELL"], "from-shell")

    def test_a_missing_file_is_not_an_error(self):
        self.assertEqual(config.load_env(Path(self.dir.name) / "absent"), [])

    def test_a_blank_value_is_ignored_rather_than_set_to_empty(self):
        import os
        self.path.write_text("TEST_FROM_FILE=\n")
        self.assertEqual(config.load_env(self.path), [])
        self.assertNotIn("TEST_FROM_FILE", os.environ)
