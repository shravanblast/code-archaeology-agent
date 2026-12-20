"""The HTTP service, end to end, against a real git repository and a scripted model.

A real server is started on a free port and called over HTTP, so routing,
authentication, validation, jobs, memory, feedback and metrics are all tested
the way a client sees them. The model is scripted, so no network is used.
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

from archaeology.ingest import ingest_repo
from archaeology import service
from archaeology.service import App, RateLimiter, make_server, parse_keys

REASON = "Cap retries at three because five made the CI job time out."


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def scripted_model(sha):
    """Reads the owning commit, cites its reason, answers. Counts its calls."""
    plan = [
        ("read_commit", {"sha": sha}),
        ("cite", {"sha": sha, "quote": "five made the CI job time out"}),
        ("answer", {"text": "Three retries, because five made CI time out."}),
    ]
    calls = []

    def call(system, messages, tools):
        step = sum(1 for m in messages if m["role"] == "assistant")
        calls.append(step)
        name, args = plan[min(step, len(plan) - 1)]
        return {"text": "", "tool_calls": [{"id": f"t{step}", "name": name, "args": args}]}, 100

    call.calls = calls
    return call


class ServiceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        service.LOG_ENABLED = False
        cls.dir = tempfile.TemporaryDirectory()
        data = Path(cls.dir.name)
        repo = data / "repos" / "lib"
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "t@example.com")
        git(repo, "config", "user.name", "T")
        (repo / "src").mkdir()
        (repo / "src" / "net.py").write_text("".join(f"line{i}\n" for i in range(1, 11)))
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "Pin retries to 3", "-m", REASON)
        cls.sha = git(repo, "rev-parse", "HEAD")
        cfg = {"repos": {"o/lib": {"url": "-", "paths": ["src"]},
                         "o/other": {"url": "-", "paths": ["src"]}},
               "workspaces": {"ws-a": ["o/lib"], "ws-b": ["o/other"]},
               "gates": {}}
        cls.model = scripted_model(cls.sha)
        env = {"DATA_DIR": str(data), "API_KEYS": "good-key:ws-a,other-key:ws-b",
               "RATE_LIMIT_PER_HOUR": "100", "MODEL": "test-model",
               "AGENT_VERSION": "v3"}   # these tests pin v3's flow; v5's gate is tested below
        cls.app = App(cfg, env, call_model=cls.model, start_threads=False)
        ingest_repo(cls.app.store, "o/lib", repo, ["src"])
        threading.Thread(target=cls.app._worker, daemon=True).start()
        cls.server = make_server(cls.app, "127.0.0.1", 0)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.dir.cleanup()
        service.LOG_ENABLED = True

    def call(self, method, path, body=None, key="good-key", headers=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={**({"Authorization": f"Bearer {key}"} if key else {}),
                                              "Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if "json" in resp.headers["Content-Type"] else raw.decode()), resp.headers
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.loads(err.read()), err.headers

    def wait(self, job_id, key="good-key"):
        for _ in range(100):
            status, job, _ = self.call("GET", f"/v1/jobs/{job_id}", key=key)
            if job.get("status") in ("done", "failed"):
                return job
            time.sleep(0.05)
        self.fail("job did not finish")

    def ask(self, start=1, end=4, key="good-key", repo="o/lib"):
        return self.call("POST", "/v1/ask", {"repo": repo, "path": "src/net.py",
                                             "start": start, "end": end}, key=key)

    # -- security ----------------------------------------------------------------

    def test_a_request_without_a_key_is_refused(self):
        status, body, headers = self.call("GET", "/v1/repos", key=None)
        self.assertEqual(status, 401)
        self.assertIn("request_id", body)

    def test_a_wrong_key_is_refused(self):
        self.assertEqual(self.call("GET", "/v1/repos", key="nope")[0], 401)

    def test_a_key_only_sees_its_workspace(self):
        self.assertEqual(self.call("GET", "/v1/repos")[1]["repos"], ["o/lib"])
        self.assertEqual(self.ask(key="other-key")[0], 403)

    def test_paths_outside_the_tracked_sources_are_rejected(self):
        status, body, _ = self.call("POST", "/v1/ask", {"repo": "o/lib", "path": "../../etc/passwd",
                                                        "start": 1, "end": 2})
        self.assertEqual(status, 400)

    def test_bad_line_ranges_are_rejected(self):
        self.assertEqual(self.ask(start=5, end=2)[0], 400)
        self.assertEqual(self.ask(start=1, end=99)[0], 400)
        self.assertEqual(self.call("POST", "/v1/ask", {"repo": "o/lib"})[0], 400)

    def test_the_rate_limit_answers_429_with_retry_after(self):
        limited = App(self.app.cfg, {"DATA_DIR": self.dir.name, "API_KEYS": "k:ws-a",
                                     "RATE_LIMIT_PER_HOUR": "1"},
                      call_model=self.model, start_threads=False)
        server = make_server(limited, "127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base, self.base = self.base, f"http://127.0.0.1:{server.server_address[1]}"
        try:
            self.assertEqual(self.ask(start=1, end=2, key="k")[0], 202)
            status, _, headers = self.ask(start=1, end=2, key="k")
            self.assertEqual(status, 429)
            self.assertTrue(int(headers["Retry-After"]) > 0)
        finally:
            self.base = base
            server.shutdown()

    def test_another_clients_job_is_invisible(self):
        _, body, _ = self.ask(start=7, end=8)
        self.wait(body["job_id"])
        self.assertEqual(self.call("GET", f"/v1/jobs/{body['job_id']}", key="other-key")[0], 404)

    # -- the live workflow -----------------------------------------------------------

    def test_a_question_runs_as_a_job_and_returns_a_verified_answer(self):
        status, body, headers = self.ask(start=1, end=3)
        self.assertEqual(status, 202)
        self.assertTrue(headers["X-Request-ID"])
        job = self.wait(body["job_id"])
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["result"]["kind"], "answer")
        self.assertEqual(job["result"]["citations"][0]["quote"], "five made the CI job time out")
        self.assertEqual(job["request_id"], headers["X-Request-ID"])

    def test_v5_abstains_when_the_reason_gate_finds_nothing(self):
        def gate(system, messages, tools):
            self.assertIn("Pin retries to 3", messages[0]["text"])   # it reads the history
            return {"text": "", "tool_calls": [{"id": "g", "name": "record_gate", "args": {
                "coverage": "none", "explanation": "only says what changed"}}]}, 4
        v5 = App(self.app.cfg, {"DATA_DIR": self.dir.name, "API_KEYS": "good-key:ws-a",
                                "MODEL": "test-model", "AGENT_VERSION": "v5"},
                 call_model=lambda *a: self.fail("the agent must not run"),
                 call_gate=gate, start_threads=False)
        request, job = {"repo": "o/lib", "path": "src/net.py", "start": 5, "end": 8}, "v5-job"
        v5.store.put_job(job, "req", "good-key", "ws-a", request)
        v5.run_job(job, "req", "good-key", "ws-a", request)
        result = v5.store.job(job, "good-key")["result"]
        self.assertEqual(result["kind"], "abstain")
        self.assertEqual(result["stop"], "gate")

    def test_memory_serves_the_same_lines_without_calling_the_model(self):
        _, first, _ = self.ask(start=2, end=5)
        self.wait(first["job_id"])
        before = len(self.model.calls)
        _, second, _ = self.ask(start=2, end=5)
        job = self.wait(second["job_id"])
        self.assertEqual(job["cached"], 1)
        self.assertEqual(len(self.model.calls), before)

    def test_feedback_is_recorded_and_counted(self):
        _, body, _ = self.ask(start=3, end=6)
        self.wait(body["job_id"])
        status, _, _ = self.call("POST", f"/v1/jobs/{body['job_id']}/feedback", {"rating": 1})
        self.assertEqual(status, 200)
        self.assertEqual(self.call("POST", f"/v1/jobs/{body['job_id']}/feedback", {"rating": 5})[0], 400)
        self.assertGreaterEqual(self.app.store.job_stats()["feedback_up"], 1)

    # -- operations -------------------------------------------------------------------------

    def test_health_and_metrics_need_no_key(self):
        status, body, _ = self.call("GET", "/healthz", key=None)
        self.assertEqual((status, body["ready"]), (200, True))
        status, text, _ = self.call("GET", "/metrics", key=None)
        self.assertEqual(status, 200)
        self.assertIn("archaeology_http_requests_total", text)

    def test_the_web_ui_is_served_with_a_content_security_policy(self):
        with urllib.request.urlopen(self.base + "/") as resp:
            self.assertIn("default-src 'self'", resp.headers["Content-Security-Policy"])
            self.assertIn(b"Why is this code", resp.read())


class RateLimiterTest(unittest.TestCase):
    def test_the_window_refuses_then_frees_up(self):
        limiter = RateLimiter(2)
        self.assertEqual(limiter.check("c", now=1000), 0)
        self.assertEqual(limiter.check("c", now=1001), 0)
        self.assertGreater(limiter.check("c", now=1002), 0)
        self.assertEqual(limiter.check("c", now=4601), 0)
        self.assertEqual(limiter.check("other", now=1002), 0)


class KeysTest(unittest.TestCase):
    def test_keys_parse_to_workspaces(self):
        self.assertEqual(parse_keys("a:ws-1, b:ws-2,broken"), {"a": "ws-1", "b": "ws-2"})


if __name__ == "__main__":
    unittest.main()
