"""Offline evaluation runner (EVAL_PLAN §5, §9).

LangSmith mode (default when LANGSMITH_API_KEY is set): syncs the golden dataset, runs
one experiment per model with ``Client.aevaluate`` (target = the real app in-process,
evaluators = gates + trajectory + judges), then applies the release gate. Local mode
(--local, or no key) runs the same target and evaluators without LangSmith.

The release gate is enforced: the exit code is 1 when any model fails it.

    python -m eval.run_offline --split smoke                       # PR check, 1 repetition
    python -m eval.run_offline --split core --repetitions 3        # nightly / before merge
    python -m eval.run_offline --models claude-haiku-5-5 --only G-CLM-001 G-SEC
    python -m eval.run_offline --local --models rule-based --no-judges   # free plumbing check
    python -m eval.run_offline --split core --baseline var/eval/<ts>/claude-sonnet-5-5.summary.json
Results: var/eval/<timestamp>/<model>.{report.md, summary.json, rows.jsonl}
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eval import report  # noqa: E402
from eval.config import (  # noqa: E402
    DATASET_NAME,
    DEFAULT_CONCURRENCY,
    DEFAULT_REPETITIONS,
    EXPERIMENT_PREFIX,
    GOLDEN_FILE,
    JUDGE_MODEL,
    OUT_DIR,
    RUBRIC_VERSION,
    file_sha,
    git_sha,
    langsmith_configured,
    load_env,
    prompt_hash,
)
from eval.datasets.schema import load_golden  # noqa: E402
from eval.evaluators import build, run_deterministic  # noqa: E402
from eval.harness.target import make_target  # noqa: E402


def _select(examples: list, split: str, only: list[str] | None) -> list:
    out = [e for e in examples if split == "all" or split in e.metadata.splits]
    if only:
        out = [e for e in out if any(e.inputs.scenario_id.startswith(p) for p in only)]
    return out


def _available_models(requested: list[str] | None) -> tuple[list[str], dict[str, str]]:
    from app.agent.harness.gateway import catalog
    from eval.harness.app import make_settings
    s = make_settings()
    offered = {m.id for m in catalog.available_models(s)}
    wanted = requested or [m for m in s.agent_models_enabled if m in catalog.BY_ID
                           and catalog.BY_ID[m].provider != "rule_based"]
    skipped = {m: "not offered (no provider key or unknown model)" for m in wanted if m not in offered}
    return [m for m in wanted if m in offered], skipped


def _meta(model: str, split: str, repetitions: int, judged: bool, mode: str) -> dict:
    return {"agent_model": model, "judge_model": JUDGE_MODEL if judged else "none", "rubric_version": RUBRIC_VERSION,
            "split": split, "repetitions": repetitions, "git_sha": git_sha(), "prompt_hash": prompt_hash(),
            "dataset": DATASET_NAME, "golden_sha": file_sha(GOLDEN_FILE), "mode": mode,
            "retrieval": "BM25 (SQLite; no pgvector)"}


def _result_dict(r) -> dict:
    if isinstance(r, dict):
        return r
    return {"key": r.key, "score": r.score, "value": getattr(r, "value", None), "comment": r.comment}


# ------------------------------------------------------------------ local mode
async def run_local(model: str, examples: list, repetitions: int, judged: bool, traj_judge: bool,
                    concurrency: int) -> list[dict]:
    target = make_target(model)
    evaluators = build(judge=judged, traj_judge=traj_judge)
    sem = asyncio.Semaphore(concurrency)
    rows: list[dict] = []

    async def one(ex, rep: int):
        async with sem:
            inputs = ex.inputs.model_dump(mode="json")
            reference = ex.outputs.model_dump(mode="json", exclude_none=True)
            outputs = await target(inputs)
            results = run_deterministic(outputs, reference)
            for ev in evaluators[1:]:
                results += (await ev(inputs, outputs, reference))["results"]
            row = {"scenario_id": ex.inputs.scenario_id, "splits": ex.metadata.splits,
                   "category": ex.metadata.category, "repetition": rep, "results": results, "outputs": outputs}
            rows.append(row)
            ok = report._gates_pass(row)
            print(f"{'PASS' if ok else 'FAIL'}  {model:20} {ex.inputs.scenario_id} (rep {rep})", flush=True)

    await asyncio.gather(*(one(e, rep) for rep in range(repetitions) for e in examples))
    return sorted(rows, key=lambda r: (r["scenario_id"], r["repetition"]))


# ------------------------------------------------------------------ LangSmith mode
async def run_langsmith(model: str, examples: list, split: str, repetitions: int, judged: bool, traj_judge: bool,
                        concurrency: int, meta: dict) -> tuple[list[dict], str | None]:
    from eval.datasets.sync import example_id
    from eval.tracing import make_client
    client = make_client()
    wanted = {str(example_id(e.inputs.scenario_id)): e for e in examples}
    data = [e for e in client.list_examples(dataset_name=DATASET_NAME) if str(e.id) in wanted]
    missing = set(wanted) - {str(e.id) for e in data}
    if missing:
        raise SystemExit(f"{len(missing)} examples are not in LangSmith; run without --no-sync")
    results = await client.aevaluate(
        make_target(model), data=data, evaluators=build(judge=judged, traj_judge=traj_judge),
        experiment_prefix=f"{EXPERIMENT_PREFIX}-{split}-{model}", description=f"Offline eval of {model} on {split}",
        metadata=meta, num_repetitions=repetitions, max_concurrency=concurrency)
    rows = []
    async for row in results:
        ex = row["example"]
        sid = (ex.metadata or {}).get("scenario_id") or ex.inputs.get("scenario_id")
        golden = wanted[str(ex.id)]
        evs = row["evaluation_results"]["results"]
        rows.append({"scenario_id": sid, "splits": golden.metadata.splits, "category": golden.metadata.category,
                     "repetition": len([r for r in rows if r["scenario_id"] == sid]),
                     "results": [_result_dict(r) for r in evs], "outputs": row["run"].outputs or {}})
    return sorted(rows, key=lambda r: (r["scenario_id"], r["repetition"])), getattr(results, "url", None)


async def main() -> int:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--split", default="smoke", choices=["smoke", "core", "adversarial", "regression", "all"])
    ap.add_argument("--models", nargs="*", help="agent model IDs (default: every offered hosted model)")
    ap.add_argument("--only", nargs="*", help="scenario ID prefixes, e.g. G-CLM G-SEC-001")
    ap.add_argument("--repetitions", type=int, help=f"default 1 for smoke, {DEFAULT_REPETITIONS} otherwise")
    ap.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    ap.add_argument("--no-judges", action="store_true", help="deterministic evaluators only (no judge cost)")
    ap.add_argument("--trajectory-judge", action="store_true", help="also run the LLM trajectory judge (§8.6)")
    ap.add_argument("--local", action="store_true", help="do not use LangSmith")
    ap.add_argument("--no-sync", action="store_true", help="skip pushing the golden file to LangSmith first")
    ap.add_argument("--baseline", type=Path, help="summary.json of a baseline run, for the regression check")
    a = ap.parse_args()
    load_env()

    reps = a.repetitions or (1 if a.split == "smoke" else DEFAULT_REPETITIONS)
    judged = not a.no_judges
    if judged and not os.environ.get("ANTHROPIC_API_KEY"):
        print("The judges need ANTHROPIC_API_KEY (or pass --no-judges).", file=sys.stderr)
        return 2
    use_ls = not a.local and langsmith_configured()
    if not a.local and not use_ls:
        print("LANGSMITH_API_KEY not set: running locally (results are not uploaded).", file=sys.stderr)
    if not use_ls:  # local runs never send traces: the masking client is only wired into LangSmith mode
        os.environ["LANGSMITH_TRACING"] = os.environ["LANGCHAIN_TRACING_V2"] = "false"
    examples = _select(load_golden(GOLDEN_FILE), a.split, a.only)
    if not examples:
        print("No examples selected.", file=sys.stderr)
        return 2
    models, skipped = _available_models(a.models)
    for m, why in skipped.items():
        print(f"skipping {m}: {why}", file=sys.stderr)
    if not models:
        print("No model to run.", file=sys.stderr)
        return 2
    if use_ls:
        os.environ.setdefault("LANGSMITH_TRACING", "true")
        if not a.no_sync:
            from eval.datasets.sync import sync
            print("dataset:", sync())
    if JUDGE_MODEL in models and judged:
        print(f"note: {JUDGE_MODEL} is both agent and judge; expect some self-preference (EVAL_PLAN §7.2)",
              file=sys.stderr)
    baseline = json.loads(a.baseline.read_text())["summary"] if a.baseline else None

    out_dir = OUT_DIR / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    print(f"{len(examples)} conversations x {reps} repetition(s) x {len(models)} model(s) -> {out_dir}")
    all_pass = True
    for model in models:
        meta = _meta(model, a.split, reps, judged, "langsmith" if use_ls else "local")
        url = None
        if use_ls:
            rows, url = await run_langsmith(model, examples, a.split, reps, judged, a.trajectory_judge,
                                            a.concurrency, meta)
        else:
            rows = await run_local(model, examples, reps, judged, a.trajectory_judge, a.concurrency)
        if url:
            meta["langsmith_experiment"] = url
        summary = report.summarize(rows, judged)
        checks = report.release_gate(summary, judged, baseline)
        path = report.write(out_dir, model, rows, summary, checks, meta)
        passed = all(ok for _, ok, _ in checks)
        all_pass &= passed
        print(f"\n{model}: release gate {'PASS' if passed else 'FAIL'}  ->  {path}")
        for name, ok, val in checks:
            print(f"  {'✅' if ok else '❌'} {name}: {val}")
        if url:
            print(f"  LangSmith: {url}")
    return 0 if all_pass else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
