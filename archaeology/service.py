"""The production service: a secure HTTP API, async jobs, background ingestion.

Standard library only, like the rest of the project.

    POST /v1/ask                   queue a question             -> 202 {job_id}
    GET  /v1/jobs/{id}             poll it                      -> status, answer, trace
    POST /v1/jobs/{id}/feedback    thumbs up or down
    GET  /v1/repos | /v1/files | /v1/code      what the caller may ask about
    GET  /healthz                  liveness and readiness
    GET  /metrics                  Prometheus text   (/metrics.json for JSON)
    GET  /                         the live web UI

Security
    Every /v1 route needs an API key (Authorization: Bearer ... or X-API-Key).
    Each key maps to a workspace, and the workspace decides which repositories
    the caller can read, so the store's entitlement check is the authorization.
    Keys are compared in constant time and never logged; logs carry a short
    hash instead. Input is validated before any work is queued: the repository
    must be in the caller's workspace, the path must be a tracked source file,
    and the line range is bounded.

Reliability and cost
    Per-key rate limit on questions, a global daily token budget, bounded
    request bodies, a step budget per question, and long-term memory: a result
    is reused when the same lines are still owned by the same commits.

Observability
    Every request gets an id, returned as X-Request-ID, and carried into its job
    and every log line it causes. Logs are one JSON object per line.
"""
import contextvars
import hashlib
import hmac
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import candidate
from . import config as cfgmod
from . import models
from .agent import run_agent
from .gate import GATE_MODEL, gated, window_view
from .github import GitHub
from .ingest import enrich_commits, enrich_issues, git, ingest_repo
from .retrieve import V4_FEATURES, code_lines, gather
from .store import Store

WEB = Path(__file__).parent / "web" / "index.html"
MAX_BODY = 8 * 1024
MAX_SPAN = 80              # lines per question
MAX_QUESTION = 300         # characters
REQUEST_ID = contextvars.ContextVar("request_id", default="-")
LOG_ENABLED = True
MAX_ADDED = 3              # projects one browser may add
CLONE_TIMEOUT = 300        # seconds
SOURCE_EXTENSIONS = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".go", ".rs", ".java", ".kt",
                     ".scala", ".rb", ".php", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".swift",
                     ".m", ".lua", ".dart", ".ex", ".exs", ".clj", ".hs", ".ml", ".jl", ".r",
                     ".sh", ".sql", ".vue", ".svelte", ".ql", ".qll", ".kts", ".groovy", ".pl",
                     ".pm", ".ps1", ".zig", ".nim", ".erl", ".fs", ".vb", ".cxx", ".hh", ".mm",
                     ".elm", ".purs", ".proto", ".tf"}
SKIP_PARTS = ("test", "tests", "spec", "vendor", "node_modules", "third_party", "dist", "build")
MAX_FILES = 5000
BROWSER_ID = re.compile(r"[A-Za-z0-9-]{8,64}")


def log(event, level="info", **fields):
    """One JSON object per line on stdout, which any log collector can ingest."""
    if not LOG_ENABLED:
        return
    record = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
              "level": level, "event": event, "request_id": REQUEST_ID.get(), **fields}
    print(json.dumps(record, default=str), flush=True)


def client_id(key):
    """A stable, non-reversible label for a key, safe to log and store."""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def parse_keys(spec):
    """API_KEYS="key1:ws-core,key2:ws-partner" -> {key: workspace}."""
    keys = {}
    for item in (spec or "").split(","):
        key, _, workspace = item.strip().partition(":")
        if key and workspace:
            keys[key] = workspace
    return keys


class RateLimiter:
    """Sliding one-hour window per client."""

    def __init__(self, per_hour):
        self.per_hour = per_hour
        self.seen = defaultdict(deque)
        self.lock = threading.Lock()

    def check(self, client, now=None):
        """Return 0 if allowed (and record it), else seconds until a slot frees."""
        now = now or time.time()
        with self.lock:
            window = self.seen[client]
            while window and window[0] <= now - 3600:
                window.popleft()
            if len(window) >= self.per_hour:
                return int(window[0] + 3600 - now) + 1
            window.append(now)
            return 0


