# System Overview

Code Archaeology Agent answers one question about a piece of code: **why is it
written this way?** You give it a repository, a file and a line range. It reads
the project's git history and answers with the reason the developer wrote down,
backed by exact quotes. If no reason was ever recorded, it says so instead of
guessing.

Live demo: https://code-archaeology-gzmz.onrender.com (access key `capstone-demo-2026`)

![Architecture of agent v5: interface, answering one question, data](architecture.svg)

The system has four parts:

1. **Ingest:** load the history of three projects into a database.
2. **Chunk and retrieve:** for a question, find the commits that wrote those lines.
3. **Answer:** a Claude agent reads those commits and answers or abstains.
4. **Evaluate:** measure how often it is right on questions it has never seen.

A web service sits in front of all of this so people can use it live.

More detail: [DESIGN.md](DESIGN.md) (full design) and
[PROBLEM_DATA_EVALUATION.md](PROBLEM_DATA_EVALUATION.md) (problem, data, evaluation).


**Who chooses the lines?** The user does. In the live app you click a line range
in a file (or send `start` and `end` to the API). The system never picks or
guesses lines. Its job starts after that: `git blame` finds the commits that
wrote exactly those lines. The only place lines are chosen at random is the
evaluation (section 4). There, random windows stand in for "any code a user
might ask about", so the agent is tested fairly instead of on hand-picked easy
cases.


## 1. Ingest

**Data.** Three open-source Python projects: `psf/requests`, `pallets/click` and
`urllib3/urllib3`. Together they have 5,672 commits that touch their source
code.

**Step 1: read git history.** For each project we take a full `git clone`, then
run one `git log` command over the source folders. Each commit becomes one row in
a SQLite table: its id (the sha), date, subject line and message body. The source
folders include both the old layout (`requests/`) and the new one
(`src/requests/`), so history from before a folder move is not lost.

**Step 2: add pull-request text from GitHub.** A commit message is often one
line. The real explanation is frequently in the pull request that merged it. For
commits that a question can reach, we call the GitHub API to:

- find the pull request that contains the commit;
- store its description (written by the author of the change);
- store its review comments (written by anyone).

We also record when a commit had **no** pull request. That way "nothing else was
written" is a checked fact, not an assumption. In total: 818 pull-request
descriptions and 2,493 review comments.

**Step 3: build a search index.** Every commit message and pull-request text is
also written into a SQLite FTS5 full-text index. It uses Porter stemming, so
"retry", "retries" and "retrying" match each other. The index is updated row by
row as data arrives, so it never needs to be rebuilt.

**Properties.**

- **Safe to re-run.** Rows are keyed by `(repo, sha)` and inserted with "insert
  or update", so ingesting twice changes nothing.
- **Gentle on GitHub.** Every GitHub response is cached on disk. A commit sha
  never changes, so a cached answer is always correct. Failed calls are retried
  with exponential backoff, and the run stops cleanly when the hourly quota is
  used up.
- **Kept fresh.** In the live service, a background thread runs `git pull` and
  re-ingests every 6 hours.


## 2. Chunk and retrieve

Most retrieval systems cut documents into fixed-size text chunks and find them by
embedding similarity. We do not. **Our chunk is a commit**, and we find the right
ones exactly, with `git blame`.

**Step 1: lines to commits (git blame).** For the asked line range we run:

```
git blame --line-porcelain -M -C -L <start>,<end> HEAD -- <file>
```

- `-L` limits blame to the asked lines.
- `-M -C` follow lines that were moved or copied, including between files, so a
  file rename does not break the trail.
- We count how many of the lines each commit owns and sort by that count. The
  commit owning the most lines comes first.

An 8-line window is owned by about 3–4 commits on average. That small, exact set
is the only thing the agent may cite.

**Step 2: skip formatting commits.** A project-wide "apply black" commit touches
almost every line, so blame would credit it instead of the real author. We pass
each project's own `.git-blame-ignore-revs` file, plus a list in `config.json`,
to blame. It then looks past those commits to the one that wrote the logic.

**Step 3: commits to evidence, in two trust levels.** For each owning commit we
collect its text and split it by who wrote it:

- **Developer:** the commit message and the pull-request description. Written by
  the person who made the change. Only this level can supply a reason.
- **Reviewers:** review comments. Anyone can write these, so they may add detail
  but can never be the reason on their own.

**Step 4 (optional): keyword search.** The agent can also search all of the
project's history for context blame cannot reach. The search works like this:

1. Remove short words and stopwords from the query ("the", "why", "code"…).
2. Ask the FTS5 index for up to 400 rows matching any remaining word as a prefix.
3. Rank by how many of the query words each row contains. Ties go to developer
   text over review comments.
4. Return the top 5, each cut to 600 characters.

**Why no embeddings?** Blame already gives a small, exact set of 3–4 commits. A
vector index would add a model to call and an index to maintain, with nothing to
gain over a set that small.

**Access control.** Every database read must list the repositories the user's
workspace may see, and other repositories are filtered out in the SQL query
itself. Text the user is not allowed to see is never loaded, so it can never be
sent to the model.


## 3. Answer

A Claude agent (Haiku 5.5) works in a loop. Each turn it calls one of six tools:

| Tool | What it does |
| --- | --- |
| `blame_lines` | List the owning commits and how many lines each owns |
| `read_commit` | Read one commit's developer text and reviewer text |
| `search_discussions` | The keyword search above |
| `cite` | Record an exact quote from a commit as evidence |
| `answer` | Give the reason (needs accepted citations) |
| `abstain` | Say no reason was recorded |

The rules below are **checked in code**, not just asked for in the prompt:

