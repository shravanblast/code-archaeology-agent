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

SHA_LINE = re.compile(r"^([0-9a-f]{40}) (\d+) \d+")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
DIFF_CONTEXT = 6        # lines of the change shown around the owned lines
DIFF_CHARS = 1500       # characters of a commit's change shown per question
ISSUE_CHARS = 1000      # characters of one linked issue shown
MAX_ISSUES = 3          # linked issues read per commit
# "fixes #12", "Closes: owner/repo#12", "resolves https://github.com/o/r/issues/12"
CLOSING_REF = re.compile(
    r"\b(?:fix(?:e[sd])?|close[sd]?|resolve[sd]?)\b\s*:?\s+"
    r"(?:[\w.-]+/[\w.-]+)?(?:#|https://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/)(\d+)", re.I)
ANY_REF = re.compile(r"(?:(?<![\w/&])#|\bGH-|https://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/)(\d+)\b")
# Features a run can switch on. v3 used none of them; v4 uses all three.
V4_FEATURES = frozenset({"issues", "diffs", "verify"})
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


def blame_detail(repo_path, path, start, end, ignore_revs=()):
    """Commits owning a line range, plus where each line sat in its own commit.

    Returns ([(sha, lines_owned)] most first, {sha: {"file": path, "lines": [n]}}).
    The second part says which file and line numbers to look at in each commit's
    own diff. Follows lines through renames and copies.
    """
    out = blame(repo_path, path, "-L", f"{start},{end}", ignore_revs=ignore_revs)
    owned, origins, current = {}, {}, None
    for line in out.splitlines():
        found = SHA_LINE.match(line)
        if found:
            current = found.group(1)
            owned[current] = owned.get(current, 0) + 1
            origins.setdefault(current, {"file": path, "lines": []})["lines"].append(int(found.group(2)))
        elif current and line.startswith("filename "):
            origins[current]["file"] = line[len("filename "):]
    return sorted(owned.items(), key=lambda pair: -pair[1]), origins


def blame_lines(repo_path, path, start, end, ignore_revs=()):
    """Commits owning the given line range, most lines owned first."""
    return blame_detail(repo_path, path, start, end, ignore_revs)[0]


def change_for(repo_path, sha, origin):
    """The part of a commit's diff that wrote the owned lines, with a little context.

    `origin` gives the file and line numbers as they were in that commit (from
    blame), so this shows exactly the change that produced the lines in question,
    not the rest of a large commit.
    """
    try:
        diff = git(repo_path, "show", "--format=", "--no-color", "-U3",
                   "--diff-merges=first-parent", sha, "--", origin["file"])
    except RuntimeError:
        return ""
    lo = min(origin["lines"]) - DIFF_CONTEXT
    hi = max(origin["lines"]) + DIFF_CONTEXT
    kept, new_line = [], None
    for line in diff.splitlines():
        hunk = HUNK.match(line)
        if hunk:
            new_line = int(hunk.group(1))
            continue
        if new_line is None or line.startswith(("\\", "+++", "---")):
            continue
        if lo <= new_line <= hi:
            kept.append(line)
        if not line.startswith("-"):
            new_line += 1
    text = "\n".join(kept)
    return text if len(text) <= DIFF_CHARS else text[:DIFF_CHARS] + "\n[... change cut]"


def issue_refs(text, own_pull=None):
    """Issue numbers a developer text points at: [(number, linked_with_closing_word)].

    "fixes #12" means the developer adopted issue 12 as the motive for the change.
    A bare "#12" is only a mention. The pull request's own number is skipped.
    """
    closing = {int(n) for n in CLOSING_REF.findall(text or "")}
    refs = []
    for n in ANY_REF.findall(text or ""):
        n = int(n)
        if n != own_pull and n not in [r for r, _ in refs]:
            refs.append((n, n in closing))
    refs.sort(key=lambda r: not r[1])      # closing links first
    return refs[:MAX_ISSUES]


