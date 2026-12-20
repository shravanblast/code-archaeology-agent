"""Build the evidence store from a cloned repository.

Git history is local and unmetered, so it is the primary source. Pull-request
discussion is enrichment: it costs API quota, so it is fetched only for the
commits a question can actually reach, and only when a token is configured.
"""
import subprocess
from pathlib import Path

RECORD_SEP = "\x1e"
FIELD_SEP = "\x1f"


def git(repo_path, *args):
    """Run git in a repository and return stdout, raising on failure."""
    done = subprocess.run(["git", "-C", str(repo_path), *args],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout


def blame(repo_path, path, *extra, ignore_revs=()):
    """`git blame --line-porcelain` that looks past mechanical formatting commits.

    A repo-wide formatter run owns most surviving lines, so without this, blame
    names "apply black" instead of the commit that wrote the logic. The repo's own
    .git-blame-ignore-revs is honoured when present, plus any revs from config.
    """
    skip = []
    if (Path(repo_path) / ".git-blame-ignore-revs").exists():
        skip += ["--ignore-revs-file", ".git-blame-ignore-revs"]
    for rev in ignore_revs:
        skip += ["--ignore-rev", rev]
    return git(repo_path, "blame", "--line-porcelain", "-M", "-C", *skip, *extra,
               "HEAD", "--", path)


def commits_touching(repo_path, paths):
    """Every commit that touched `paths`, newest first, as dicts."""
    out = git(repo_path, "log", f"--format={RECORD_SEP}%H{FIELD_SEP}%aI{FIELD_SEP}%s{FIELD_SEP}%b",
              "--", *paths)
    records = []
    for chunk in out.split(RECORD_SEP):
        if not chunk.strip():
            continue
        sha, authored, subject, body = (chunk.split(FIELD_SEP) + ["", "", ""])[:4]
        records.append({"sha": sha.strip(), "authored": authored.strip(),
                        "subject": subject.strip(), "body": body.strip()})
    return records


def ingest_repo(store, repo, repo_path, paths):
    """Load commit history into the store.

    Safe to re-run: rows are keyed by (repo, sha) and upserted.
    """
    records = commits_touching(repo_path, paths)
    for rec in records:
        store.put_commit(repo, rec["sha"], rec["authored"], rec["subject"], rec["body"])
    store.commit_writes()
    return {"repo": repo, "commits": len(records)}


def enrich_commits(store, repo, github, shas, comments=True):
    """Attach pull-request body and review comments to the named commits.

    Separate from ingest because it is metered and because the commits worth
    enriching can only be chosen once their history is in the store.
    """
    enriched, without_pull = 0, 0
    for sha in shas:
        pull = github.pull_for_commit(repo, sha)
        store.put_pr_check(repo, sha, str(pull["number"]) if pull else None)
        if not pull:
            without_pull += 1
            continue
        store.put_discussion(repo, sha, "pr_body", str(pull["number"]),
                             (pull.get("user") or {}).get("login", ""), pull.get("body") or "")
        if not comments:
            enriched += 1
            continue
        for comment in github.pull_comments(repo, pull["number"]):
            store.put_discussion(repo, sha, "pr_comment", str(comment["id"]),
                                 (comment.get("user") or {}).get("login", ""),
                                 comment.get("body") or "")
        enriched += 1
    store.commit_writes()
    return {"repo": repo, "enriched": enriched, "no_pull_request": without_pull}


def enrich_issues(store, repo, github, shas, allowed):
    """Fetch the issues each commit's developer text points at ("fixes #12").

    Stored as discussions with source "issue", keyed to the commit that names
    them, so retrieval can decide each issue's trust tier from how it was linked.
    A referenced pull request is stored the same way: its description is text
    the project's developers wrote about the problem.
    """
    from .retrieve import issue_refs
    fetched = missing = 0
    for sha in shas:
        commit = store.commit(repo, sha, allowed)
        if not commit:
            continue
        talk = store.discussions(repo, sha, allowed)
        pr = next((d for d in talk if d["source"] == "pr_body"), None)
        own_pull = int(pr["ref"]) if pr and pr["ref"].isdigit() else None
        have = {d["ref"] for d in talk if d["source"] == "issue"}
        written = "\n".join([commit["subject"], commit["body"], pr["body"] if pr else ""])
        for number, _ in issue_refs(written, own_pull):
            if str(number) in have:
                continue
            issue = github.get(f"/repos/{repo}/issues/{number}")
            if not issue:
                missing += 1
                continue
            text = f"{issue.get('title') or ''}\n\n{issue.get('body') or ''}".strip()
            store.put_discussion(repo, sha, "issue", str(number),
                                 (issue.get("user") or {}).get("login", ""), text)
            fetched += 1
    store.commit_writes()
    return {"repo": repo, "issues_fetched": fetched, "issues_missing": missing}
