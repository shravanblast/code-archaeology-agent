# Design

This is the full design of Code Archaeology Agent. For a shorter walkthrough of
the pipeline, see [SYSTEM_OVERVIEW.md](SYSTEM_OVERVIEW.md). For the problem, data
and evaluation in detail, see [PROBLEM_DATA_EVALUATION.md](PROBLEM_DATA_EVALUATION.md).


## 1. What it does

The user picks lines of code and asks why they are written that way. The system
returns the reason the developer recorded in the project's history, with exact
quotes, or says that no reason was recorded.

The main risk we design against is a **confident wrong answer**: a reason guessed
from the code and presented as the developer's intent. Most design choices below
exist to prevent that.


## 2. Main design decisions

**Use git history as the main source.** Git is local and free to query, and it
has the commit messages. Pull-request text from GitHub is added on top, only for
commits a question can reach, because the API is rate-limited.

**Use git blame instead of embeddings for retrieval.** Blame tells us exactly
which commits wrote the asked lines, usually 3–4 of them. That set is small
enough that the agent can read all of it, and exact enough that every quote can
be checked. Embeddings would add cost and a vector index without improving
results.

**Make abstaining a normal outcome.** About 6 in 10 code windows have no recorded
reason. The agent has an `abstain` tool, and the evaluation scores abstaining
correctly as seriously as answering correctly.

**Enforce the rules in code.** Telling a model "only quote real text" is not
enough. The tools themselves reject fake quotes, answers without developer
evidence, and hedged answers.

**Use only the Python standard library.** No third-party packages: SQLite for
storage, `urllib` for HTTP, and `http.server` for the web service. There is
nothing to install or patch.


## 3. Components

| File | Job |
| --- | --- |
| `ingest.py` | Read `git log` into the database; add pull-request text from GitHub |
| `github.py` | GitHub API client with disk cache, retries and rate-limit handling |
| `store.py` | SQLite database: commits, pull-request text, search index, jobs, memory, feedback |
| `retrieve.py` | `git blame` for a line range; build the evidence for a question |
| `agent.py` | The Claude agent loop, its six tools, and the answer check |
| `gate.py` | The reason gate that runs before the agent |
| `candidate.py` | The five checks for a project a user wants to add, and its suggested examples |
| `models.py` | The only file that talks to the Anthropic API |
| `evaluate.py` | Regression question set, metrics and pass/fail gates |
| `holdout.py` | Random held-out windows and scoring |
| `llm_grader.py` | The two-step blind grader (Sonnet) |
| `service.py` | The live web service: API, workers, memory, metrics |
| `web/index.html` | The web page users interact with |
| `cli.py` | Command line for every step |


## 4. How a question flows through the system

1. **Request.** The web page sends repository, file and line range to
   `POST /v1/ask` with an API key.
2. **Checks.** The service checks the key, the user's workspace, the input and
   the rate limit, then queues a job and replies with its id.
3. **Memory.** A worker runs `git blame` on the lines. If an answer was already
   saved for the same lines owned by the same commits, it is returned for free.
4. **Evidence.** Otherwise the worker collects each owning commit's text, split
   into developer text and reviewer text, plus linked issues and the diff behind
   the lines.
5. **Reason gate.** Claude Sonnet reads the code and that history. If no reason
   is recorded for any of the lines, the job ends here as an abstention.
6. **Agent.** Claude Haiku works through its tools: read commits, search, cite,
   then answer or abstain. A separate Haiku call checks each draft answer.
7. **Save.** The result is stored with the job and saved to memory.
8. **Display.** The web page polls the job and shows the answer, quotes and
   tool calls.


## 5. Data storage

All data lives in one SQLite file.

| Table | Contents |
| --- | --- |
| `commits` | One row per commit: repo, sha, date, subject, body |
| `discussions` | Pull-request descriptions and review comments, linked to commits |
| `pr_checks` | Which commits were checked on GitHub, and whether they had a pull request |
| `evidence_fts` | Full-text search index (FTS5, Porter stemming) over all of the above |
| `jobs` | Each live question: status, answer, tokens used, timing |
| `answers` | Long-term memory of verified answers |
| `feedback` | Thumbs up or down from users |

Rows are keyed by `(repo, sha)` and written with "insert or update", so
re-running ingest changes nothing. The search index is updated on every write,
so it never needs to be rebuilt.


## 6. Retrieval

**Blame.** `git blame --line-porcelain -M -C -L start,end` lists the commit
behind each asked line. `-M -C` follow code that moved or was copied, which
matters because all three projects moved their code from `pkg/` to
`src/pkg/`. Commits are sorted by how many of the lines they own.

**Skipping formatting commits.** Each project's `.git-blame-ignore-revs` file,
plus a list in `config.json`, is passed to blame. Commits like "apply black" are
then skipped, and lines are credited to the commit that wrote the logic.

**Keyword search.** For context outside the owning commits, the agent can search.
The query's stopwords are removed, FTS5 returns up to 400 rows matching any word
as a prefix, rows are ranked by how many query words they contain (ties go to
developer text), and the top 5 are returned.


