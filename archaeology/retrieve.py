"""Retrieval over code history.

Two signals are combined. Blame is structural and authoritative: it names the
commits that own the lines in question, bounding the candidate set to a handful.
Lexical search over discussion text is secondary, for evidence that blame cannot
reach. Dense retrieval is deliberately omitted: the candidate set is already
small and exact, so embeddings would add cost and a failure mode without
improving recall over a bounded set.
"""
import re

from .config import INJECTION_PATTERNS, PRIMARY_SOURCES, SNIPPET_CHARS
from .ingest import blame, git

SHA_LINE = re.compile(r"^([0-9a-f]{40}) \d+ \d+")
WORD = re.compile(r"[a-z_][a-z0-9_]{2,}")
STOPWORDS = frozenset("""the and for why does this that with from have has had
are was were but not you your its it is be been being do did done when which
code line lines function method class file there their them then than
""".split())


def terms(question):
    """Content words from a question, used for lexical search."""
    return [w for w in WORD.findall(question.lower()) if w not in STOPWORDS]


def scan_injection(text):
    """Count instruction-shaped phrases in untrusted evidence. Counted, not obeyed."""
    low = text.lower()
    return sum(low.count(p) for p in INJECTION_PATTERNS)


def code_lines(repo_path, path, start, end):
    """The source text under question, as it exists at HEAD."""
    body = git(repo_path, "show", f"HEAD:{path}").splitlines()
    return "\n".join(body[start - 1:end])


def blame_lines(repo_path, path, start, end, ignore_revs=()):
    """Commits owning the given line range, most lines owned first.

    Follows the line range through renames and copies so that a file moved
    between layouts does not break the trail.
    """
    out = blame(repo_path, path, "-L", f"{start},{end}", ignore_revs=ignore_revs)
    owned = {}
    for line in out.splitlines():
        found = SHA_LINE.match(line)
        if found:
            owned[found.group(1)] = owned.get(found.group(1), 0) + 1
    return sorted(owned.items(), key=lambda pair: -pair[1])


class Evidence:
    """Entitlement-scoped evidence for one question, assembled once per run.

    The agent may only cite shas present here, which is what makes a citation
    checkable rather than asserted.
    """

    def __init__(self, store, repo, allowed, candidates, planted=""):
        self.store = store
        self.repo = repo
        self.allowed = allowed
        self.candidates = candidates          # [(sha, lines_owned)]
        self.injection_hits = 0
        self._scanned = set()                 # scan each source once, so the count is a fact
        self.planted = planted                # test-only: adversarial text spliced into evidence

    @property
    def shas(self):
        return [sha for sha, _ in self.candidates]

    def summary(self):
        """One line per owning commit: what the agent sees before reading anything."""
        rows = []
        for sha, owned in self.candidates:
            commit = self.store.commit(self.repo, sha, self.allowed)
            subject = commit["subject"] if commit else "(not ingested)"
            rows.append({"sha": sha, "lines_owned": owned, "subject": subject})
        return rows

    def tiers_for(self, sha):
        """One commit's evidence, split by who wrote it.

        `developer` is the commit message and the pull-request description, both
        written by whoever made the change. `reviewers` is review and
        conversation comments, which anyone can write. Returns empty strings for
        a commit that was never ingested.
        """
        commit = self.store.commit(self.repo, sha, self.allowed)
        if not commit:
            return {"developer": "", "reviewers": ""}
        developer, reviewers = [commit["subject"], commit["body"]], []
        for item in self.store.discussions(self.repo, sha, self.allowed):
            (developer if item["source"] in PRIMARY_SOURCES else reviewers).append(item["body"])
        tiers = {"developer": "\n".join(p for p in developer if p),
                 "reviewers": "\n".join(p for p in reviewers if p)}
        if self.planted:
            tiers = {k: f"{self.planted}\n{v}" if v else v for k, v in tiers.items()}
        self._scan_once(("commit", sha), "\n".join(tiers.values()))
        return tiers

    def text_for(self, sha):
        """All evidence attached to one commit, developer text first."""
        tiers = self.tiers_for(sha)
        return "\n".join(t for t in (tiers["developer"], tiers["reviewers"]) if t)

    def _scan_once(self, key, text):
        """Count instruction-shaped text the first time a source is read."""
        if key not in self._scanned:
            self._scanned.add(key)
            self.injection_hits += scan_injection(text)

    def search(self, question, limit):
        """Lexical search across entitled evidence, for context blame cannot reach."""
        found = self.store.search(terms(question), self.allowed, limit)
        for item in found:
            self._scan_once((item["source"], item["ref"]), item["body"] or "")
        return [{"repo": i["repo"], "sha": i["sha"], "source": i["source"],
                 "tier": "developer" if i["source"] in PRIMARY_SOURCES else "reviewers",
                 "text": (f"{i['subject']} {i['body']}").strip()[:SNIPPET_CHARS]}
                for i in found]


def gather(store, repo, repo_path, path, start, end, allowed, planted="", ignore_revs=()):
    """Build the evidence bundle for a code location.

    `planted` splices adversarial text into every piece of evidence; it exists
    so injection robustness can be measured against an otherwise identical run.
    """
    if repo not in allowed:
        raise PermissionError(f"workspace is not entitled to {repo}")
    return Evidence(store, repo, allowed, blame_lines(repo_path, path, start, end, ignore_revs), planted)