class Metrics:
    """Counters and latency summaries, exposed as Prometheus text or JSON."""

    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.time()
        self.counters = defaultdict(int)
        self.latency = defaultdict(lambda: [0, 0.0, 0.0])      # count, sum, max

    def inc(self, name, value=1, **labels):
        with self.lock:
            self.counters[(name, tuple(sorted(labels.items())))] += value

    def observe(self, name, seconds, **labels):
        with self.lock:
            entry = self.latency[(name, tuple(sorted(labels.items())))]
            entry[0] += 1
            entry[1] += seconds
            entry[2] = max(entry[2], seconds)

    def snapshot(self):
        with self.lock:
            counters = [{"name": n, "labels": dict(l), "value": v} for (n, l), v in self.counters.items()]
            latency = [{"name": n, "labels": dict(l), "count": c, "sum": round(s, 4), "max": round(m, 4)}
                       for (n, l), (c, s, m) in self.latency.items()]
        return {"uptime_seconds": int(time.time() - self.started),
                "counters": counters, "latency": latency}

    def prometheus(self, extra):
        lines = [f"archaeology_uptime_seconds {int(time.time() - self.started)}"]
        snap = self.snapshot()

        def labels(d):
            return "{" + ",".join(f'{k}="{v}"' for k, v in sorted(d.items())) + "}" if d else ""

        for c in snap["counters"]:
            lines.append(f"archaeology_{c['name']}{labels(c['labels'])} {c['value']}")
        for h in snap["latency"]:
            lines.append(f"archaeology_{h['name']}_seconds_count{labels(h['labels'])} {h['count']}")
            lines.append(f"archaeology_{h['name']}_seconds_sum{labels(h['labels'])} {h['sum']}")
            lines.append(f"archaeology_{h['name']}_seconds_max{labels(h['labels'])} {h['max']}")
        for name, value in extra.items():
            lines.append(f"archaeology_{name} {value}")
        return "\n".join(lines) + "\n"


class TokenBudget:
    """A global daily token cap, so a public demo cannot run up the bill."""

    def __init__(self, per_day):
        self.per_day = per_day
        self.day = None
        self.used = 0
        self.lock = threading.Lock()

    def _roll(self):
        today = datetime.now(timezone.utc).date()
        if today != self.day:
            self.day, self.used = today, 0

    def exhausted(self):
        with self.lock:
            self._roll()
            return self.per_day > 0 and self.used >= self.per_day

    def spend(self, tokens):
        with self.lock:
            self._roll()
            self.used += tokens