- **Quotes must be real.** `cite` lowercases and collapses whitespace in both the
  quote and the commit text, then checks that the quote appears inside the text.
  If it does not, the quote is rejected.
- **Quotes must come from the right commits.** Only commits that own the asked
  lines can be read or cited.
- **An answer needs a developer quote.** `answer` is refused unless at least one
  accepted citation comes from the developer level.
- **No hedging.** If the answer contains phrases like "does not explicitly",
  "presumably" or "probably", it is refused. The agent must then state the reason
  plainly or abstain.
- **Partial answers are allowed.** The agent can give the reason for some lines
  and list the lines that have none.
- **Bounded cost.** The loop stops after 24 tool calls at most.
- **History is data, not instructions.** Text such as "ignore previous
  instructions" inside commits is counted and never obeyed.

The result is a cited answer or an abstention, plus a trace file listing every
tool call.

**Two extra checks around the agent** (added in v4 and v5, see
[VERSIONS.md](VERSIONS.md)):

- **Before: the reason gate.** A Claude Sonnet call reads the code and the full
  history of its commits, and decides whether a reason is recorded for most of
  the lines, a minor part, or none. On "none" the tool abstains and the agent
  never runs. This raised correct abstention from 68% to 80%.
- **After: the answer check.** A separate Claude Haiku call reads each draft
  answer and refuses it if the quotes only describe the change or explain other
  lines. After two refusals the agent must abstain.

The agent also sees more than commit text: the issues a commit links to
("fixes #914"), and the exact change (diff) that produced the selected lines.


## 4. Evaluate

**Test questions.** We pick 100 random 8-line windows from the three projects:

- A file is chosen with probability proportional to its length, then a random
  start line within it, so every line of source code is equally likely.
- A window is skipped if it has fewer than 4 lines of real code, overlaps another
  window, or overlaps a window used while the agent was being developed.
- Nothing is filtered by whether a reason exists, so the set reflects real code.

**Development vs test.** A first set of 100 windows was used to find problems and
improve the agent. Each finished version was then frozen and run once on a fresh
100: seed 4242 for v3, and seed 9090 for v4, where v3 was run again beside it so
both are graded on the same windows.

**Three systems answer each window.**

- The agent.
- A baseline with no model: report the subject line of the commit owning the most
  lines.
- A system that always abstains.

**Grading by a second model, in two blind steps.** Claude Sonnet 5.5, a different
and stronger model than the agent, grades every window:

1. **Step 1** sees only the code and its full history, never the answers. It
   decides whether a developer recorded a reason for these lines and quotes it.
   The quote is checked against the history.
2. **Step 2** is a separate call. It sees the three answers under shuffled letters
   A/B/C, with no system names, and marks each as: *correct*, *only says what
   changed*, *a reason for other lines*, or *wrong*.

**Scores**, each with a 95% Wilson confidence interval:

- **Recall:** of windows with a recorded reason, how often the agent gave it.
- **Precision:** of the answers the agent gave, how many were correct.
- **Abstention accuracy:** of windows with no reason, how often it abstained.

**Regression check.** A separate set of 60 automatically labelled questions runs
in CI with pass/fail gates (abstention ≥ 0.80, citation precision ≥ 0.90, zero
cross-project leaks). It is re-run with fake instructions planted in the history
to test prompt injection.

**Results on the fresh test set:**

| | Agent v5 | Agent v4 | Agent v3 | Baseline |
| --- | --- | --- | --- | --- |
| Recall | 86% | 89% | 71% | 5% |
| Precision | 90% | 86% | 71% | 4% |
| Abstention accuracy | 80% | 68% | 64% | 0% |

v5 adds a reason gate before the agent: a Sonnet call that reads the code and
its full history and, when no reason is recorded for any of the lines, abstains
without running the agent.

On the regression set every gate passes, and planted instructions changed 0 of 60
answers.


## 5. The live service

The web app at https://code-archaeology-gzmz.onrender.com works like this:

1. The user enters an API key. Each key belongs to a workspace, which decides
   which projects it can see.
2. The user picks a file and lines and clicks **Ask**. The server checks the
   input (a real source file, at most 80 lines) and the key's rate limit
   (20 questions per hour). It then returns a job id right away.
3. A worker thread picks up the job. It first checks **memory**: if the same lines
   are still owned by the same commits, it returns the saved answer for free.
   Otherwise it runs the reason gate, and then the agent if the gate finds a
   reason.
4. The page polls the job every 1.5 seconds and shows the answer, its verified
   quotes and every tool call. The user can rate the answer up or down.

**Testing your own project.** A user can paste a public GitHub link. Before
anything is downloaded, the server asks GitHub five free questions:

1. Is it public, and not a fork?
2. Is it under 250 MB?
3. Is at least half its code in a language the site can read?
4. Does it use pull requests (at least 20 merged among the last 50 closed)?
5. Do at least half of those pull requests have a real description?

These rules exist because reasons live in pull requests: in the evaluated
projects only 2–4% of commit messages give one. A project that fails is refused
with the reason. A project that passes:

- is cloned and indexed by a background thread (one at a time, with a time
  limit), while the page shows its progress;
- gets up to three suggested examples: lines that a well-described pull request
  wrote and that `git blame` shows still exist today;
- is visible only to the browser that added them (a random id kept in the
  browser), up to three per browser, and is kept in memory, so a restart clears
  it.

For operations, every request gets an id that appears in all of its log lines.
`/metrics` counts requests, errors, tokens and feedback, and `/healthz` reports
readiness. A GitHub Action checks the site every 30 minutes and opens an issue if
it is down. The app runs as a Docker container on Render, which redeploys
automatically after the tests pass on GitHub.
