# Code Archaeology Agent: High-Level System Design

**What it does.** You point it at lines of code and ask *"why is this written this
way?"* It answers with the reason the developer recorded, backed by word-for-word
quotes from the project's history. When no reason was recorded, it says so.

![Pipeline overview](architecture.svg)

The pipeline has a live service in front of three stages. Each one is below:
what goes in, what happens, what comes out. The detailed design is in [`DESIGN.md`](DESIGN.md). The problem,
data and evaluation criteria are in
[`PROBLEM_DATA_EVALUATION.md`](PROBLEM_DATA_EVALUATION.md).

---

## 0. Serve: the live workflow

| | |
| --- | --- |
| **In** | A person in the web UI, or any HTTP client, choosing a repository, file and line range |
| **Process** | The **secure API** checks the API key and maps it to a workspace. That workspace's repositories are all the caller can read. It validates the request (a tracked source file, at most 80 lines) and applies a per-key rate limit and a daily token budget. The question becomes a **job** (`202 Accepted` plus a job id), because an answer takes 10–40 seconds. A **worker** first checks **long-term memory**: if the same lines are still owned by the same commits, the stored verified answer is returned at no cost. Otherwise it runs stage 2. A **background ingestion worker** pulls new commits every six hours. |
| **Out** | The answer, polled from `GET /v1/jobs/{id}`, with its verified quotes, owning commits and every tool call. The user can rate it 👍/👎. |

Operations:

- every request gets an ID that follows it into its job and every log line,
  including each model call with its tokens and latency;
- logs are JSON lines;
- `/metrics` (Prometheus format) counts requests, errors, latency, tokens,
  outcomes, memory hits, rate-limit refusals and feedback;
- `/healthz` reports readiness;
- a scheduled GitHub Action opens an issue if the deployed service stops
  answering.

**Live at https://code-archaeology-gzmz.onrender.com.** Deployment is a Docker image containing the code, the web UI, full clones of the
three repositories and a seed store. It is deployed on Render from
[`render.yaml`](../render.yaml). Render deploys automatically, but only after CI
passes on `main`.

## 1. Ingest: build the evidence store

| | |
| --- | --- |
| **In** | Full git clones of `psf/requests`, `pallets/click`, `urllib3/urllib3`, plus the GitHub REST API |
| **Process** | `git log` writes each commit (sha, date, subject, body) to SQLite. For commits a question can reach, the GitHub API adds the pull-request description and review comments. It also records commits that landed with *no* pull request, so "nothing was recorded" can be confirmed rather than assumed. |
| **Out** | One evidence store: 5,671 commits, 818 PR descriptions, 2,493 review comments |

Two properties are built in at this stage:

- **Rerunnable and polite.** Rows are keyed by commit sha, so ingesting twice
  changes nothing. GitHub responses are cached on disk and retried with backoff,
  which keeps the tool within GitHub's rate limits.
- **Access-scoped.** Every read must name the repositories the caller's workspace
  may see. Other repositories are filtered out in SQL, so their text can never
  reach the model.

## 2. Chunk and answer: one question

Most RAG systems cut documents into fixed-size chunks and look them up by
embedding similarity. This system's chunks are **commits**, and the lookup is
exact.

1. **Question to commits.** `git blame` maps the asked lines to the commits that
   last wrote them, following renames. It looks past formatting-only commits
   ("apply black"), so lines are credited to whoever wrote the logic. A typical
   8-line window maps to about 3–4 commits.
2. **Commits to evidence, in two trust tiers.**
   - **developer**: the commit message and PR description, written by the person
     who made the change. Only this tier can supply a reason.
   - **reviewers**: review comments, which anyone can write. These can add detail
     but never stand alone.
3. **Evidence to answer.** A Claude agent works through a small set of tools:
   list the commits, read one, search discussions, cite a quote, answer, or
   abstain. Rules are **enforced in code**, not just requested in the prompt:
   - a citation is accepted only if the quote appears word for word in that
     commit's evidence;
   - an answer needs at least one developer-tier citation;
   - an answer that hedges ("does not explicitly explain…") is refused, so the
     agent must either state a reason plainly or abstain;
   - a partial answer is allowed: the reason for some lines, plus which lines
     have none.
4. **Out:** a cited answer or an abstention, plus a full trace of every tool
   call, kept for debugging and evaluation.

## 3. Evaluate: is it right?

| Step | What happens |
| --- | --- |
| **Sample** | 100 random 8-line windows from all three projects, with no filtering. They are held out: none were used while the agent was being improved. |
| **Run** | Three systems answer each window: the agent; a baseline that reports the commit that last touched the lines; and one that always abstains. |
| **Grade** | Claude Sonnet, a different and stronger model than the Haiku agent, grades in two separate steps. **Step 1** sees only the code and history and decides whether a reason is recorded. **Step 2** sees the answers with system names hidden and marks each one *correct*, *only says what changed*, *reason for other code*, or *wrong*. |
| **Score** | Recall, precision and abstention accuracy, each with a 95% confidence interval |
| **Regression gate** | 60 automatically labelled questions with pass/fail thresholds, wired to exit codes so CI can block a bad change |

### Results (test set)

| | Agent | Baseline |
| --- | --- | --- |
| Finds the recorded reason when one exists | **92%** | 3% |
| Answers that give a real reason | **61%** | 1% |
| Declines when no reason is recorded | **53%** | 0% |

The regression set passes every gate. Every quote the agent returns is verified
against the history.

**Where it still falls short:** it sometimes treats an issue link ("fixes #914")
as the reason. That reason lives in the GitHub issue, which the tool does not
fetch yet, so fetching issues is the next improvement.

---

## Technology at a glance

| Concern | Choice | Why |
| --- | --- | --- |
| Language | Python, standard library only | No dependencies to install or patch |
| Storage | SQLite | One file, zero setup, SQL-level access filtering |
| Retrieval | `git blame` plus keyword search | Exact line ownership; embeddings would add cost without improving recall over 3–4 candidate commits |
| Model | Claude Haiku 5.5 (agent), Sonnet 5.5 (judge), over the Anthropic Messages API | A cheap agent, graded by a stronger independent model |
| Reproducibility | Disk cache of every model and GitHub response | Reruns are free and give identical results |
| API | Standard-library `ThreadingHTTPServer`, API keys mapped to workspaces | Authorization reuses the store's entitlement check, with no framework to secure |
| Async work | In-process job queue and worker threads; jobs persisted in SQLite | Slow agent runs never hold a request open, and a job survives a page reload |
| Search | SQLite FTS5 full-text index, updated on every write | New history is searchable immediately, with no index to rebuild |
| Memory | Verified answers keyed by lines plus owning commits | Repeat questions are free, and the memory goes stale automatically when the code changes |
| Delivery | Docker image on Render, with CI (tests and image build) gating auto-deploy | Tests on every push; deploys only on green; metered evaluation on a schedule |
| Alerting | Scheduled uptime check that opens a GitHub issue | Notifies the owner when the live service is down |
