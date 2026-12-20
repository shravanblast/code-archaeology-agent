"""Is a public GitHub repository worth asking about? Checked before anything is cloned.

The tool can only answer from reasons developers wrote down. In the projects it
was measured on, commit messages almost never state one (2-4% of commits); the
reasons live in pull-request descriptions and the issues they link. So the check
asks GitHub a few cheap questions about the project's pull requests, and refuses
a project whose history would only ever produce "no recorded reason".

Thresholds are calibrated on the three evaluated projects, where 88-95% of
recent merged pull requests have a real description. They are judgment calls,
not measured cut-offs.
"""
import re

from .config import REASON_MARKERS
from .evaluate import line_runs
from .ingest import git

MIN_MERGED_PRS = 20          # of the most recent closed pull requests looked at
PRS_SAMPLED = 50
MIN_DESCRIBED_SHARE = 0.5    # share of merged PRs with a real description
MIN_DESCRIPTION_CHARS = 100
MAX_SIZE_MB = 250
NAME = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
REPO = r"[A-Za-z0-9._-]{1,100}"
URL = re.compile(rf"^(?:https?://)?(?:www\.)?github\.com/({NAME})/({REPO}?)(?:\.git)?/?$")
SHORT = re.compile(rf"^({NAME})/({REPO})$")
ISSUE_LINK = re.compile(r"(?:#\d+|/issues/\d+)")


def parse_repo(text):
    """'owner/name' from a GitHub link or 'owner/name'; ValueError says what is wrong."""
    text = (text or "").strip()
    found = URL.match(text) or SHORT.match(text)
    if not found or found.group(2) in (".", ".."):
        raise ValueError("Paste a GitHub repository link, like https://github.com/owner/project")
    return f"{found.group(1)}/{found.group(2)}"


def _check(label, ok, detail):
    return {"label": label, "ok": bool(ok), "detail": detail}


# GitHub's names for the languages the site can list files in (service.SOURCE_EXTENSIONS).
READABLE_LANGUAGES = {
    "Python", "JavaScript", "TypeScript", "Vue", "Svelte", "C", "C++", "Objective-C", "Objective-C++",
    "Java", "Kotlin", "Scala", "Groovy", "Go", "Rust", "Swift", "C#", "F#", "Visual Basic .NET",
    "Ruby", "PHP", "Perl", "Lua", "R", "Julia", "Dart", "Elixir", "Erlang", "Clojure", "Haskell",
    "OCaml", "Elm", "PureScript", "Zig", "Nim", "Shell", "PowerShell", "SQL", "PLpgSQL", "TSQL",
    "CodeQL", "Protocol Buffer", "HCL",
}
MIN_READABLE_SHARE = 0.5


