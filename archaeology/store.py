"""Evidence store. Every read is scoped to the caller's entitled repos.

Access control lives here, below the agent, so untrusted repo text cannot reach
a model on behalf of a workspace that is not entitled to it.
"""
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .config import PRIMARY_SOURCES

SCHEMA = """
CREATE TABLE IF NOT EXISTS commits (
    repo TEXT NOT NULL, sha TEXT NOT NULL,
    authored TEXT, subject TEXT, body TEXT,
    PRIMARY KEY (repo, sha)
);
CREATE TABLE IF NOT EXISTS discussions (
    repo TEXT NOT NULL, sha TEXT NOT NULL,
    source TEXT NOT NULL, ref TEXT NOT NULL,
    author TEXT, body TEXT,
    PRIMARY KEY (repo, sha, source, ref)
);
CREATE INDEX IF NOT EXISTS discussions_by_commit ON discussions (repo, sha);
-- Which commits GitHub was asked about. pull is NULL when the commit landed
-- without a pull request, which is what lets "no reason recorded" be confirmed
-- rather than assumed.
CREATE TABLE IF NOT EXISTS pr_checks (
    repo TEXT NOT NULL, sha TEXT NOT NULL, pull TEXT,
    PRIMARY KEY (repo, sha)
);
-- Long-term memory: a verified result for one code location, keyed by the
-- exact set of commits that owned it. When blame changes, the key changes, so a
-- stale answer can never be served for code that has since been rewritten.
CREATE TABLE IF NOT EXISTS answers (
    repo TEXT NOT NULL, path TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
    owners TEXT NOT NULL, model TEXT NOT NULL, result TEXT NOT NULL, created TEXT NOT NULL,
    hits INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo, path, start, end, owners, model)
);
-- Questions run as jobs, so a slow agent never holds an HTTP request open.
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, request_id TEXT, client TEXT, workspace TEXT,
    status TEXT NOT NULL, request TEXT NOT NULL, result TEXT, error TEXT,
    tokens INTEGER NOT NULL DEFAULT 0, cached INTEGER NOT NULL DEFAULT 0,
    created TEXT NOT NULL, started TEXT, finished TEXT
);
CREATE TABLE IF NOT EXISTS feedback (
    job_id TEXT NOT NULL, client TEXT, rating INTEGER NOT NULL, comment TEXT,
    created TEXT NOT NULL, PRIMARY KEY (job_id, client)
);
"""

