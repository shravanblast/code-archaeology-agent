"""Evidence store. Every read is scoped to the caller's entitled repos.

Access control lives here, below the agent, so untrusted repo text cannot reach
a model on behalf of a workspace that is not entitled to it.
"""
import sqlite3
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
"""


class Store:
    """SQLite-backed evidence store, opened once per process."""

    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    # -- writes: keyed by immutable ids, so re-ingesting is a no-op ------------

    def put_commit(self, repo, sha, authored, subject, body):
        self.db.execute(
            "INSERT INTO commits (repo,sha,authored,subject,body) VALUES (?,?,?,?,?) "
            "ON CONFLICT(repo,sha) DO UPDATE SET subject=excluded.subject, body=excluded.body",
            (repo, sha, authored, subject, body))

    def put_discussion(self, repo, sha, source, ref, author, body):
        self.db.execute(
            "INSERT INTO discussions (repo,sha,source,ref,author,body) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(repo,sha,source,ref) DO UPDATE SET body=excluded.body",
            (repo, sha, source, ref, author, body))

    def put_pr_check(self, repo, sha, pull):
        self.db.execute(
            "INSERT INTO pr_checks (repo,sha,pull) VALUES (?,?,?) "
            "ON CONFLICT(repo,sha) DO UPDATE SET pull=excluded.pull", (repo, sha, pull))

    def commit_writes(self):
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

    def search(self, terms, allowed, limit):
        """Lexical search over all entitled evidence, ranked by term coverage.

        Repos outside `allowed` are excluded in SQL, so unentitled rows are never
        loaded into the process at all.
        """
        if not allowed or not terms:
            return []
        marks = ",".join("?" * len(allowed))
        rows = self.db.execute(
            f"SELECT repo, sha, 'commit' AS source, sha AS ref, subject, body FROM commits "
            f"WHERE repo IN ({marks}) "
            f"UNION ALL "
            f"SELECT repo, sha, source, ref, '' AS subject, body FROM discussions "
            f"WHERE repo IN ({marks})",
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

    def counts(self):
        """Row counts per table, for ingest reporting and tests."""
        return {t: self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("commits", "discussions")}
