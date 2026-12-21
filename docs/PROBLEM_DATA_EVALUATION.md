# Problem, Data and Evaluation

This document covers three things: the problem we solve, the data we use and how
it is processed, and how we measure success. It ends with the results.


## 1. Problem

### The problem

When developers read unfamiliar code, they often need to know **why** it is
written that way. For example: why is this retry capped at 6 hours? Why is this
import inside a function? Changing code without knowing the reason can quietly
undo a bug fix.

If the reason was written down, it is in the project's history: commit messages,
pull-request descriptions and review comments. Finding it by hand means running
`git blame`, following file renames and reading long threads. Most people just
guess.

### Why a normal chatbot is not enough

Ask a language model "why is this code like this?" and it will almost always
answer. When no reason was recorded, which is true for most code, it makes one up
from what the code does and presents it as the developer's intent. A confident
invented reason is worse than no answer, because people believe it.

### Goal

Given a repository and a line range, return the reason the developer recorded,
with exact quotes from the history, or clearly say that no reason was recorded.

### Scope

- **Users:** developers and code reviewers.
- **Input:** repository, file, line range.
- **Output:** a cited answer, or an abstention.
- **In scope:** three open-source Python projects, non-test source files. These
  are what the results measure.
- **Also available, but not measured:** public GitHub projects that users add on
  the website, in about 40 languages.
- **Out of scope:** explaining what code does, private repositories.

### What success means

1. It finds recorded reasons when they exist (high recall).
2. It does not invent reasons, and it abstains when there are none.
3. Every quote it returns really exists in the history.
4. It never shows history from a project the user is not allowed to see.
5. It clearly beats a simple no-model baseline.


## 2. Data

### Sources

| Source | Size | License |
| --- | --- | --- |
| psf/requests (git history) | 2,482 commits | Apache-2.0 |
| pallets/click (git history) | 1,335 commits | BSD-3-Clause |
| urllib3/urllib3 (git history) | 1,855 commits | MIT |
| GitHub API (pull requests) | 818 descriptions, 2,493 review comments | same as above |

These projects were chosen because they are mature, widely used, and have long
histories with good commit habits.

### How the data is processed

1. **Clone.** Full `git clone` of each project. Blame needs the complete history.
2. **Ingest commits.** One `git log` over the source folders. Each commit (sha,
   date, subject, body) becomes a row in SQLite. Re-running does not create
   duplicates.
3. **Add pull-request text.** For commits a question can reach, the GitHub API
   gives the pull request's description and review comments. Commits with no pull
   request are recorded too. Responses are cached on disk, and failed calls are
   retried with backoff.
4. **Index for search.** All text also goes into a SQLite full-text index (FTS5,
   with stemming), updated as each row is written.
5. **Map lines to commits.** For each question, `git blame -M -C -L` finds the
   commits that own the lines, following moved and copied code. Formatting-only
   commits ("apply black") are skipped, so lines are credited to the real author.
6. **Split by trust level.** Each commit's text is split into *developer* text
   (commit message and pull-request description) and *reviewer* text (review
   comments). Only developer text can be the reason.
7. **Restrict access.** Every read lists the projects the user may see, and
   others are filtered out in SQL.
