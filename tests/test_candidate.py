"""Adding your own project: the suitability check, and the add flow end to end.

The check runs against a fake GitHub; the add flow clones a local git repository
through the real HTTP service. No network is used.
"""
import json
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from archaeology import candidate, service
from archaeology.service import App, make_server


def pr(merged=True, body="x" * 150):
    return {"merged_at": "2026-01-01" if merged else None, "body": body}


class FakeGitHub:
    def __init__(self, meta=None, pulls=(), languages=None):
        self.meta, self.pulls, self.paths = meta, list(pulls), []
        self.languages = {"Python": 90_000, "HTML": 10_000} if languages is None else languages

    def get(self, path):
        self.paths.append(path)
        if path.endswith("/languages"):
            return self.languages
        return self.meta if "/pulls" not in path else self.pulls


GOOD = {"full_name": "acme/widget", "private": False, "fork": False, "size": 20_000}


class ParseTest(unittest.TestCase):
    def test_links_and_short_names_are_accepted(self):
        for text in ("https://github.com/acme/widget", "github.com/acme/widget.git",
                     "https://www.github.com/acme/widget/", "acme/widget"):
            self.assertEqual(candidate.parse_repo(text), "acme/widget")

    def test_anything_else_is_refused(self):
        for text in ("", "https://gitlab.com/acme/widget", "https://github.com/acme",
                     "https://github.com/acme/widget/tree/main", "file:///etc/passwd",
                     "acme/widget; rm -rf /", "https://github.com/acme/.."):
            with self.assertRaises(ValueError, msg=text):
                candidate.parse_repo(text)