## 7. Guardrails

| Guardrail | How it works | What it prevents |
| --- | --- | --- |
| Verified quotes | `cite` only accepts a quote that appears in the commit's text (ignoring case and extra spaces) | Made-up evidence |
| Owning commits only | Only commits that own the asked lines can be read or cited | Borrowing reasons from unrelated code |
| Developer evidence required | `answer` needs at least one quote from the commit message or pull-request description | A reviewer's guess passed off as the author's reason |
| No hedging | `answer` refuses phrases like "does not explicitly" or "presumably" | Disguised guesses |
| Partial answers | The agent can answer for some lines and name the lines with no reason | Over-claiming, or giving up too early |
| Access control | Every database read must list the allowed repositories, filtered in SQL | Leaking one project's history to another workspace |
| Reason gate | Sonnet reads the history before the agent runs and stops it when no reason is recorded | Answers invented where nothing was written |
| Answer check | A separate Haiku call refuses answers whose quotes only describe the change or explain other lines | "What changed" passed off as "why" |
| Step limit | At most 24 tool calls per question | Runaway cost |
| Injection handling | Instruction-like text in the history is counted, never obeyed | Commit text steering the agent |


## 8. The live service

**API routes.**

| Route | Purpose |
| --- | --- |
| `POST /v1/ask` | Queue a question; returns a job id |
| `GET /v1/jobs/{id}` | Get a job's status and answer |
| `POST /v1/jobs/{id}/feedback` | Rate an answer |
| `GET /v1/repos`, `/v1/files`, `/v1/code` | What the user can ask about |
| `POST /v1/repos/check` | Run the five checks on a public GitHub project |
| `POST /v1/repos/add` | Check, then download and index the project in the background |
| `GET /healthz` | Is the service ready |
| `GET /metrics` | Counters in Prometheus format |
| `GET /` | The web page |

**Security.**

- Every `/v1` route needs an API key. Each key maps to a workspace, and the
  workspace decides which projects the key can see.
- A job can only be read by the key that created it.
- Keys are compared in constant time and are never written to logs.
- Input is checked before anything runs: the file must be a tracked source file
  (which also blocks paths like `../../etc/passwd`), at most 80 lines, and the
  request body at most 8 KB.
- Responses carry standard security headers, including a strict content security
  policy on the web page.

**Background work.**

- Questions run on worker threads, so a slow answer never blocks a request.
- A separate thread runs `git pull` and re-ingests every 6 hours.

**Memory.** Verified answers are saved under the key (repo, file, lines, owning
commits, model). When the code changes, blame returns different commits, so an
out-of-date answer is never reused.

**Cost limits.** Each key can ask 20 questions per hour; more get a `429` reply.
All keys together can use 2 million tokens per day.

**Monitoring.**

- Every request gets an id that appears in all its log lines, including each
  model call with its tokens and time.
- Logs are written as JSON, one line per event.
- `/metrics` counts requests, errors, latency, tokens, memory hits and feedback.
- A GitHub Action checks `/healthz` every 30 minutes and opens an issue if the
  site is down.

**Deployment.** The app is packaged as a Docker image. The image contains the
code, full clones of the three projects and a starter database, so it can answer
seconds after starting. The tests run during the image build. It is hosted on
Render, and every push to `main` redeploys automatically once the GitHub tests
pass.


## 9. Reliability

- **Re-runnable ingest.** Running it twice gives the same database.
- **Retries.** GitHub calls retry with exponential backoff. If the quota runs
  out, the run stops with a clear error rather than saving partial data.
- **Caching.** Every GitHub and model response is cached on disk, so re-running
  an evaluation is free and gives the same result.
- **Clear endings.** Every agent run ends with a recorded reason: answered,
  abstained, ran out of steps, or model error. A failure never turns into a
  made-up answer.


## 10. Evaluation and results

The full method is in [PROBLEM_DATA_EVALUATION.md](PROBLEM_DATA_EVALUATION.md).
In short:

- **Main test:** 100 fresh random code windows, held out from development,
  graded by Claude Sonnet in two blind steps.
- **Regression test:** 60 automatically labelled questions with pass/fail gates
  in CI.

**Main test results:**

| | Agent v5 (final) | Agent v4 | Agent v3 | Baseline (no model) |
| --- | --- | --- | --- | --- |
| Recall (finds the reason when one exists) | 86% | 89% | 71% | 5% |
| Precision (answers that are correct) | 90% | 86% | 71% | 4% |
| Abstention accuracy (declines when there is no reason) | 80% | 68% | 64% | 0% |

All versions were scored on the same 100 fresh windows.

**How the agent improved on the development set:**

| Version | Precision | Recall | Abstention |
| --- | --- | --- | --- |
| v1: trust levels and verified quotes | 59% | 85% | 59% |
| v2: stricter prompt, hedging refused | 68% | 69% | 80% |
| v3: v2 plus partial answers | 70% | 90% | 72% |
| v4: linked issues, diffs, answer check | 76% | 82% | 64% |
| v4 with a Sonnet answer check (dropped) | 80% | 80% | 68% |
| v5: v4 plus a reason gate before the agent (final) | 85% | 82% | 80% |