class App:
    """Everything the HTTP handler needs, built once at startup."""

    def __init__(self, cfg, env=None, call_model=None, start_threads=True, call_gate=None):
        env = env if env is not None else os.environ
        self.cfg = cfg
        self.data = Path(env.get("DATA_DIR", "."))
        self.repos_root = self.data / "repos"
        self.store = Store(str(self.data / "store" / "evidence.db"))
        self.keys = parse_keys(env.get("API_KEYS", ""))
        self.model = env.get("MODEL", "claude-haiku-5-5")
        # v4 adds linked issues, diffs and the answer check; v5 adds the reason gate
        # before the agent. Memory is keyed by version too, so switching never
        # serves an answer the other version gave.
        self.agent_version = env.get("AGENT_VERSION", "v5")
        self.features = V4_FEATURES if self.agent_version in ("v4", "v5") else frozenset()
        self.gate_model = env.get("GATE_MODEL", GATE_MODEL)
        self._call_gate = call_gate
        self.memory_key = f"{self.model}:{self.agent_version}"
        self.github_token = env.get("GITHUB_TOKEN")
        self.cost_per_mtok = float(env.get("TOKEN_COST_PER_MILLION", "0") or 0)
        self.limiter = RateLimiter(int(env.get("RATE_LIMIT_PER_HOUR", "20")))
        self.budget = TokenBudget(int(env.get("DAILY_TOKEN_BUDGET", "2000000")))
        self.ingest_every = int(env.get("INGEST_INTERVAL_MINUTES", "360")) * 60
        self.metrics = Metrics()
        self.jobs = queue.Queue()
        self.ready = threading.Event()
        self.ingest_state = {"last_run": None, "last_error": None, "commits": {}}
        self._call_model = call_model
        self._files = {}
        # Projects added from the page: {owner: {repo: {"status", "detail"}}}, where the
        # owner is one key in one browser. Kept in memory: on Render's free plan the
        # disk does not survive a restart either, so they are re-added after one.
        self.added = defaultdict(dict)
        self.added_lock = threading.Lock()
        self.clone_lock = threading.Lock()
        self.check_limiter = RateLimiter(int(env.get("REPO_CHECKS_PER_HOUR", "30")))
        self.github = lambda: GitHub(token=self.github_token,
                                     cache_dir=str(self.data / "cache" / "github"))
        self.clone_url = lambda repo: f"https://github.com/{repo}.git"
        if start_threads:
            for i in range(int(env.get("WORKERS", "2"))):
                threading.Thread(target=self._worker, name=f"worker-{i}", daemon=True).start()
            threading.Thread(target=self._ingest_loop, name="ingest", daemon=True).start()
        else:
            self.ready.set()

    # -- model access, created lazily so the service starts without a key ------

    def call_gate(self):
        """The reason gate's model (v5): a stronger reader than the agent's."""
        if self._call_gate is None:
            self._call_gate = models.anthropic_caller(self.gate_model,
                                                      max_tokens=cfgmod.MAX_OUTPUT_TOKENS)
        return self._call_gate

    def call_model(self):
        if self._call_model is None:
            self._call_model = models.anthropic_caller(
                self.model, max_tokens=cfgmod.MAX_OUTPUT_TOKENS,
                cache_dir=str(self.data / "cache" / "model"))
        return self._call_model

    # -- what a caller may see --------------------------------------------------

    def workspace_for(self, key):
        for known, workspace in self.keys.items():
            if hmac.compare_digest(known.encode(), key.encode()):
                return workspace
        return None

    def allowed(self, workspace):
        return cfgmod.entitled_repos(self.cfg, workspace)

    def repo_path(self, repo):
        if repo in self.cfg["repos"]:
            return self.repos_root / repo.split("/")[1]
        return self.repos_root / "added" / repo.replace("/", "__")

    def ignored(self, repo):
        return self.cfg["repos"].get(repo, {}).get("blame_ignore_revs", [])

    def files(self, repo):
        """Tracked non-test source files, cached until the next ingest."""
        if repo not in self._files and repo not in self.cfg["repos"]:
            listed = git(self.repo_path(repo), "ls-files").splitlines()
            self._files[repo] = [
                f for f in listed
                if Path(f).suffix.lower() in SOURCE_EXTENSIONS
                and not any(part.lower() in SKIP_PARTS for part in Path(f).parts[:-1])
                and not Path(f).name.lower().startswith(("test_", "test."))
                and not f.endswith(".min.js")][:MAX_FILES]
        if repo not in self._files:
            paths = self.cfg["repos"][repo]["paths"]
            listed = git(self.repo_path(repo), "ls-files", *[f"{p}/*.py" for p in paths]).splitlines()
            self._files[repo] = [f for f in listed if "/tests/" not in f and "/test_" not in f]
        return self._files[repo]

    # -- projects added from the page -------------------------------------------------

    def ready_added(self, owner):
        with self.added_lock:
            return {r for r, v in self.added.get(owner, {}).items() if v["status"] == "ready"}

    def added_list(self, owner):
        with self.added_lock:
            return [{"repo": r, **v} for r, v in self.added.get(owner, {}).items()]

    def check_repo(self, text):
        """Run the suitability check. Raises ValueError with a message for the user."""
        repo = candidate.parse_repo(text)
        if not self.github_token:
            raise ValueError("This server has no GitHub token, so it cannot fetch pull-request text.")
        return candidate.assess(self.github(), repo, known=self.cfg["repos"])

    def add_repo(self, owner, text):
        """Check, then clone and index in the background. Returns the check's result."""
        result = self.check_repo(text)
        if not result["ok"]:
            return result
        repo = result["repo"]
        with self.added_lock:
            mine = self.added[owner]
            if repo not in mine and len(mine) >= MAX_ADDED:
                raise ValueError(f"You can add up to {MAX_ADDED} projects.")
            if mine.get(repo, {}).get("status") in ("cloning", "indexing", "ready"):
                return result
            mine[repo] = {"status": "cloning", "detail": "downloading the full history"}
        threading.Thread(target=self._clone_and_index, args=(owner, repo, result.get("_prs", [])),
                         daemon=True).start()
        return result

    def _set_added(self, owner, repo, status, detail, examples=()):
        with self.added_lock:
            self.added[owner][repo] = {"status": status, "detail": detail, "examples": list(examples)}

    def _clone_and_index(self, owner, repo, prs=()):
        """One clone at a time, so a large project cannot starve the questions."""
        REQUEST_ID.set("add-repo")
        path = self.repo_path(repo)
        try:
            with self.clone_lock:
                if not (path / ".git").exists():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    log("added_clone_started", repo=repo)
                    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
                    subprocess.run(["git", "clone", "--quiet", "--no-tags", self.clone_url(repo), str(path)],
                                   check=True, capture_output=True, timeout=CLONE_TIMEOUT, env=env)
                self._set_added(owner, repo, "indexing", "reading the commit history")
                result = ingest_repo(self.store, repo, path, ["."])
                self._files.pop(repo, None)
                files = len(self.files(repo))
                if not files:
                    raise ValueError("no source files found")
                self._set_added(owner, repo, "indexing", "finding lines written by described pull requests")
                try:                                    # best effort: the project works without them
                    examples = candidate.suggest_examples(self.github(), repo, path, prs, self.files(repo))
                except Exception as err:
                    examples = []
                    log("added_examples_failed", "warning", repo=repo, error=str(err)[:200])
            self._set_added(owner, repo, "ready", f"{result['commits']:,} commits · {files:,} source files",
                            examples)
            log("added_repo_ready", repo=repo, commits=result["commits"], files=files)
        except subprocess.TimeoutExpired:
            self._set_added(owner, repo, "failed", "downloading took too long")
        except Exception as err:
            self._set_added(owner, repo, "failed", f"{type(err).__name__}: {err}"[:200])
            log("added_repo_failed", "warning", repo=repo, error=str(err)[:200])

    # -- background ingestion -----------------------------------------------------

    def _ingest_loop(self):
        """Clone if missing, then pull and ingest on a schedule. Readiness follows
        the first successful pass; failures are logged and retried, never fatal."""
        REQUEST_ID.set("ingest")
        while True:
            try:
                self.ingest_once()
                self.ready.set()
                wait = self.ingest_every
            except Exception as err:                       # keep serving on failure
                self.ingest_state["last_error"] = f"{type(err).__name__}: {err}"[:300]
                self.metrics.inc("ingest_failures_total")
                log("ingest_failed", "error", error=self.ingest_state["last_error"])
                wait = 60
            time.sleep(wait)

    def ingest_once(self):
        started = time.time()
        for repo, spec in self.cfg["repos"].items():
            path = self.repo_path(repo)
            if not (path / ".git").exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                log("clone_started", repo=repo)
                subprocess.run(["git", "clone", "--quiet", spec["url"], str(path)], check=True)
            else:
                subprocess.run(["git", "-C", str(path), "pull", "--quiet", "--ff-only"],
                               check=False, capture_output=True)
            result = ingest_repo(self.store, repo, path, spec["paths"])
            self.ingest_state["commits"][repo] = result["commits"]
        self._files.clear()
        self.ingest_state["last_run"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.ingest_state["last_error"] = None
        self.metrics.observe("ingest", time.time() - started)
        log("ingest_done", seconds=round(time.time() - started, 1), commits=self.ingest_state["commits"])

    # -- jobs ------------------------------------------------------------------------

    def submit(self, client, workspace, request):
        job_id = uuid.uuid4().hex[:16]
        self.store.put_job(job_id, REQUEST_ID.get(), client, workspace, request)
        self.jobs.put((job_id, REQUEST_ID.get(), client, workspace, request))
        self.metrics.inc("jobs_submitted_total")
        log("job_queued", job_id=job_id, client=client, repo=request["repo"])
        return job_id

    def _worker(self):
        while True:
            job = self.jobs.get()
            try:
                self.run_job(*job)
            finally:
                self.jobs.task_done()

    def run_job(self, job_id, request_id, client, workspace, request):
        """Answer one question: memory first, then the agent."""
        REQUEST_ID.set(request_id)
        started = time.time()
        self.store.update_job(job_id, status="running")
        repo, path = request["repo"], request["path"]
        start, end = request["start"], request["end"]
        try:
            allowed = self.allowed(workspace) | ({repo} if request.get("added") else set())
            repo_dir = self.repo_path(repo)
            evidence = gather(self.store, repo, repo_dir, path, start, end, allowed,
                              ignore_revs=self.ignored(repo), features=self.features)
            owners = ",".join(sorted(evidence.shas))
            remembered = self.store.recall(repo, path, start, end, owners, self.memory_key, allowed)
            if remembered:
                self.store.update_job(job_id, status="done", result=remembered, cached=1)
                self.metrics.inc("jobs_total", outcome=remembered["kind"], source="memory")
                self.metrics.inc("memory_hits_total")
                log("job_done", job_id=job_id, outcome=remembered["kind"], source="memory",
                    seconds=round(time.time() - started, 2))
                return
            self._enrich(repo, evidence.shas)
            question = request.get("question") or (
                f"Why is the code at {path} lines {start}-{end} written this way?")
            code = code_lines(repo_dir, path, start, end)
            run = lambda: run_agent(evidence, question, code, self._logged_model(job_id))
            if self.agent_version == "v5":
                view = window_view(self.store, repo, allowed, repo_dir, path, start, end,
                                   self.ignored(repo))
                result = gated(view, self.call_gate(), run)
            else:
                result = run()
            public = {k: v for k, v in result.items() if k != "trace"}
            public["tools"] = [{"step": t.get("step"), "tool": t.get("tool"), "args": t.get("args", "")}
                               for t in result["trace"] if t.get("tool")]
            public["owners"] = evidence.summary()
            failed = result["stop"].startswith("model_error")
            self.store.update_job(job_id, status="failed" if failed else "done",
                                  result=public, tokens=result["tokens"],
                                  error=result["stop"] if failed else None)
            self.budget.spend(result["tokens"])
            self.metrics.inc("tokens_total", result["tokens"], model=self.model)
            self.metrics.inc("jobs_total", outcome=result["kind"], source="agent")
            self.metrics.inc("rejected_quotes_total", result["rejected_quotes"])
            self.metrics.inc("injection_hits_total", result["injection_hits"])
            if failed:
                self.metrics.inc("model_errors_total")
            elif result["kind"] in ("answer", "abstain"):
                self.store.remember(repo, path, start, end, owners, self.memory_key, public)
            log("job_done", "error" if failed else "info", job_id=job_id, outcome=result["kind"],
                stop=result["stop"], tokens=result["tokens"], steps=result["steps"],
                seconds=round(time.time() - started, 2))
        except Exception as err:
            self.store.update_job(job_id, status="failed", error=f"{type(err).__name__}: {err}"[:300])
            self.metrics.inc("jobs_total", outcome="error", source="agent")
            log("job_failed", "error", job_id=job_id, error=f"{type(err).__name__}: {err}"[:300])
        finally:
            self.metrics.observe("job", time.time() - started)

    def _logged_model(self, job_id):
        """Wrap the model so every call is logged with its tokens and latency."""
        inner = self.call_model()

        def call(system, messages, tools):
            t = time.time()
            reply, spent = inner(system, messages, tools)
            self.metrics.observe("model_call", time.time() - t, model=self.model)
            log("model_call", job_id=job_id, tokens=spent, cached=spent == 0,
                tools=[c["name"] for c in reply["tool_calls"]], ms=int((time.time() - t) * 1000))
            return reply, spent

        return call

    def _enrich(self, repo, shas):
        """Fetch pull-request text for owning commits GitHub was never asked about,
        and (v4) the issues their text links to. Responses are cached on disk."""
        if not self.github_token:
            return
        unknown = [s for s in shas if self.store.pr_check(repo, s, {repo}) is None]
        if not unknown and not self.features:
            return
        github = GitHub(token=self.github_token, cache_dir=str(self.data / "cache" / "github"))
        try:
            if unknown:
                enrich_commits(self.store, repo, github, unknown)
            if self.features:
                enrich_issues(self.store, repo, github, list(shas), {repo})
            self.metrics.inc("github_requests_total", github.stats["requests"])
        except Exception as err:                     # enrichment is best effort
            log("enrich_failed", "warning", repo=repo, error=str(err)[:200])

    # -- metrics -----------------------------------------------------------------------

    def gauges(self):
        stats = self.store.job_stats()
        tokens = self.budget.used
        gauges = {"ready": int(self.ready.is_set()), "queue_depth": self.jobs.qsize(),
                  "tokens_today": tokens, "memory_entries": stats["memory_entries"],
                  "feedback_up_total": stats["feedback_up"], "feedback_down_total": stats["feedback_down"]}
        if self.cost_per_mtok:
            gauges["estimated_cost_today_usd"] = round(tokens / 1e6 * self.cost_per_mtok, 4)
        return gauges


class Handler(BaseHTTPRequestHandler):
    app = None                 # set by make_server
    server_version = "archaeology"
    sys_version = ""

    # quiet the default stderr access log; we log JSON instead
    def log_message(self, *args):
        pass

    def _send(self, status, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else (
            json.dumps(body, default=str).encode() if ctype == "application/json" else body.encode())
        self.send_response(status)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "json" in ctype or "text" in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Request-ID", REQUEST_ID.get())
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        if ctype == "text/html":
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                             "font-src https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; "
                             "connect-src 'self'; frame-ancestors 'none'")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        self._status = status

    def _error(self, status, message, headers=None):
        self._send(status, {"error": message, "request_id": REQUEST_ID.get()}, headers=headers)

    def _handle(self, method):
        incoming = self.headers.get("X-Request-ID", "")
        REQUEST_ID.set(incoming if re.fullmatch(r"[A-Za-z0-9-]{8,64}", incoming) else uuid.uuid4().hex[:16])
        started, self._status = time.time(), 500
        route = urlparse(self.path).path
        try:
            self._route(method, route)
        except Exception as err:
            log("unhandled_error", "error", route=route, error=f"{type(err).__name__}: {err}"[:300])
            self._error(500, "internal error")
        finally:
            label = re.sub(r"/v1/jobs/[^/]+", "/v1/jobs/:id", route)
            app = self.app
            app.metrics.inc("http_requests_total", route=label, status=self._status)
            app.metrics.observe("http_request", time.time() - started, route=label)
            if route not in ("/healthz", "/metrics", "/metrics.json"):
                log("http_request", method=method, route=label, status=self._status,
                    ms=int((time.time() - started) * 1000), client=getattr(self, "_client", None))

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    # -- routing ------------------------------------------------------------------------

    def _route(self, method, route):
        app = self.app
        if method == "GET" and route == "/":
            return self._send(200, WEB.read_bytes(), "text/html")
        if method == "GET" and route == "/healthz":
            ready = app.ready.is_set()
            return self._send(200, {"status": "ok" if ready else "starting", "ready": ready,
                                    "ingest": app.ingest_state, "queue_depth": app.jobs.qsize(),
                                    "model_key_present": bool(os.environ.get("ANTHROPIC_API_KEY")),
                                    "agent_version": app.agent_version,
                                    "github_token_present": bool(app.github_token)})
        if method == "GET" and route == "/metrics":
            return self._send(200, app.metrics.prometheus(app.gauges()), "text/plain")
        if method == "GET" and route == "/metrics.json":
            return self._send(200, {**app.metrics.snapshot(), "gauges": app.gauges(),
                                    "store": app.store.job_stats()})
        if not route.startswith("/v1/"):
            return self._error(404, "not found")

        key = self.headers.get("X-API-Key") or ""
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            key = auth[7:].strip()
        workspace = app.workspace_for(key) if key else None
        if not workspace:
            app.metrics.inc("auth_failures_total")
            return self._error(401, "missing or invalid API key", {"WWW-Authenticate": "Bearer"})
        self._client = client_id(key)
        browser = self.headers.get("X-Browser-Id", "")
        self._owner = f"{self._client}:{browser if BROWSER_ID.fullmatch(browser) else '-'}"
        added = app.ready_added(self._owner)
        allowed = app.allowed(workspace) | added
        query = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}

        if method == "GET" and route == "/v1/repos":
            return self._send(200, {"workspace": workspace, "repos": sorted(allowed),
                                    "added": app.added_list(self._owner)})
        if method == "POST" and route in ("/v1/repos/check", "/v1/repos/add"):
            return self._repo_request(route.endswith("add"))
        if method == "GET" and route == "/v1/files":
            repo = query.get("repo", "")
            if repo not in allowed:
                return self._error(403, "repository not in your workspace")
            return self._send(200, {"repo": repo, "files": app.files(repo)})
        if method == "GET" and route == "/v1/code":
            repo, path = query.get("repo", ""), query.get("path", "")
            if repo not in allowed:
                return self._error(403, "repository not in your workspace")
            if path not in app.files(repo):
                return self._error(404, "not a tracked source file")
            lines = git(app.repo_path(repo), "show", f"HEAD:{path}").splitlines()
            return self._send(200, {"repo": repo, "path": path, "lines": lines})
        if method == "POST" and route == "/v1/ask":
            return self._ask(workspace, allowed, added)
        found = re.fullmatch(r"/v1/jobs/([0-9a-f]{16})(/feedback)?", route)
        if found and method == "GET" and not found.group(2):
            job = app.store.job(found.group(1), self._client)
            return self._send(200, job) if job else self._error(404, "no such job")
        if found and method == "POST" and found.group(2):
            return self._feedback(found.group(1))
        return self._error(404, "not found")

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("request body too large")
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise ValueError("body must be JSON")
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        return body

    def _repo_request(self, add):
        app = self.app
        wait = app.check_limiter.check(self._client)
        if wait:
            return self._error(429, "too many repository checks; try again later", {"Retry-After": str(wait)})
        try:
            text = str(self._body().get("url", ""))[:300]
            result = app.add_repo(self._owner, text) if add else app.check_repo(text)
        except ValueError as err:
            return self._error(400, str(err))
        except Exception as err:                        # GitHub down or rate limited
            log("repo_check_failed", "warning", error=str(err)[:200])
            return self._error(502, "could not reach GitHub to check this repository; try again")
        app.metrics.inc("repo_checks_total", outcome="pass" if result["ok"] else "fail")
        result = {k: v for k, v in result.items() if not k.startswith("_")}
        if add and result["ok"]:
            return self._send(202, {**result, "status": "cloning"})
        return self._send(200 if result["ok"] else 422, result)

    def _ask(self, workspace, allowed, added=frozenset()):
        app = self.app
        try:
            body = self._body()
            repo, path = str(body.get("repo", "")), str(body.get("path", ""))
            start, end = int(body.get("start")), int(body.get("end"))
            question = str(body.get("question") or "")[:MAX_QUESTION]
        except (TypeError, ValueError) as err:
            return self._error(400, str(err) if "body" in str(err) else
                               "repo, path, start and end are required; start and end are integers")
        if repo not in allowed:
            return self._error(403, "repository not in your workspace")
        if not app.ready.is_set():
            return self._error(503, "still ingesting history; try again shortly", {"Retry-After": "30"})
        if path not in app.files(repo):
            return self._error(400, "path must be a tracked, non-test source file in that repository")
        length = len(git(app.repo_path(repo), "show", f"HEAD:{path}").splitlines())
        if not (1 <= start <= end <= length) or end - start + 1 > MAX_SPAN:
            return self._error(400, f"lines must satisfy 1 <= start <= end <= {length}, at most {MAX_SPAN} lines")
        if app.budget.exhausted():
            app.metrics.inc("budget_refusals_total")
            return self._error(503, "daily model budget reached; try again tomorrow")
        wait = app.limiter.check(self._client)
        if wait:
            app.metrics.inc("rate_limited_total")
            return self._error(429, "rate limit reached", {"Retry-After": str(wait)})
        job_id = app.submit(self._client, workspace,
                            {"repo": repo, "path": path, "start": start, "end": end, "question": question,
                             "added": repo in added})
        return self._send(202, {"job_id": job_id, "status": "queued", "poll": f"/v1/jobs/{job_id}"})

    def _feedback(self, job_id):
        app = self.app
        if not app.store.job(job_id, self._client):
            return self._error(404, "no such job")
        try:
            body = self._body()
            rating = int(body.get("rating"))
        except (TypeError, ValueError):
            return self._error(400, "rating must be 1 or -1")
        if rating not in (1, -1):
            return self._error(400, "rating must be 1 or -1")
        app.store.put_feedback(job_id, self._client, rating, str(body.get("comment") or "")[:1000])
        app.metrics.inc("feedback_total", rating="up" if rating > 0 else "down")
        log("feedback", job_id=job_id, rating=rating)
        return self._send(200, {"ok": True})


