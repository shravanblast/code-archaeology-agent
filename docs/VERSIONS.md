# Agent versions

Every version of the agent, what changed, why, and how it scored. Each version
was tuned on the **development set** (the same 100 windows each time) and then
checked on a **fresh test set** it had never seen. Experiments that did not help
are listed too, with the reason they were dropped.

All scores come from the blind Claude Sonnet 5.5 judge described in
[PROBLEM_DATA_EVALUATION.md](PROBLEM_DATA_EVALUATION.md):

- **Precision:** of the answers given, how many were correct.
- **Recall:** of windows with a recorded reason, how often the agent gave it.
- **Abstention:** of windows with no recorded reason, how often it declined.

The agent is Claude Haiku 5.5 in every version.

![Every part of the system with the version that added it, and the path from v1 to v5](architecture-history.svg)

In this diagram each part carries a badge for the version that added it. The
simpler diagram of the current system (v5) is [architecture.svg](architecture.svg).


## Summary

| Version | What it added | Dev precision | Dev recall | Dev abstention | Test (P / R / A) |
| --- | --- | --- | --- | --- | --- |
| v1 | Trust levels and verified quotes | 59% | 85% | 59% | not run |
| v2 | Stricter prompt; hedging refused | 68% | 69% | 80% | not run |
| v3 | v2 plus partial answers | 70% | 90% | 72% | 61 / 92 / 53 (seed 4242) |
| v4 | Linked issues, diffs, Haiku answer check | 76% | 82% | 64% | 86 / 89 / 68 (seed 9090) |
| **v5** | **v4 plus a Sonnet reason gate before the agent** | **85%** | **82%** | **80%** | **90 / 86 / 80** (seed 9090) |

On the seed 9090 test set, v3 was re-run beside v4 so the two could be graded on
the same windows. There v3 scored 71 / 71 / 64. The gap between v3's two test
sets (61% vs 71% precision) shows how much one set of 100 windows varies, which
is why later versions were always compared on the same windows.

Dev rows for v1 to v3 come from earlier judge runs. Graded side by side with v4
on the same development windows, v3 scored 68 / 72 / 70.


## v1: trust levels and verified quotes

- `git blame` finds the commits that own the lines; their commit messages, PR
  descriptions and review comments are the evidence.
- Text is split into two trust levels: the developer's own words, and anyone
  else's (reviewers). An answer needs at least one developer quote.
- Every quote is checked word for word against the history before it is accepted.

**Problem:** it often treated a description of the change ("add X") as a reason.


## v2: stricter prompt, hedging refused

- The prompt spells out that "what changed" is not "why".
- Answers that hedge ("does not explicitly say…") are refused in code; the agent
  must abstain instead.

**Result:** abstention rose to 80%, but recall fell to 69%. It gave up whenever a
reason covered only some of the lines.


## v3: partial answers

- The agent can answer for the lines a reason covers and list the rest as having
  no recorded reason.

**Result:** recall back to 90% with abstention at 72% on the development set.
This was the first version on the live site.


## v4: linked issues, diffs, answer check

- **Linked issues.** When a commit says "fixes #914", issue #914 is fetched. If
  the developer opened it, or closed it with that commit, it counts as their own
  words; otherwise it can only support an answer.
- **The diff behind the lines.** The agent sees the exact change that produced
  the selected lines, so it can tell whether a reason is about these lines or
  another part of the commit.
- **Answer check.** A separate Haiku call reads each draft and refuses it if the
  quotes only describe the change, or explain other lines. After two refusals
  the agent must abstain.

**Result:** big gains in precision and recall over v3 on the same test windows
(86% vs 71%, 89% vs 71%), but abstention stayed low (68%).

**Cost:** about 22,500 Haiku tokens per question (v3: about 16,300).


## Experiments that were dropped

| Experiment | Dev P / R / A | Why it was dropped |
| --- | --- | --- |
| Stricter answer check with an "overreach" verdict | 71 / 70 / 66 | Refused 52 answers and lost recall |
| Abstain unless cited commits own most of the lines (no model) | not run: simulated | Real reasons often cover few lines: at 50% coverage it lost 25 correct answers to fix 11 |
| Answer check with Sonnet instead of Haiku | 80 / 80 / 68 | Too small a gain; a checker that reads the draft tends to agree with it |
| Reason gate with Haiku | 75 / 78 / 68 | Could not tell "no reason" from "minor reason" reliably |
| Reason gate blocking "none" and "some" | 94 / 56 / 94 | Highest abstention, but lost a quarter of recall |

All of these were tested on the development set only, mostly by replaying the
saved answers, so they cost little.


## v5: reason gate (final)

- Before the agent runs, a **Sonnet** call reads the code and the full history of
  the commits that own it (messages, PR text, linked issues, diffs), but never a
  draft answer.
- It answers one question: is a reason recorded for **most** of the lines, only a
  **minor part**, or **none**?
- On **none**, the tool abstains and the agent never runs. On the other two, v4
  runs unchanged.

**Why it works when the answer check did not:** the check reads an argument for
one reason plus the quotes chosen for it. The gate reads the history cold, the
way the judge does.

**Result on the test set:** abstention 68% to 80%, precision 86% to 90%, recall
89% to 86% (two windows with a real reason were blocked).

**Cost:** about 5,700 Sonnet tokens per question (about 1.5 cents), and the
agent is skipped whenever the gate blocks.

**How it was scored:** the gate runs before the agent, so on every window v5 is
exactly v4's graded answer, or an abstention. `cli gate --out reports/test-v4`
runs only the gate and scores v5 from the existing grades.

**Caveat:** the gate and the judge are both Sonnet and read the same history,
so part of the gain may be the two agreeing with each other. A 20-window human
spot check agreed with the judge on 14 (see the Limits in
[DESIGN.md](DESIGN.md#13-limits-and-next-steps)); it is too small, and too open to
one person's bias, to settle this.


## Reports

| Run | Folder |
| --- | --- |
| v1, v2, v3 on the development set | `reports/holdout`, `reports/holdout-v2`, `reports/holdout-v3` |
| v3 test (seed 4242) | `reports/test-final` |
| v4 vs v3, development | `reports/dev-v4` (also the gate and Sonnet-check replays) |
| Stricter check experiment, development | `reports/dev-v4b` |
| v5, v4 and v3, test (seed 9090) | `reports/test-v4` (`gate-v5.json` holds v5's scores) |
| Regression set (60 questions): agent, injection run, no-model baseline | `reports/haiku-final`, `reports/haiku-injection`, `reports/baseline` |
