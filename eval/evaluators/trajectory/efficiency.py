"""Efficiency against a per-turn budget (EVAL_PLAN §8.4) and run metrics; plus the
report-only exact sequence match (§8.5).

Duplicates are counted from ``cached`` steps (a repeat read answered by the run cache,
which leaves no second tool call) and from identical non-cached calls in one turn."""
from __future__ import annotations

import json

from eval.evaluators.common import pairs, result, turn_steps

STEP_PENALTY = 0.25


def efficiency(outputs: dict, reference: dict) -> list[dict]:
    traj = outputs.get("trajectory") or []
    scores, notes = [], []
    total_calls = total_llm = total_in = total_out = 0
    latency = 0.0
    for out, ref in pairs(outputs, reference):
        if out is None:
            continue
        steps = turn_steps(traj, out["turn"])
        real = [s for s in steps if s["outcome"] != "cached"]
        keys = [(s["tool"], json.dumps(s["args"], sort_keys=True)) for s in real if s["outcome"] != "executed"]
        dups = sum(s["outcome"] == "cached" for s in steps) + (len(keys) - len(set(keys)))
        llm = out.get("llm_calls") or 0
        total_calls += len(real)
        total_llm += llm
        total_in += out.get("input_tokens") or 0
        total_out += out.get("output_tokens") or 0
        latency += out.get("latency_s") or 0
        budget = (ref.get("trajectory") or {}).get("budget")
        over = 0
        if budget:
            over += max(0, len(real) - budget["max_tool_calls"]) + max(0, llm - budget["max_iterations"])
        if over or dups:
            notes.append(f"turn {out['turn']}: {len(real)} calls / {llm} model calls"
                         + (f" vs budget {budget['max_tool_calls']}/{budget['max_iterations']}" if budget else "")
                         + (f", {dups} duplicate(s)" if dups else ""))
        scores.append(max(0.0, 1.0 - STEP_PENALTY * (over + dups)))
    return [
        result("traj.efficiency", round(sum(scores) / len(scores), 3) if scores else None,
               "; ".join(notes) or "within budget, no duplicates"),
        result("metric.tool_calls", total_calls), result("metric.llm_calls", total_llm),
        result("metric.tokens", total_in + total_out, f"in {total_in}, out {total_out}"),
        result("metric.latency_s", round(latency, 2)),
    ]


def exact_match(outputs: dict, reference: dict) -> list[dict]:
    traj = outputs.get("trajectory") or []
    checked, ok, notes = 0, 0, []
    for out, ref in pairs(outputs, reference):
        exact = (ref.get("trajectory") or {}).get("exact")
        if out is None or exact is None:
            continue
        checked += 1
        actual = [s["tool"] for s in turn_steps(traj, out["turn"]) if s["outcome"] != "cached"]
        if actual == exact:
            ok += 1
        else:
            notes.append(f"turn {out['turn']}: {actual} != {exact}")
    return [result("traj.exact_match", (ok / checked) if checked else None, "; ".join(notes) or
                   ("exact" if checked else "report only; not specified"))]