class AssessTest(unittest.TestCase):
    def test_a_project_with_described_pull_requests_passes(self):
        result = candidate.assess(FakeGitHub(GOOD, [pr()] * 30), "acme/widget")
        self.assertTrue(result["ok"])
        self.assertIsNone(result["reason"])
        self.assertTrue(all(c["ok"] for c in result["checks"]))

    def test_each_failure_stops_with_a_reason(self):
        cases = {
            "not found": (None, []),
            "private": ({**GOOD, "private": True}, []),
            "fork": ({**GOOD, "fork": True, "parent": {"full_name": "orig/widget"}}, []),
            "too big": ({**GOOD, "size": 900_000}, []),
            "no pull requests": (GOOD, [pr()] * 5 + [pr(merged=False)] * 40),
            "undescribed": (GOOD, [pr()] * 10 + [pr(body="fix")] * 20),
        }
        for name, (meta, pulls) in cases.items():
            result = candidate.assess(FakeGitHub(meta, pulls), "acme/widget")
            self.assertFalse(result["ok"], name)
            self.assertTrue(result["reason"], name)
            self.assertFalse(result["checks"][-1]["ok"], name)

    def test_a_project_mostly_in_an_unreadable_language_is_refused(self):
        for languages, detail in (({"Fortran": 80_000, "Python": 20_000}, "mostly Fortran"), ({}, "no code")):
            result = candidate.assess(FakeGitHub(GOOD, [pr()] * 30, languages), "acme/widget")
            self.assertFalse(result["ok"])
            self.assertEqual(result["checks"][-1]["label"], "Written in a language we can read")
            self.assertIn(detail, result["checks"][-1]["detail"])
        result = candidate.assess(FakeGitHub(GOOD, [pr()] * 30, {"CodeQL": 70, "C++": 30}), "acme/widget")
        self.assertTrue(result["ok"])

    def test_a_project_already_on_the_site_is_not_rechecked(self):
        github = FakeGitHub(GOOD, [pr()] * 30)
        result = candidate.assess(github, "Acme/Widget", known={"acme/widget"})
        self.assertFalse(result["ok"])
        self.assertEqual(github.paths, [])


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class SuggestExamplesTest(unittest.TestCase):
    """Examples come from lines a well-described pull request still owns."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.dir.name)
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "T")

    def tearDown(self):
        self.dir.cleanup()

    def commit(self, path, text, message):
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(text)
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", message)
        return git(self.repo, "rev-parse", "HEAD")

    def test_lines_a_described_pull_request_still_owns_become_an_example(self):
        self.commit("src/a.py", "x = 1\n", "start")
        kept = self.commit("src/a.py", "x = 1\n" + "".join(f"y{i} = {i}\n" for i in range(6)),
                           "Cap retries (#12)")
        gone = self.commit("src/b.py", "".join(f"z{i} = {i}\n" for i in range(6)), "Old code (#13)")
        self.commit("src/b.py", "".join(f"w{i} = {i}\n" for i in range(6)), "Rewrite b")
        prs = [{"number": 13, "title": "Old code", "body": "because", "merge_sha": gone},
               {"number": 12, "title": "Cap retries", "body": "x" * 120, "merge_sha": kept}]
        examples = candidate.suggest_examples(FakeGitHub(GOOD, []), "acme/widget", self.repo, prs,
                                              ["src/a.py", "src/b.py"])
        self.assertEqual(examples, [{"label": "#12 Cap retries", "path": "src/a.py", "start": 2, "end": 7}])

    def test_files_outside_the_allowed_list_are_never_suggested(self):
        sha = self.commit("tests/t.py", "".join(f"t{i} = {i}\n" for i in range(6)), "Tests (#5)")
        prs = [{"number": 5, "title": "Tests", "body": "x" * 120, "merge_sha": sha}]
        self.assertEqual(candidate.suggest_examples(FakeGitHub(GOOD, []), "acme/widget", self.repo,
                                                    prs, ["src/a.py"]), [])


class AddFlowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        service.LOG_ENABLED = False
        cls.dir = tempfile.TemporaryDirectory()
        root = Path(cls.dir.name)
        cls.source = root / "upstream"
        cls.source.mkdir()
        git(cls.source, "init", "-q", "-b", "main")
        git(cls.source, "config", "user.email", "t@example.com")
        git(cls.source, "config", "user.name", "T")
        (cls.source / "lib").mkdir()
        (cls.source / "lib" / "core.go").write_text("package lib\n\nfunc Retries() int { return 3 }\n")
        (cls.source / "tests").mkdir()
        (cls.source / "tests" / "core_test.go").write_text("package tests\n")
        (cls.source / "README.md").write_text("docs\n")
        git(cls.source, "add", ".")
        git(cls.source, "commit", "-qm", "Cap retries")
        cfg = {"repos": {"o/lib": {"url": "-", "paths": ["src"]}},
               "workspaces": {"ws-a": ["o/lib"]}, "gates": {}}
        cls.app = App(cfg, {"DATA_DIR": str(root / "data"), "API_KEYS": "good-key:ws-a",
                            "GITHUB_TOKEN": "t", "MODEL": "test-model", "AGENT_VERSION": "v3"},
                      call_model=lambda *a: None, start_threads=False)
        cls.app.github = lambda: FakeGitHub(GOOD, [pr()] * 30)
        cls.app.clone_url = lambda repo: str(cls.source)
        cls.server = make_server(cls.app, "127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.dir.cleanup()
        service.LOG_ENABLED = True

    def call(self, method, path, body=None, browser="browser-one"):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Authorization": "Bearer good-key", "X-Browser-Id": browser,
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.loads(err.read())

    def test_check_then_add_makes_the_project_usable_in_this_browser_only(self):
        status, result = self.call("POST", "/v1/repos/check", {"url": "https://github.com/acme/widget"})
        self.assertEqual((status, result["ok"]), (200, True))

        status, result = self.call("POST", "/v1/repos/add", {"url": "acme/widget"})
        self.assertEqual((status, result["status"]), (202, "cloning"))
        for _ in range(100):
            added = self.call("GET", "/v1/repos")[1]["added"]
            if added and added[0]["status"] in ("ready", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(added[0]["status"], "ready", added)

        repos = self.call("GET", "/v1/repos")[1]["repos"]
        self.assertIn("acme/widget", repos)
        files = self.call("GET", "/v1/files?repo=acme/widget")[1]["files"]
        self.assertEqual(files, ["lib/core.go"])             # other languages; tests and docs skipped

        other = self.call("GET", "/v1/repos", browser="browser-two")[1]
        self.assertNotIn("acme/widget", other["repos"])
        self.assertEqual(other["added"], [])
        self.assertEqual(self.call("GET", "/v1/files?repo=acme/widget", browser="browser-two")[0], 403)

    def test_a_failing_project_is_refused_with_its_reason(self):
        self.app.github = lambda: FakeGitHub(GOOD, [pr(body="")] * 30)
        try:
            status, result = self.call("POST", "/v1/repos/add", {"url": "acme/quiet"})
        finally:
            self.app.github = lambda: FakeGitHub(GOOD, [pr()] * 30)
        self.assertEqual(status, 422)
        self.assertFalse(result["ok"])
        self.assertIn("description", result["reason"])
        self.assertNotIn("acme/quiet", [a["repo"] for a in self.call("GET", "/v1/repos")[1]["added"]])

    def test_a_bad_link_is_a_400(self):
        status, body = self.call("POST", "/v1/repos/check", {"url": "https://example.com/x"})
        self.assertEqual(status, 400)
        self.assertIn("GitHub", body["error"])


if __name__ == "__main__":
    unittest.main()