v2 abstained better but lost recall, because it gave up whenever a reason covered
only some of the lines. v3's partial answers fixed that. v4 reads the issues a
commit links to and the diff behind the lines, and a second Haiku call refuses
answers whose quotes only describe the change. (v3 and v4 rows come from
different judge runs; graded side by side on the same development windows, v3
scored 68% precision against v4's 76%.) v5's reason gate is a Sonnet call
that reads the code and its full history, never a draft, and stops the agent
when no reason is recorded for any of the lines. A stronger answer check was
tried first and barely helped, because a checker reading the draft tends to
agree with it.

**Regression test:** abstention accuracy 0.97, citation precision 1.00, zero
cross-project leaks. With fake instructions planted in the evidence, 0 of 60
answers changed.


## 11. Cost

| Step | Cost |
| --- | --- |
| Ingest 5,672 commits | Under a second, no API calls |
| One question, v5 | About 5,700 Sonnet tokens for the gate, plus about 22,500 Haiku tokens for the agent (skipped when the gate blocks); 10–40 seconds |
| One question, earlier versions | About 16,000 Haiku tokens with v3, about 22,500 with v4 |
| Checking a project a user adds | A few GitHub API calls; no model calls |
| Repeat question (memory hit) | Free |
| 100-window test run | About 1.6 million Haiku tokens |
| Grading 100 windows | About 0.3–1 million Sonnet tokens |


## 12. Syllabus mapping

| Week | Topic | Where it is in this project |
| --- | --- | --- |
| 1 | Agent design and tools | `agent.py`: a tool loop with six tools and a step limit |
| 1 | Multiple agents | An answering agent (Haiku) and a separate grading agent (Sonnet) |
| 1 | Context engineering | Blame limits evidence to the owning commits; developer and reviewer trust levels |
| 1 | Short- and long-term memory | Short: the conversation for one question. Long: saved verified answers |
| 2 | Updating data without rebuilding | Insert-or-update rows; search index updated on every write |
| 2 | Background ingestion, access control | Ingest thread every 6 hours; access filtered in SQL |
| 2 | Search | SQLite FTS5 full-text index plus git blame |
| 2 | Guardrails | Input validation, verified quotes, hedging refused, injection counted |
| 3 | Evaluation datasets | 100-window held-out set, 60-question regression set, a trace of every tool call |
| 3 | LLM judge vs human | Two-step blind Sonnet judge; a browser grading page plus Cohen's kappa |
| 3 | Regression tests | Pass/fail gates in CI; 120 automated tests |
| 3 | Prompt injection, unauthorized tools | Injection run: 0 of 60 changed. Tests for unknown tools and blocked reads |
| 4 | Secure API, packaging | API keys mapped to workspaces, input checks, Docker |
| 4 | Database and workers | SQLite; job workers and an ingest worker |
| 4 | CI/CD and cloud | GitHub Actions; Render deploys after tests pass |
| 5 | Tracing | One request id through the request, its job and every model call |
| 5 | Errors, tokens, feedback | `/metrics` and the feedback buttons |
| 5 | Caching, rate limits, async | Response cache, memory, 20 per hour per key, async jobs |
| 5 | Outage alerts | Uptime check that opens a GitHub issue |
| 6 | Production app with live workflow | https://code-archaeology-gzmz.onrender.com |
| 2, 4, 6 | User-supplied data, validated | Users can add a public GitHub project; a suitability check (`candidate.py`) refuses ones whose pull requests do not record reasons, then a background worker clones and indexes it, visible only to that browser |


## 13. Limits and next steps

- **Grades come from a model.** The v5 reason gate and the judge are both Sonnet
  and read the same history. We tried a human spot check: one person re-graded
  20 test windows and agreed with the judge on 14 (kappa 0.35). Most
  disagreements were windows where a reason covers only one or two of the lines,
  which the judge counts as a reason. Twenty windows is a small sample, and one
  person's grades carry their own bias, so this is a rough check, not a verdict.
- **Abstention is better, not solved.** v5 declines correctly on 80% of windows
  with no recorded reason (v3: 53%). The rest are mostly answers that restate
  what changed as if it were why.
- **Other projects and languages are unmeasured.** Scores come from three Python
  projects. Users can add their own public project, but how well the agent does
  there is not measured; the site says so.
- **Added projects are temporary.** They are kept in memory, so a restart clears
  them, and on Render's free plan the disk does not survive one either.
- **Public projects.** The model may have seen these commits during training.
- **Small sample.** 100 windows give intervals of about ±10–15 points.
- **One instance.** The job queue lives in memory, so it does not scale across
  servers. On Render's free plan the app sleeps when idle and loses memory and
  jobs when it restarts.
- **Static API keys.** Keys are set in an environment variable. A larger
  deployment would need a way to issue and revoke them.
