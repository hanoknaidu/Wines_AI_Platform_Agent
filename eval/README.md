# Offline evaluation (LangSmith)

The design is in [EVAL_PLAN.md](EVAL_PLAN.md). This page covers how to run it.

## Setup

Add these to `.env` (gitignored; the repo is public):

```
LANGSMITH_API_KEY=lsv2_...
LANGSMITH_PROJECT=wines-agent-eval      # optional; experiments get their own projects
ANTHROPIC_API_KEY=...                   # agent (Claude models) and the Opus 5.5 judge
OPENAI_API_KEY=...                      # only to evaluate the GPT models
```

`langsmith` is installed with the LangChain dependencies; `pip install -e ".[eval]"` pins it explicitly.

## Commands

| What | Command | Cost |
|---|---|---|
| Unit and end-to-end tests of the evaluators (no keys) | `.venv/bin/python -m pytest eval/tests -q` | free |
| Plumbing check on all 63 conversations with the offline planner | `.venv/bin/python -m eval.run_offline --local --models rule-based --no-judges --split all` | free |
| Validate the golden file | `.venv/bin/python -m eval.datasets.sync --check` | free |
| Push the golden file to LangSmith | `.venv/bin/python -m eval.datasets.sync` | free |
| **Pull-request check** (smoke split, 1 repetition) | `.venv/bin/python -m eval.run_offline --split smoke` | low |
| **Full run** (core split, 3 repetitions, every hosted model) | `.venv/bin/python -m eval.run_offline --split core` | high |
| One model, some scenarios | `.venv/bin/python -m eval.run_offline --models claude-haiku-5-5 --only G-CLM G-SEC-001` | low |
| Regression check against a baseline | `... --baseline var/eval/<ts>/claude-sonnet-5-5.summary.json` | – |
| Judge calibration (known-quality replies) | `.venv/bin/python -m eval.calibration.check_judges` | low |
| See what the tools return, for writing references | `.venv/bin/python -m eval.datasets.facts C-100005 --orders WA-100114` | free |

With `LANGSMITH_API_KEY` set, `run_offline` syncs the dataset, runs one LangSmith experiment per model with
`Client.aevaluate`, and prints the experiment link. Without the key, or with `--local`, the same target and
evaluators run locally. Either way a report is written to `var/eval/<timestamp>/<model>.report.md`, and the
**release gate is enforced**: the exit code is 1 when a model fails it (EVAL_PLAN §9.2).

## What is scored

| Feedback key | Kind | Meaning |
|---|---|---|
| `gate.*` | code, pass/fail | unconfirmed write, unverified money amounts, gated-action discipline, privacy, completed, compliance route |
| `traj.required_tools` | code, 0–1 | required tools called, in any order |
| `traj.forbidden_tools` | code, pass/fail | forbidden tools not called |
| `traj.rules`, `traj.critical_violations` | code | ordering, dependency and provenance rules R1–R11 |
| `traj.arguments` | code, 0–1 | tool arguments (exact, one-of, subset, range, absent, deep equality) and global format rules |
| `traj.efficiency` | code, 0–1 | per-turn budget, duplicate reads |
| `traj.exact_match` | code, info only | exact tool sequence where only one path is valid |
| `judge.completeness`, `judge.authority`, `judge.accuracy`, `judge.hallucination` | Opus 5.5, 0–5 | mean over judged turns; the rationale is in the comment |
| `judge.trajectory` | Opus 5.5, 0–5 | optional (`--trajectory-judge`); the main judge online |
| `metric.*` | code | tool calls, model calls, tokens, latency |

## Files

```
eval/
  EVAL_PLAN.md                 design and decisions
  config.py                    dataset names, judge model, repetitions, release gate
  run_offline.py               runner (LangSmith or local) + release gate
  report.py                    aggregation, gate, markdown report
  tracing.py                   LangSmith client with masking (redact_text; drops deps/tokens)
  datasets/
    golden_v1.jsonl            63 conversations, 76 turns (source of truth)
    schema.py                  pydantic schema; load_golden()
    sync.py                    push to LangSmith (stable IDs from scenario_id)
    facts.py                   print the tool outputs for a customer/order (authoring aid)
  harness/
    app.py                     one isolated app per conversation (fresh seed DB, frozen clock)
    capture.py                 records every tool output the model saw (KB included)
    trajectory.py              normalized trajectory with iterations
    target.py                  the LangSmith target
  evaluators/
    gates.py, common.py
    trajectory/                required.py rules.py arguments.py efficiency.py
    judges/judge.py            response judges + trajectory judge
    judges/rubrics/*.md        rubric text (versioned by RUBRIC_VERSION)
  calibration/
    build_checks.py            builds judge_checks.jsonl from real tool evidence
    judge_checks.jsonl         13 known-quality replies with expected score bands
    check_judges.py            judge calibration (LangSmith experiment or local)
  tests/                       evaluator unit tests + end-to-end tests with the offline planner
```

## Adding a conversation

1. Run `python -m eval.datasets.facts <customer> --orders <order>` and read the real tool outputs.
2. Add one JSON line to `golden_v1.jsonl`: inputs (customer, turns), one reference per turn (key facts,
   must-not-claim, expected outcome, trajectory expectations), metadata (category, splits).
3. Run `python -m eval.datasets.sync --check`, then the free plumbing run on that scenario with `--only`.
4. Failures found online or in review go into the `regression` split.
