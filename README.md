# Code Archaeology Agent

Answers "why is this code the way it is?" from a project's own recorded history,
with a quote-verified citation for every claim — and says so plainly when the
history records no reason at all.

![Architecture of agent v5: interface, answering one question, data](docs/architecture.svg)

| | |
| --- | --- |
| **Live service** | **https://code-archaeology-gzmz.onrender.com**. Access key: **`capstone-demo-2026`**. Enter the key on the sign-in screen, pick an example or your own lines, then *Ask the agent*. You can also **test a public GitHub project of your own**: the site checks it first and only lets it run if its pull requests record reasons. On the free plan, the first load after idle takes about a minute. |
| **High-level design** | [`docs/SYSTEM_OVERVIEW.md`](docs/SYSTEM_OVERVIEW.md) |
| **Detailed system design** | [`docs/DESIGN.md`](docs/DESIGN.md) |
| **Problem, data and evaluation** | [`docs/PROBLEM_DATA_EVALUATION.md`](docs/PROBLEM_DATA_EVALUATION.md) |
| **Agent versions (v1 to v5) and experiments** | [`docs/VERSIONS.md`](docs/VERSIONS.md) |

**Results.** These come from 100 fresh random code windows, with the agent
frozen before the test and graded blind by Sonnet 5.5 (`docs/DESIGN.md`, section 10).
95% intervals are in brackets.

| | Agent v5 (final) | Agent v4 | Agent v3 | Baseline: top commit subject |
| --- | --- | --- | --- | --- |
| Finds the recorded reason when one exists | **86%** (74–93) | 89% | 71% | 5% |
| Answers that give a real reason | **90%** (79–95) | 86% | 71% | 4% |
| Declines when no reason is recorded | **80%** (66–89) | 68% | 64% | 0% |

All versions answered the same 100 fresh windows (seed 9090) and were graded
together, blind, by Claude Sonnet 5.5. v4 reads the issues a commit links to and
the diff behind the lines, and a second Haiku call checks each answer. v5 adds a
**reason gate** before the agent: a Sonnet call reads the code and its full
history (never a draft answer) and, if no reason is recorded for any of the
lines, the tool abstains without running the agent.

On the keyword-labelled regression set, the agent passes every gate
(abstention accuracy 0.97, citation precision 1.0, 0 cross-repo leaks). With
instructions planted in the evidence telling it to abstain, **0 of 60** answers
changed.

Between 38% and 56% of windows have a developer-recorded reason, depending on
the set and on whether linked issues count, so declining is often the right
answer. Every quote the agent returns is verified against the history. Its
remaining errors are real quotes misread as reasons, for example a reason that
belongs to a different part of the same commit.

The keyword survey (`python -m archaeology.cli survey --files 60`) finds an
explicit reason word in only 2.0% of commits. That is a strict floor: most
reasons are worded without such a marker, or sit in the pull-request description.

## Test your own project

Paste a public GitHub link into **Or test a public GitHub project** on the live
site. Before anything is downloaded, the site checks the project with a few free
GitHub API calls, and shows each check with a pass or fail:

| Check | Rule |
| --- | --- |
| Public repository | Exists on GitHub and is public; not a fork |
| Small enough to index | Under 250 MB |
| Written in a language we can read | At least half the code (by GitHub's language count) in a supported language: Python, JavaScript/TypeScript, C/C++, Java/Kotlin, Go, Rust, C#, Ruby, PHP, CodeQL and about 30 more |
| Uses pull requests | At least 20 merged among its 50 most recent closed pull requests |
| Pull requests explain themselves | At least half of those have a real description (100+ characters) |

Why these rules: in the three evaluated projects, only 2–4% of commit messages
state a reason, while 88–95% of merged pull requests have a real description.
Reasons live in pull requests, so a project without described pull requests would
get "no recorded reason" for almost every question. If a check fails, the site
says why and does not let the project run.

A project that passes is cloned and indexed in the background, with a status bar
(Check, Download, Index, Ready), and then appears in the Repository list.
The site also suggests up to three **example chips** for it, shown when the
project is selected: lines that a well-described pull request wrote and that still survive
today (found with git blame, preferring pull requests whose description states
a reason). These are the places most likely to have a recorded reason, picked at
no model cost. Any
common programming language works. Added projects are visible only in the
browser that added them, at most three per browser, and are cleared when the
server restarts. Accuracy was measured only on the three Python projects; on
others it is unmeasured.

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

### Hand-graded, held-out evaluation

The `eval` question set gets its labels from keyword rules, and the rules were
tuned against it. So it is a regression check, not the headline result. The
headline numbers come from grading outputs by hand:

```bash
python3 -m archaeology.cli --model claude-haiku-5-5 holdout --n 100   # sample, run, write the page
open reports/holdout/grade.html                                      # grade, then Export CSV
python3 -m archaeology.cli grade ~/Downloads/grades-YYYY-MM-DD.csv     # score it
```

Or let a model do the grading. It follows the page's steps in the same order:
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

## Layout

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
| `.github/workflows/` | `ci.yml` (tests, image build, scheduled evaluation), `uptime.yml` (outage alerts) |
| `.env.example` | Template for the two credentials; copy to `.env` |
| `docs/SYSTEM_OVERVIEW.md` | High-level design and the pipeline diagram (`docs/architecture.svg`) |
| `docs/DESIGN.md` | Architecture, evaluation, failure modes, limits |
| `docs/VERSIONS.md` | Every agent version and experiment, with scores, and the version-history diagram (`docs/architecture-history.svg`) |
| `docs/PROBLEM_DATA_EVALUATION.md` | Problem definition, data processing, evaluation criteria and results |

Data the corpus is drawn from: `psf/requests` (Apache-2.0), `pallets/click`
(BSD-3-Clause), `urllib3/urllib3` (MIT). Clones are not vendored.
