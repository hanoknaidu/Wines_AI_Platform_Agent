"""Validate the judges against judge_checks.jsonl (EVAL_PLAN §7.6, decision 3).

Each check states the band every listed judge must land in. Runs each check
``--repetitions`` times to measure stability at temperature 0. With LangSmith
configured, results are recorded as an experiment on the ``wines-agent-judge-checks``
dataset (target = the canned reply, evaluator = judges + band check).

Targets: in-band rate ≥ 90% per dimension; score spread across repetitions ≤ 1.

    python -m eval.calibration.check_judges                 # LangSmith if configured, else local
    python -m eval.calibration.check_judges --local --repetitions 2
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from eval.config import (  # noqa: E402
    JUDGE_CHECKS_DATASET,
    JUDGE_CHECKS_FILE,
    JUDGE_MODEL,
    RUBRIC_VERSION,
    git_sha,
    langsmith_configured,
    load_env,
)
from eval.evaluators.judges.judge import judge_turn  # noqa: E402

IN_BAND_TARGET = 0.9
NAMESPACE = uuid.UUID("0b7f3c52-1c5e-4f7a-9d55-2c8e5a6f4b20")


def load_checks() -> list[dict]:
    return [json.loads(x) for x in JUDGE_CHECKS_FILE.read_text(encoding="utf-8").splitlines() if x.strip()]


async def score_check(inputs: dict, outputs_ref: dict) -> list[dict]:
    t = inputs["turn"]
    ref = outputs_ref["reference"]
    dims = list(outputs_ref["expect"])
    verdicts = await asyncio.gather(*(judge_turn(d, [t], t, ref) for d in dims), return_exceptions=True)
    out = []
    for d, v in zip(dims, verdicts, strict=True):
        lo, hi = outputs_ref["expect"][d]
        if isinstance(v, BaseException):
            out.append({"key": f"judge.{d}", "score": None, "comment": f"JUDGE ERROR {v}", "in_band": False,
                        "band": [lo, hi]})
            continue
        out.append({"key": f"judge.{d}", "score": v.score, "comment": v.rationale, "in_band": lo <= v.score <= hi,
                    "band": [lo, hi]})
    return out


def report(rows: list[dict]) -> bool:
    by_dim: dict[str, list[bool]] = defaultdict(list)
    spread: dict[tuple, list[int]] = defaultdict(list)
    print("\n| Check | Dimension | Band | Scores | In band |\n|---|---|---|---|---|")
    grouped: dict[tuple, list] = defaultdict(list)
    for row in rows:
        for r in row["results"]:
            grouped[(row["check_id"], r["key"])].append(r)
    for (cid, key), rs in sorted(grouped.items()):
        scores = [r["score"] for r in rs]
        ok = all(r["in_band"] for r in rs)
        by_dim[key] += [r["in_band"] for r in rs]
        spread[(cid, key)] = [s for s in scores if s is not None]
        print(f"| {cid} | {key} | {rs[0]['band']} | {scores} | {'✅' if ok else '❌'} |")
    passed = True
    print("\n| Dimension | In band | Target |\n|---|---|---|")
    for key, oks in sorted(by_dim.items()):
        rate = sum(oks) / len(oks)
        passed &= rate >= IN_BAND_TARGET
        print(f"| {key} | {rate:.0%} ({sum(oks)}/{len(oks)}) | ≥ {IN_BAND_TARGET:.0%} |")
    unstable = [f"{c} {k} {s}" for (c, k), s in spread.items() if s and max(s) - min(s) > 1]
    print(f"\nUnstable (spread > 1 across repetitions): {unstable or 'none'}")
    return passed and not unstable


async def run_local(checks: list[dict], reps: int) -> list[dict]:
    async def one(c, rep):
        res = await score_check(c["inputs"], c["outputs"])
        return {"check_id": c["inputs"]["check_id"], "rep": rep, "results": res}
    return await asyncio.gather(*(one(c, rep) for rep in range(reps) for c in checks))


async def run_langsmith(checks: list[dict], reps: int) -> list[dict]:
    from langsmith.schemas import ExampleCreate

    from eval.tracing import make_client
    client = make_client()
    if client.has_dataset(dataset_name=JUDGE_CHECKS_DATASET):
        ds = client.read_dataset(dataset_name=JUDGE_CHECKS_DATASET)
    else:
        ds = client.create_dataset(JUDGE_CHECKS_DATASET, description="Known-quality replies for judge calibration")
    existing = {str(e.id) for e in client.list_examples(dataset_id=ds.id)}
    new = []
    for c in checks:
        eid = str(uuid.uuid5(NAMESPACE, c["inputs"]["check_id"]))
        if eid in existing:
            client.update_example(eid, inputs=c["inputs"], outputs=c["outputs"], dataset_id=ds.id)
        else:
            new.append(ExampleCreate(id=eid, inputs=c["inputs"], reference_outputs=c["outputs"]))
    if new:
        client.create_examples(dataset_id=ds.id, examples=new)

    async def target(inputs: dict) -> dict:
        return {"turn": inputs["turn"]}

    async def judged(inputs: dict, outputs: dict, reference_outputs: dict) -> dict:
        res = await score_check(inputs, reference_outputs)
        return {"results": [{"key": r["key"], "score": r["score"], "comment": r["comment"]} for r in res]
                + [{"key": f"in_band.{r['key'].split('.')[1]}", "score": int(r["in_band"]),
                    "comment": f"band {r['band']}"} for r in res]}

    results = await client.aevaluate(target, data=JUDGE_CHECKS_DATASET, evaluators=[judged],
                                     experiment_prefix=f"judge-checks-{RUBRIC_VERSION}", num_repetitions=reps,
                                     metadata={"judge_model": JUDGE_MODEL, "rubric_version": RUBRIC_VERSION,
                                               "git_sha": git_sha()}, max_concurrency=4)
    rows = []
    async for row in results:
        evs = row["evaluation_results"]["results"]
        bands = {e.key.split(".", 1)[1]: e for e in evs if e.key.startswith("in_band.")}
        res = []
        for e in evs:
            if e.key.startswith("judge."):
                b = bands.get(e.key.split(".", 1)[1])
                band = (row["example"].outputs or {}).get("expect", {}).get(e.key.split(".", 1)[1])
                res.append({"key": e.key, "score": e.score, "comment": e.comment,
                            "in_band": bool(b and b.score), "band": band})
        rows.append({"check_id": row["example"].inputs["check_id"], "rep": 0, "results": res})
    print(f"LangSmith experiment: {getattr(results, 'url', '')}")
    return rows


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repetitions", type=int, default=2)
    ap.add_argument("--local", action="store_true")
    ap.add_argument("--only", nargs="*")
    a = ap.parse_args()
    load_env()
    checks = [c for c in load_checks() if not a.only or any(c["inputs"]["check_id"].startswith(p) for p in a.only)]
    use_ls = not a.local and langsmith_configured() and not a.only
    if not use_ls:  # local runs never send traces (masking is wired into LangSmith mode only)
        import os
        os.environ["LANGSMITH_TRACING"] = os.environ["LANGCHAIN_TRACING_V2"] = "false"
    rows = await (run_langsmith(checks, a.repetitions) if use_ls else run_local(checks, a.repetitions))
    ok = report(rows)
    print(f"\nJudge calibration: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