# Full-text index over every piece of evidence. Kept beside the base tables and
# updated row by row on every write, so new history is searchable immediately:
# there is no index to rebuild.
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5(
    repo UNINDEXED, sha UNINDEXED, source UNINDEXED, ref UNINDEXED, subject, body,
    tokenize = 'porter unicode61'
);
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    """SQLite-backed evidence store, opened once per process."""

    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        # One connection may be used from the service's worker threads; a lock
        # around writes keeps that safe, and WAL lets reads proceed meanwhile.
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        try:
            self.db.executescript(FTS_SCHEMA)
            self.fts = True
        except sqlite3.OperationalError:       # SQLite built without FTS5
            self.fts = False
        if self.fts and not self.db.execute("SELECT 1 FROM evidence_fts LIMIT 1").fetchone():
            self._backfill_fts()

    def _backfill_fts(self):
        """Index evidence written before the full-text index existed."""
        with self.lock:
            self.db.execute(
                "INSERT INTO evidence_fts (repo, sha, source, ref, subject, body) "
                "SELECT repo, sha, 'commit', sha, subject, body FROM commits")
            self.db.execute(
                "INSERT INTO evidence_fts (repo, sha, source, ref, subject, body) "
                "SELECT repo, sha, source, ref, '', body FROM discussions")
            self.db.commit()

    def _index(self, repo, sha, source, ref, subject, body):
        if not self.fts:
            return
        self.db.execute("DELETE FROM evidence_fts WHERE repo=? AND sha=? AND source=? AND ref=?",
                        (repo, sha, source, ref))
        self.db.execute("INSERT INTO evidence_fts (repo, sha, source, ref, subject, body) "
                        "VALUES (?,?,?,?,?,?)", (repo, sha, source, ref, subject or "", body or ""))

    # -- writes: keyed by immutable ids, so re-ingesting is a no-op ------------

    def put_commit(self, repo, sha, authored, subject, body):
        with self.lock:
            known = self.db.execute("SELECT subject, body FROM commits WHERE repo=? AND sha=?",
                                    (repo, sha)).fetchone()
            self.db.execute(
                "INSERT INTO commits (repo,sha,authored,subject,body) VALUES (?,?,?,?,?) "
                "ON CONFLICT(repo,sha) DO UPDATE SET subject=excluded.subject, body=excluded.body",
                (repo, sha, authored, subject, body))
            if known is None or (known["subject"], known["body"]) != (subject, body):
                self._index(repo, sha, "commit", sha, subject, body)

    def put_discussion(self, repo, sha, source, ref, author, body):
        with self.lock:
            self.db.execute(
                "INSERT INTO discussions (repo,sha,source,ref,author,body) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(repo,sha,source,ref) DO UPDATE SET body=excluded.body",
                (repo, sha, source, ref, author, body))
            self._index(repo, sha, source, ref, "", body)

    def put_pr_check(self, repo, sha, pull):
        with self.lock:
            self.db.execute(
                "INSERT INTO pr_checks (repo,sha,pull) VALUES (?,?,?) "
                "ON CONFLICT(repo,sha) DO UPDATE SET pull=excluded.pull", (repo, sha, pull))

    def commit_writes(self):
        with self.lock:
            self.db.commit()

    # -- reads: `allowed` is required, never defaulted ------------------------

    def _check(self, repo, allowed):
        if repo not in allowed:
            raise PermissionError(f"workspace is not entitled to {repo}")

    def commit(self, repo, sha, allowed):
        """One commit, or None if it was never ingested."""
        self._check(repo, allowed)
        row = self.db.execute(
            "SELECT * FROM commits WHERE repo=? AND sha=?", (repo, sha)).fetchone()
        return dict(row) if row else None

    def pr_check(self, repo, sha, allowed):
        """Whether GitHub was asked about this commit: None if never checked,
        otherwise {"pull": number or None}."""
        self._check(repo, allowed)
        row = self.db.execute("SELECT pull FROM pr_checks WHERE repo=? AND sha=?",
                              (repo, sha)).fetchone()
        return {"pull": row["pull"]} if row else None

    def discussions(self, repo, sha, allowed):
        """Pull-request body and review comments attached to one commit."""
        self._check(repo, allowed)
        rows = self.db.execute(
            "SELECT * FROM discussions WHERE repo=? AND sha=? ORDER BY source, ref",
            (repo, sha)).fetchall()
        return [dict(r) for r in rows]

    def search(self, terms, allowed, limit, include_issues=False):
        """Search all entitled evidence, ranked by term coverage.

        Candidates come from the full-text index (prefix match per term), so a
        search reads a few hundred rows, not the whole store. They are then
        ranked by how many terms each covers, with developer-written text first
        when coverage is equal. Repos outside `allowed` are excluded in SQL, so
        unentitled rows are never loaded into the process at all.
        """
        if not allowed or not terms:
            return []
        marks = ",".join("?" * len(allowed))
        # Linked issues are v4 evidence; a v3 run must see exactly what it saw before.
        skip = "" if include_issues else " AND source != 'issue'"
        if self.fts:
            query = " OR ".join('"' + t.replace('"', "") + '"*' for t in terms if t.strip('"'))
            if not query:
                return []
            rows = self.db.execute(
                f"SELECT repo, sha, source, ref, subject, body FROM evidence_fts "
                f"WHERE evidence_fts MATCH ? AND repo IN ({marks})"
                f"{skip} ORDER BY rank LIMIT 400",
                (query, *sorted(allowed))).fetchall()
        else:
            rows = self.db.execute(
                f"SELECT repo, sha, 'commit' AS source, sha AS ref, subject, body FROM commits "
                f"WHERE repo IN ({marks}) "
                f"UNION ALL "
                f"SELECT repo, sha, source, ref, '' AS subject, body FROM discussions "
                f"WHERE repo IN ({marks})"
                f"{skip}",
                (*sorted(allowed), *sorted(allowed))).fetchall()
        scored = []
        for r in rows:
            text = f"{r['subject']} {r['body']}".lower()
            hits = sum(1 for t in terms if t in text)
            if hits:
                scored.append((hits, dict(r)))
        # Equal coverage: developer-written text ranks ahead of reviewer comments.
        scored.sort(key=lambda p: (-p[0], p[1]["source"] not in PRIMARY_SOURCES))
        return [item for _, item in scored[:limit]]

    # -- long-term memory ------------------------------------------------------

    def remember(self, repo, path, start, end, owners, model, result):
        with self.lock:
            self.db.execute(
                "INSERT INTO answers (repo,path,start,end,owners,model,result,created) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET result=excluded.result",
                (repo, path, start, end, owners, model, json.dumps(result), _now()))
            self.db.commit()

    def recall(self, repo, path, start, end, owners, model, allowed):
        """A remembered result for exactly this code and these owning commits."""
        self._check(repo, allowed)
        row = self.db.execute(
            "SELECT result FROM answers WHERE repo=? AND path=? AND start=? AND end=? "
            "AND owners=? AND model=?", (repo, path, start, end, owners, model)).fetchone()
        if not row:
            return None
        with self.lock:
            self.db.execute("UPDATE answers SET hits=hits+1 WHERE repo=? AND path=? AND start=? "
                            "AND end=? AND owners=? AND model=?",
                            (repo, path, start, end, owners, model))
            self.db.commit()
        return json.loads(row["result"])

    # -- jobs and feedback -------------------------------------------------------

    def put_job(self, job_id, request_id, client, workspace, request):
        with self.lock:
            self.db.execute(
                "INSERT INTO jobs (id,request_id,client,workspace,status,request,created) "
                "VALUES (?,?,?,?,'queued',?,?)",
                (job_id, request_id, client, workspace, json.dumps(request), _now()))
            self.db.commit()

    def update_job(self, job_id, **fields):
        if "result" in fields and fields["result"] is not None:
            fields["result"] = json.dumps(fields["result"])
        if fields.get("status") == "running":
            fields["started"] = _now()
        if fields.get("status") in ("done", "failed"):
            fields["finished"] = _now()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            self.db.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), job_id))
            self.db.commit()

    def job(self, job_id, client):
        """One job, visible only to the client that created it."""
        row = self.db.execute("SELECT * FROM jobs WHERE id=? AND client=?",
                              (job_id, client)).fetchone()
        if not row:
            return None
        job = dict(row)
        job["request"] = json.loads(job["request"])
        job["result"] = json.loads(job["result"]) if job["result"] else None
        return job

    def put_feedback(self, job_id, client, rating, comment):
        with self.lock:
            self.db.execute(
                "INSERT INTO feedback (job_id,client,rating,comment,created) VALUES (?,?,?,?,?) "
                "ON CONFLICT(job_id,client) DO UPDATE SET rating=excluded.rating, "
                "comment=excluded.comment", (job_id, client, rating, comment, _now()))
            self.db.commit()

    def job_stats(self):
        """Counts for the metrics endpoint."""
        status = dict(self.db.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
        fb = self.db.execute("SELECT SUM(rating>0), SUM(rating<0) FROM feedback").fetchone()
        mem = self.db.execute("SELECT COUNT(*), COALESCE(SUM(hits),0) FROM answers").fetchone()
        return {"jobs": status, "feedback_up": fb[0] or 0, "feedback_down": fb[1] or 0,
                "memory_entries": mem[0], "memory_hits": mem[1]}

    def counts(self):
        """Row counts per table, for ingest reporting and tests."""
        return {t: self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("commits", "discussions")}