def assess(github, repo, known=()):
    """Run the checks in order and stop at the first failure.

    Returns {"repo", "ok", "checks": [...], "reason", "stats"}. `github.get`
    returns parsed JSON, or None for 404.
    """
    checks, stats = [], {}

    def result(reason=None):
        return {"repo": repo, "ok": reason is None, "checks": checks, "reason": reason, "stats": stats}

    if repo.lower() in {k.lower() for k in known}:
        checks.append(_check("A new project", False, "already one of the projects on this site"))
        return result(f"{repo} is already available in the Repository list.")

    meta = github.get(f"/repos/{repo}")
    if not meta:
        checks.append(_check("Public repository", False, "not found on GitHub"))
        return result("GitHub has no public repository at that address.")
    if meta.get("private"):
        checks.append(_check("Public repository", False, "this repository is private"))
        return result("Only public repositories can be added.")
    checks.append(_check("Public repository", True, meta.get("full_name", repo)))
    repo = meta.get("full_name", repo)

    if meta.get("fork"):
        parent = (meta.get("parent") or {}).get("full_name", "the original project")
        checks.append(_check("Not a fork", False, f"a fork of {parent}"))
        return result(f"This is a fork; its pull requests live in {parent}. Add that project instead.")
    size_mb = round((meta.get("size") or 0) / 1024, 1)
    stats["size_mb"] = size_mb
    if size_mb > MAX_SIZE_MB:
        checks.append(_check("Small enough to index", False, f"{size_mb} MB (limit {MAX_SIZE_MB} MB)"))
        return result(f"The repository is {size_mb} MB; the limit is {MAX_SIZE_MB} MB.")
    checks.append(_check("Small enough to index", True, f"{size_mb} MB"))

    languages = github.get(f"/repos/{repo}/languages") or {}
    total = sum(languages.values())
    readable = sum(n for lang, n in languages.items() if lang in READABLE_LANGUAGES)
    main = max(languages, key=languages.get) if languages else None
    stats["main_language"] = main
    if not total:
        checks.append(_check("Written in a language we can read", False, "GitHub finds no code here"))
        return result("GitHub finds no source code in this repository.")
    if readable / total < MIN_READABLE_SHARE:
        unread = [lang for lang in sorted(languages, key=languages.get, reverse=True)
                  if lang not in READABLE_LANGUAGES][:2]
        checks.append(_check("Written in a language we can read", False,
                             f"mostly {' and '.join(unread)} ({1 - readable / total:.0%} of the code)"))
        return result(f"Most of the code is in {' and '.join(unread)}, which this site cannot read yet.")
    checks.append(_check("Written in a language we can read", True,
                         f"mostly {main}" + (f"; {readable / total:.0%} readable" if readable / total < 0.995 else "")))

    closed = github.get(f"/repos/{repo}/pulls?state=closed&per_page={PRS_SAMPLED}") or []
    merged = [p for p in closed if p.get("merged_at")]
    stats["merged_prs_sampled"] = len(merged)
    if len(merged) < MIN_MERGED_PRS:
        checks.append(_check("Uses pull requests", False,
                             f"{len(merged)} merged in the last {PRS_SAMPLED} closed (need {MIN_MERGED_PRS})"))
        return result("Changes here mostly go straight into the main branch, so there are no "
                      "pull-request descriptions where developers explain why.")
    checks.append(_check("Uses pull requests", True, f"{len(merged)} recent merged pull requests"))

    described = [p for p in merged if len((p.get("body") or "").strip()) >= MIN_DESCRIPTION_CHARS]
    linking = [p for p in merged if ISSUE_LINK.search(p.get("body") or "")]
    share = len(described) / len(merged)
    stats.update(described_share=round(share, 2), issue_link_share=round(len(linking) / len(merged), 2))
    if share < MIN_DESCRIBED_SHARE:
        checks.append(_check("Pull requests explain themselves", False,
                             f"{share:.0%} have a real description (need {MIN_DESCRIBED_SHARE:.0%})"))
        return result("Most pull requests have little or no description, so the tool would answer "
                      "\"no recorded reason\" to almost every question.")
    checks.append(_check("Pull requests explain themselves", True,
                         f"{share:.0%} have a real description; {len(linking) / len(merged):.0%} link an issue"))
    out = result()
    # Kept server-side to pick example lines after indexing; never sent to the page.
    out["_prs"] = [{"number": p.get("number"), "title": p.get("title") or "",
                    "body": p.get("body") or "", "merge_sha": p.get("merge_commit_sha")}
                   for p in described]
    return out


MAX_EXAMPLES = 3
MAX_EXAMPLE_LINES = 12
PRS_TRIED = 12


def suggest_examples(github, repo, repo_path, prs, files, limit=MAX_EXAMPLES):
    """Line ranges written by well-described pull requests that still survive today.

    For the three evaluated projects the examples were picked by hand; for a
    project a user adds, they are picked like this, at no model cost:
    take the merged pull requests whose description is real (those stating a
    reason first), find the commits they landed, and keep a run of lines one of
    those commits still owns according to blame. One example per pull request,
    each in a different file where possible.
    """
    allowed = set(files)
    ranked = sorted(prs, key=lambda p: not any(m in p["body"].lower() for m in REASON_MARKERS))
    runs_cache, examples, used_files = {}, [], set()

    def runs(path):
        if path not in runs_cache:
            runs_cache[path] = line_runs(repo_path, path)
        return runs_cache[path]

    for pr in ranked[:PRS_TRIED]:
        shas = [pr["merge_sha"]] if pr.get("merge_sha") else []
        shas += [c.get("sha") for c in (github.get(f"/repos/{repo}/pulls/{pr['number']}/commits") or [])[:20]]
        found = None
        for sha in [s for s in shas if s]:
            try:
                changed = git(repo_path, "show", "--format=", "--name-only", sha).splitlines()
            except Exception:                        # a commit not on the default branch
                continue
            for path in sorted((f for f in changed if f in allowed), key=lambda f: f in used_files)[:4]:
                if sha not in runs(path):
                    continue
                start, end, _ = runs(path)[sha]
                end = min(end, start + MAX_EXAMPLE_LINES - 1)
                text = git(repo_path, "show", f"HEAD:{path}").splitlines()[start - 1:end]
                if sum(1 for line in text if line.strip()) >= 3:
                    found = {"label": f"#{pr['number']} {pr['title']}".strip(), "path": path,
                             "start": start, "end": end}
                    break
            if found:
                break
        if found:
            examples.append(found)
            used_files.add(found["path"])
            if len(examples) == limit:
                break
    return examples