def make_server(app, host="0.0.0.0", port=8000):
    handler = type("BoundHandler", (Handler,), {"app": app})
    return ThreadingHTTPServer((host, port), handler)


def bootstrap(env):
    """Give a fresh data directory a starting point: the seed store and the
    clones baked into the image. Anything already there is left alone, so a
    persistent disk keeps its jobs, memory and newer history across deploys."""
    import shutil
    data = Path(env.get("DATA_DIR", "."))
    db = data / "store" / "evidence.db"
    seed = Path(env.get("SEED_DIR", "seed")) / "evidence.db"
    if not db.exists() and seed.exists():
        db.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(seed, db)
        log("seeded_store", source=str(seed))
    baked = Path(env.get("SEED_REPOS", ""))
    if env.get("SEED_REPOS") and baked.is_dir():
        for clone in baked.iterdir():
            target = data / "repos" / clone.name
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(clone, target, symlinks=True)
                log("seeded_repo", repo=clone.name)


def serve(cfg, env=None):
    env = env if env is not None else os.environ
    bootstrap(env)
    app = App(cfg, env)
    if not app.keys:
        log("no_api_keys", "warning", hint="set API_KEYS=key:workspace,... or every /v1 call is refused")
    port = int(env.get("PORT", "8000"))
    server = make_server(app, port=port)
    log("listening", port=port, model=app.model, workers=int(env.get("WORKERS", "2")))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    cfgmod.load_env()
    sys.exit(serve(cfgmod.load()))
