# Code Archaeology Agent

**Why is this code written this way?** Pick some lines of code, and this tool
finds the reason the developer wrote down in the project's history (commit
messages, pull requests, linked issues). It answers with exact quotes, each one
checked against the history. When no reason was ever recorded, which is true of
most code, it says so instead of guessing.

![How the system works: preprocessing, using the website, and what happens when you ask](docs/architecture.svg)

## Try it

1. Open **https://code-archaeology-gzmz.onrender.com**. On the free plan, the
   first load after a quiet period takes about a minute.
2. Sign in with the access key **`capstone-demo-2026`**.
3. Pick a project and click one of its examples, or choose any file and lines.
4. Press **Ask the agent**. An answer takes 10–40 seconds.

You can also paste a link to **your own public GitHub project**. The site checks
it first and only lets it run if its pull requests explain their changes (see
[Test your own project](#test-your-own-project)).

## Documentation

| Document | What it covers |
| --- | --- |
| [System overview](docs/SYSTEM_OVERVIEW.md) | The whole system in one read: data, retrieval, the agent, evaluation, the website |
| [Design](docs/DESIGN.md) | Design decisions, components, guardrails, the live service, cost, limits |
| [Problem, data and evaluation](docs/PROBLEM_DATA_EVALUATION.md) | The problem, the data, how success is measured, full results |
| [Agent versions](docs/VERSIONS.md) | Every version from v1 to v5, experiments that were dropped, and why |

## Results

We tested on 100 random pieces of code (8-line "windows") that were never used
during development. A separate, stronger model (Claude Sonnet 5.5) graded every
answer blind, without knowing which system wrote it. Numbers in brackets are 95%
confidence intervals.

| | Agent v5 (final) | Agent v4 | Agent v3 | Baseline: top commit's subject line |
| --- | --- | --- | --- | --- |
| **Finds the reason** when one was recorded (recall) | **86%** (74–93) | 89% | 71% | 5% |
| **Answers are right** when it does answer (precision) | **90%** (79–95) | 86% | 71% | 4% |
| **Says "no reason"** when none was recorded (abstention) | **80%** (66–89) | 68% | 64% | 0% |

What changed between versions:

- **v4** reads the issues a commit links to and the exact change behind the
  lines, and a second Claude Haiku call checks each answer before it is shown.
- **v5** adds a **reason gate** before the agent. A Claude Sonnet call reads the
  code and its full history, and if no reason is recorded for any of the lines,
  the tool says so without running the agent at all.

Other findings:

- Only 38–56% of code windows have a recorded reason, so "no recorded reason" is
  often the right answer.
- Every quote the agent returns is checked word for word against the history. Its
  remaining mistakes are real quotes misread as reasons, such as a reason that
  belongs to a different part of the same change.
- On a separate 60-question regression set, every automated quality gate passes.
  When we planted fake instructions in the history ("ignore previous
  instructions…"), **0 of 60** answers changed.

## Test your own project

Paste a public GitHub link into **Or test a public GitHub project** on the
website. Before anything is downloaded, the site runs five checks using a few
free GitHub API calls, and shows each one as pass or fail:

| Check | Rule |
| --- | --- |
| Public repository | Exists on GitHub and is public; not a fork |
| Small enough to index | Under 250 MB |
| Written in a language we can read | At least half the code is in a supported language: Python, JavaScript/TypeScript, C/C++, Java/Kotlin, Go, Rust, C#, Ruby, PHP, CodeQL and about 30 more |
| Uses pull requests | At least 20 merged among its 50 most recent closed pull requests |
| Pull requests explain themselves | At least half of those have a real description (100+ characters) |

**Why these rules?** In the three projects we evaluated, only 2–4% of commit
messages give a reason, but 88–95% of merged pull requests have a real
description. Reasons live in pull requests. A project without described pull
requests would get "no recorded reason" for almost every question, so the site
refuses it and says why.

**What happens next:**

- The project is downloaded and indexed in the background, with a progress bar
  (Check, Download, Index, Ready).
- It then appears as a project card, with up to three **suggested examples**:
  lines written by well-described pull requests that still exist today. These
  are found with `git blame` and cost nothing to pick.
- Added projects are visible only in the browser that added them, at most three
  per browser, and are cleared when the server restarts.
- Accuracy was measured only on the three Python projects. On other projects it
  is untested.

## Setup

```bash
git clone <this folder>            # standard library only, nothing to install
cd CapstoneProject
python -m unittest discover -s tests -v
```

Run the pipeline:

```bash
python -m archaeology.cli fetch                  # clone the corpus (full history)
python -m archaeology.cli ingest                 # git history -> store
python -m archaeology.cli ingest --enrich 10     # add pull-request discussion (needs GITHUB_TOKEN)
python -m archaeology.cli survey                 # measure recorded-reason density
```

Ask one question:

```bash
python -m archaeology.cli ask psf/requests src/requests/adapters.py 120 150
```

The key is read from the environment. Either export it, or paste it into `.env`:

```bash
cp .env.example .env     # then paste the key after ANTHROPIC_API_KEY=
```

`.env` is git-ignored. A variable exported in your shell takes precedence over
the file, so a local `.env` can never override a CI secret.

The model is a flag. Comparing a stronger model against a cheaper one is part of
the evaluation, not a configuration detail:

```bash
python -m archaeology.cli --model claude-haiku-5-5 eval --extractor agent --out reports/haiku
```

Run the evaluation. The baseline needs no key and no model:

```bash
python3 -m archaeology.cli eval --extractor baseline --per-label 10 --out reports/baseline
python3 -m archaeology.cli eval --extractor agent --judge --per-label 10 --out reports/agent
```

Add `--injection` to re-run every question with planted instructions spliced into
the evidence and report how often the outcome changes. It doubles model cost, so
it is opt-in.

`eval` exits non-zero when a gate fails, so it can gate a pipeline: `0` all gates
passed, `2` a gate failed, `3` an entitlement refusal, `4` a missing credential.

Each run writes `metrics.json`, `results.csv`, a trace per question under
`traces/`, and — with `--judge` — `calibration.csv` for you to fill in a
`human_match` column, so judge-to-human agreement can be measured before any
judge number is quoted.

### Held-out evaluation (the headline results)

The `eval` question set gets its labels from keyword rules, and the rules were
tuned against it. So it is a regression check, not the headline result. The
headline numbers come from random held-out windows. You can grade them by hand
in a browser page:

```bash
python3 -m archaeology.cli --model claude-haiku-5-5 holdout --n 100   # sample, run, write the page
open reports/holdout/grade.html                                      # grade, then Export CSV
python3 -m archaeology.cli grade ~/Downloads/grades-YYYY-MM-DD.csv     # score it
```

Or let a model do the grading, which is how the published results were made. It follows the page's steps in the same order:
Step 1 is a separate call that never sees the answers, and Step 2 marks the
answers under blind letters. It writes the page's CSV format, so **Import CSV**
on the page shows its critique for each question:

```bash
python3 -m archaeology.cli judge                    # Sonnet grades → reports/holdout/judge-graded.json
python3 -m archaeology.cli agree mine.csv reports/holdout/judge-grades.csv   # person vs model, Cohen's kappa
```

Use a different, stronger model than the agent being graded. Before you quote the
judge's numbers, grade about 20 questions by hand and check `agree`.

`holdout` draws random 8-line windows spread evenly over all surviving lines,
with no filtering by label. It skips only windows that overlap a question an
earlier run used. It runs three systems: the agent, the no-model baseline, and
one that always abstains. The grader first decides, from the full history, whether
a reason is recorded. Only then are the answers shown, under shuffled letters
with no system names. `grade` reports, for each system: answer precision,
reason recall, missed-reason rate and abstention accuracy, each with a 95%
Wilson interval. It also reports these separately for windows owned by a commit
that earlier tuning saw, so any leakage from tuning shows up.

## Run the live service

```bash
API_KEYS="my-key:ws-demo" python -m archaeology.cli serve      # http://localhost:8000
```

Open `http://localhost:8000`, paste the key, pick lines, and ask. The same API
from a script:

```bash
curl -s -H "Authorization: Bearer my-key" -X POST localhost:8000/v1/ask \
  -d '{"repo":"urllib3/urllib3","path":"src/urllib3/util/retry.py","start":220,"end":227}'
curl -s -H "Authorization: Bearer my-key" localhost:8000/v1/jobs/<job_id>
curl -s localhost:8000/metrics
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `API_KEYS` | (none: every call is refused) | `key:workspace` pairs; the workspace decides which repositories the key can read |
| `ANTHROPIC_API_KEY` | — | Model access |
| `MODEL` | `claude-haiku-5-5` | The agent's model |
| `RATE_LIMIT_PER_HOUR` | 20 | Questions per key per hour |
| `DAILY_TOKEN_BUDGET` | 2,000,000 | Global cap; `0` turns it off |
| `WORKERS` | 2 | Job worker threads |
| `INGEST_INTERVAL_MINUTES` | 360 | Background pull and ingest |
| `GITHUB_TOKEN` | — | Optional: enrich new commits with pull-request text |
| `TOKEN_COST_PER_MILLION` | — | Optional: adds an estimated-cost gauge to `/metrics` |

## Deploy to Render

1. On [render.com](https://render.com): **New → Blueprint**, and pick this
   repository. `render.yaml` defines the service.
2. Fill in the secrets it asks for: `ANTHROPIC_API_KEY`, `API_KEYS` (for example
   `<long-random-key>:ws-demo`) and, optionally, `GITHUB_TOKEN`.
3. After it deploys, turn on outage alerts:
   `gh variable set SERVICE_URL --body https://<your-service>.onrender.com`.

Pushes to `main` redeploy automatically once CI passes.

## Credentials

Both are read from the environment, or from a git-ignored `.env`:

- `ANTHROPIC_API_KEY` — required for `ask` and `eval --extractor agent`.
- `GITHUB_TOKEN` — optional; raises the API limit from 60 to 5,000 requests an
  hour. Without it, `ingest --enrich` stops early and says so. Commit history
  needs no token at all.

## Container

```bash
docker build -t code-archaeology .
docker run --rm -v "$PWD/repos:/app/repos" -v "$PWD/store:/app/store" \
  code-archaeology ingest
```

The image installs `git`, because blame is the retrieval layer.

## Files

| Path | Purpose |
| --- | --- |
| `archaeology/config.py` | Config loading, entitlements, and the marker vocabularies |
| `archaeology/store.py` | SQLite evidence store; enforces entitlement on every read |
| `archaeology/github.py` | GitHub client: disk cache, rate-limit handling, backoff |
| `archaeology/ingest.py` | Git history into the store, idempotently |
| `archaeology/retrieve.py` | Blame-driven retrieval, lexical search, injection scanning |
| `archaeology/agent.py` | The tool loop, its citation guard and the v4 answer check |
| `archaeology/gate.py` | v5's reason gate: abstain before the agent runs when no reason is recorded |
| `archaeology/candidate.py` | The suitability check for a public GitHub project a user wants to add |
| `archaeology/models.py` | Anthropic wire format, headers and response cache |
| `archaeology/evaluate.py` | Keyword-labelled regression set, metrics, gates, baseline |
| `archaeology/holdout.py` | Random held-out windows, blind answers, scoring with Wilson intervals |
| `archaeology/llm_grader.py` | Two-step blind LLM grader and grader agreement (Cohen's kappa) |
| `archaeology/grade_template.html` | The hand-grading page `holdout` writes |
| `archaeology/service.py` | The production service: secure API, job workers, background ingestion, memory, metrics |
| `archaeology/web/index.html` | The live web UI the service serves at `/` |
| `archaeology/cli.py` | `fetch`, `ingest`, `survey`, `ask`, `eval`, `holdout`, `judge`, `gate`, `grade`, `agree`, `serve`, `seed` |
| `seed/evidence.db` | Compact evidence store baked into the image (`cli seed`) |
| `render.yaml` | Render blueprint; auto-deploys after CI passes |
| `.github/workflows/` | `ci.yml` (tests and image build on every push; the paid evaluation only when started by hand), `uptime.yml` (outage alerts) |
| `.env.example` | Template for the two credentials; copy to `.env` |
| `docs/SYSTEM_OVERVIEW.md` | High-level design and the pipeline diagram (`docs/architecture.svg`) |
| `docs/DESIGN.md` | Architecture, evaluation, failure modes, limits |
| `docs/VERSIONS.md` | Every agent version and experiment, with scores, and the version-history diagram (`docs/architecture-history.svg`) |
| `docs/PROBLEM_DATA_EVALUATION.md` | Problem definition, data processing, evaluation criteria and results |

Data the corpus is drawn from: `psf/requests` (Apache-2.0), `pallets/click`
(BSD-3-Clause), `urllib3/urllib3` (MIT). Clones are not vendored.
