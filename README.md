# Code Archaeology Agent

Answers "why is this code the way it is?" from a project's own recorded history,
with a quote-verified citation for every claim — and says so plainly when the
history records no reason at all.

**Results.** These come from 100 fresh random code windows, with the agent
frozen before the test and graded blind by Sonnet 5.5 (`docs/DESIGN.md` §9).
95% intervals are in brackets.

| | Agent (Haiku 5.5) | Baseline: top commit subject |
| --- | --- | --- |
| Finds the recorded reason when one exists | **92%** (79–97) | 3% |
| Answers that give a real reason | **61%** (49–72) | 1% |
| Declines when no reason is recorded | **53%** (41–65) | 0% |

On the keyword-labelled regression set, the agent passes every gate
(abstention accuracy 0.97, citation precision 1.0, 0 cross-repo leaks).

About 38% of windows have a developer-recorded reason, so declining is the right
answer more often than not. Every quote the agent returns is verified against
the history. Its remaining errors are real quotes misread as reasons, most often
an issue link such as "fixes #914" whose reason lives in an issue the tool does
not fetch.

The keyword survey (`python -m archaeology.cli survey --files 60`) finds an
explicit reason word in only 2.0% of commits. That is a strict floor: most
reasons are worded without such a marker, or sit in the pull-request description.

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
| `archaeology/agent.py` | The tool loop and its citation guard |
| `archaeology/models.py` | Anthropic wire format, headers and response cache |
| `archaeology/evaluate.py` | Keyword-labelled regression set, metrics, gates, baseline |
| `archaeology/holdout.py` | Random held-out windows, blind answers, scoring with Wilson intervals |
| `archaeology/llm_grader.py` | Two-step blind LLM grader and grader agreement (Cohen's kappa) |
| `archaeology/grade_template.html` | The hand-grading page `holdout` writes |
| `archaeology/cli.py` | `fetch`, `ingest`, `survey`, `ask`, `eval`, `holdout`, `judge`, `grade`, `agree` |
| `.env.example` | Template for the two credentials; copy to `.env` |
| `docs/DESIGN.md` | Architecture, evaluation, failure modes, limits |

Data the corpus is drawn from: `psf/requests` (Apache-2.0), `pallets/click`
(BSD-3-Clause), `urllib3/urllib3` (MIT). Clones are not vendored.