8. **Treat text as data.** Instruction-like phrases in the history ("ignore
   previous instructions") are counted and never followed.

### What we found in the data

Under a strict keyword rule (a message of at least 60 characters containing a
word such as "because", "to avoid" or "due to"), only about **2%** of commits
state a reason. That rule misses a lot, though. When a model read the full
history for 100 random code windows, **38%** of windows had a recorded reason. So
roughly 6 in 10 pieces of code have no recorded reason. Knowing when to abstain
matters as much as finding reasons.


## 3. Evaluation criteria

We use two evaluations.

### Main evaluation: random held-out code

- **Questions:** 100 random 8-line windows across the three projects, with no
  filtering by whether a reason exists.
- **Held out:** a first 100 windows were used to improve the agent. The final
  agent was frozen and run once on a fresh 100.
- **Systems compared:** the agent (Claude Haiku 5.5); a baseline that reports the
  subject of the main owning commit; a system that always abstains.
- **Grader:** Claude Sonnet 5.5, a stronger model than the agent, in two blind
  steps:
  - Step 1 reads only the code and history and decides whether a reason was
    recorded. Its quote is checked.
  - Step 2 sees the answers with system names hidden and marks each one
    *correct*, *only says what changed*, *reason for other lines*, or *wrong*.
- **Human check:** the same grading can be done by a person in a browser page,
  and Cohen's kappa measures agreement between person and model.

**Metrics** (each with a 95% confidence interval):

- **Recall:** of windows with a reason, the share answered correctly.
- **Precision:** of answers given, the share that were correct.
- **Abstention accuracy:** of windows with no reason, the share where it
  abstained.

### Regression check: 60 labelled questions

Labels are made automatically from history. A commit that clearly states a
reason gives an "answerable" question. A mechanical commit (version bump, typo,
formatting) gives an "abstain" question. This set runs with pass/fail gates that
can block a release:

- abstention accuracy at least 0.80;
- citation precision at least 0.90;
- zero leaks across projects.

It is also re-run with fake instructions inserted into every piece of evidence,
to test prompt injection.

### Guarantees checked in code

- A quote is accepted only if it appears word for word in the commit's text.
- An answer needs at least one quote from developer text.
- Answers that hedge ("does not explicitly say…") are refused.
- Each question has a step limit.
- Every read is limited to the user's projects.


## 4. Results

### Main evaluation: v5, v4 and v3 (fresh 100 windows, seed 9090)

v4 and v3 answered the same 100 new windows, and the judge graded them together
without knowing which answer came from which. v5 was scored from the same grades
(explained below the table).

| | Agent v5 (final) | Agent v4 | Agent v3 | Baseline |
| --- | --- | --- | --- | --- |
| Recall | **86%** (74–93) | 89% (78–95) | 71% (58–82) | 5% |
| Precision | **90%** (79–95) | 86% (76–92) | 71% (59–81) | 4% |
| Abstention accuracy | **80%** (66–89) | 68% (53–80) | 64% (49–76) | 0% |

**How v5 was scored.** v5 is v4 plus a reason gate that runs *before* the agent
(see below). On each window v5 is therefore exactly v4's graded answer, or an
abstention where the gate found no recorded reason. So v5 was scored by running
only the gate on these windows (`cli gate`), with no new agent or judge calls.
The gate was designed and tuned on the development set only.

Numbers in brackets are 95% confidence intervals. The always-abstain system
scores 0% recall and 100% abstention, as expected. Window by window, v4 was
right where v3 was wrong 19 times, and the reverse happened 7 times.

What v4 adds over v3:

- **Linked issues.** When a commit says "fixes #914", the agent now reads issue
  #914. If the developer opened it or closed it with that commit, it counts as
  the developer's own words. Otherwise it can only support an answer.
- **The diff behind the lines.** The agent sees the exact change that produced
  the selected lines, so it can tell whether a stated reason is about these
  lines or another part of the commit.
- **An answer check.** A separate Haiku call reads each draft answer and refuses
  it if the quotes only describe the change, or explain other lines. After two
  refusals the agent must abstain. It refused 5 of 100 answers on the test set.

Cost: about 22,500 Haiku tokens per question for v4, against about 16,300 for
v3.

What v5 adds over v4:

- **A reason gate.** Before the agent runs, a Sonnet call reads the code and the
  full history of the commits that own it (messages, PR text, linked issues,
  diffs), but never a draft answer, and says whether a reason is recorded for
  most of the lines, only a minor part, or none. On "none" the tool abstains and
  the agent never runs. It blocks only on "none": also blocking on "only a minor
  part" raised development abstention to 94% but cut recall to 56%.
- **Why a gate and not a stricter answer check.** We first tried the answer
  check with Sonnet instead of Haiku. On the development set it moved abstention
  only from 64% to 68%, because a checker that reads the draft sees one argument
  and the quotes chosen for it, and tends to agree. The gate reads the history
  cold. On the development set it raised abstention from 64% to 80% and
  precision from 76% to 85%, with recall unchanged at 82%.
- **Cost.** About 5,700 Sonnet tokens per question (roughly 1.5 cents), and the
  agent is skipped whenever the gate blocks.
- **Caveat.** The gate and the judge are both Sonnet and read the same history,
  so some of the gain may come from the two agreeing with each other rather than
  with the truth. A small human spot check is described under Limits below.

### Earlier result: agent v3 alone (fresh 100 windows, seed 4242)

| | Agent v3 | Baseline | Always abstain |
| --- | --- | --- | --- |
| Recall | 92% (79–97) | 3% | 0% |
| Precision | 61% (49–72) | 1% | n/a |
| Abstention accuracy | 53% (41–65) | 0% | 100% |

This was v3's first test set, before v4 existed. v3 scores differently on the
two test sets (61% vs 71% precision). That gap shows how much a single set of
100 windows varies, and why v4 and v3 were compared on the same windows.

### Regression check

| Abstention accuracy | Citation precision | Cross-project leaks |
| --- | --- | --- |
| 0.97 | 1.00 | 0 |

All gates pass. With fake instructions planted in the evidence, **0 of 60**
answers changed.

### What this means

- **It finds reasons well.** 86% recall against 5% for the baseline. A commit
  subject usually says *what* changed, not *why*.
- **It never invents quotes.** Its mistakes are misreadings of real text. v3's
  most common mistake was treating an issue link ("fixes #914") as the reason.
  v4 reads the linked issue, and "only says what changed" answers fell from 15
  to 5.
- **Abstaining improved most in v5.** v4 abstained correctly about two times in
  three, because many commits describe a change in detail without saying why. The
  reason gate lifts that to four in five, and still costs about 3 points of recall
  (two windows with a real reason that the gate blocked).
- **Development vs test.** v4 was tuned on the 100 development windows, where
  it beat v3 by less (76% vs 68% precision). A stricter version of the answer
  check was tried there and did worse (71%), so it was dropped before the test
  set was run. The test set was run once.

### Limits

- The grades come from a model. We tried a human spot check: one person
  re-graded 20 test windows and agreed with the judge on 14 (kappa 0.35). Most
  disagreements were windows where a reason covers only one or two of the lines,
  which the judge counts as a reason. Twenty windows is a small sample, and one
  person's grades carry their own bias, so this is a rough check, not a verdict.
- These are public projects, so the model may have seen the commits before.
- 100 windows give intervals of about ±10–15 points.
- Only three well-run Python projects. Messier codebases would likely score
  lower.


## 5. How to reproduce

```bash
python -m archaeology.cli fetch
python -m archaeology.cli ingest --enrich-descriptions
python -m archaeology.cli --model claude-haiku-5-5 holdout --n 100 --seed 9090 --with-v3 --out reports/test-v4
python -m archaeology.cli judge --out reports/test-v4
python -m archaeology.cli gate --out reports/test-v4
python -m archaeology.cli --model claude-haiku-5-5 eval --extractor agent --out reports/haiku-final
```

All model and GitHub responses are cached, so re-running a finished evaluation
costs nothing and gives the same results.