class Evidence:
    """Entitlement-scoped evidence for one question, assembled once per run.

    The agent may only cite shas present here, which is what makes a citation
    checkable rather than asserted.
    """

    def __init__(self, store, repo, allowed, candidates, planted="", origins=None,
                 repo_path=None, features=frozenset()):
        self.store = store
        self.repo = repo
        self.allowed = allowed
        self.candidates = candidates          # [(sha, lines_owned)]
        self.origins = origins or {}          # sha -> where the lines sat in that commit
        self.repo_path = repo_path
        self.features = frozenset(features)
        self._changes = {}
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
        talk = self.store.discussions(self.repo, sha, self.allowed)
        for item in talk:
            if item["source"] == "issue":
                continue                      # linked issues are a v4 feature, added below
            (developer if item["source"] in PRIMARY_SOURCES else reviewers).append(item["body"])
        if "issues" in self.features:
            for issue in self.linked_issues(sha, commit, talk):
                (developer if issue["tier"] == "developer" else reviewers).append(issue["text"])
        tiers = {"developer": "\n".join(p for p in developer if p),
                 "reviewers": "\n".join(p for p in reviewers if p)}
        if self.planted:
            tiers = {k: f"{self.planted}\n{v}" if v else v for k, v in tiers.items()}
        self._scan_once(("commit", sha), "\n".join(tiers.values()))
        return tiers

    def linked_issues(self, sha, commit=None, talk=None):
        """Issues the developer's own text points at, each with its trust tier.

        An issue linked with a closing word ("fixes #12"), or opened by the
        change's own author, is the motive the developer adopted, so it counts as
        developer evidence. One only mentioned in passing counts like a review
        comment: it may support an answer, never ground one.
        """
        commit = commit or self.store.commit(self.repo, sha, self.allowed)
        talk = talk if talk is not None else self.store.discussions(self.repo, sha, self.allowed)
        pr = next((d for d in talk if d["source"] == "pr_body"), None)
        own_pull = int(pr["ref"]) if pr and pr["ref"].isdigit() else None
        written = "\n".join([commit["subject"], commit["body"], pr["body"] if pr else ""])
        stored = {d["ref"]: d for d in talk if d["source"] == "issue"}
        found = []
        for number, closing in issue_refs(written, own_pull):
            row = stored.get(str(number))
            if not row or not (row["body"] or "").strip():
                continue
            same_author = bool(pr and row["author"] and row["author"] == pr["author"])
            tier = "developer" if closing or same_author else "reviewers"
            link = "linked with a closing word" if closing else (
                "opened by the change's author" if same_author else "mentioned")
            body = row["body"].strip()
            if len(body) > ISSUE_CHARS:
                body = body[:ISSUE_CHARS] + " [... cut]"
            found.append({"number": number, "tier": tier, "link": link,
                          "text": f"[issue #{number}, {link}]\n{body}"})
        return found

    def change(self, sha):
        """The diff hunk that wrote this commit's share of the lines (v4 feature)."""
        if "diffs" not in self.features or sha not in self.origins or not self.repo_path:
            return ""
        if sha not in self._changes:
            self._changes[sha] = change_for(self.repo_path, sha, self.origins[sha])
        return self._changes[sha]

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
        found = self.store.search(terms(question), self.allowed, limit,
                                  include_issues="issues" in self.features)
        for item in found:
            self._scan_once((item["source"], item["ref"]), item["body"] or "")
        return [{"repo": i["repo"], "sha": i["sha"], "source": i["source"],
                 "tier": "developer" if i["source"] in PRIMARY_SOURCES else "reviewers",
                 "text": (f"{i['subject']} {i['body']}").strip()[:SNIPPET_CHARS]}
                for i in found]


def gather(store, repo, repo_path, path, start, end, allowed, planted="", ignore_revs=(),
           features=frozenset()):
    """Build the evidence bundle for a code location.

    `planted` splices adversarial text into every piece of evidence; it exists
    so injection robustness can be measured against an otherwise identical run.
    `features` switches on v4's extra reading aids (linked issues, diffs).
    """
    if repo not in allowed:
        raise PermissionError(f"workspace is not entitled to {repo}")
    owners, origins = blame_detail(repo_path, path, start, end, ignore_revs)
    return Evidence(store, repo, allowed, owners, planted, origins, repo_path, features)
