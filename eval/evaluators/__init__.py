"""Evaluators in LangSmith form: ``fn(inputs, outputs, reference_outputs) -> {"results": [...]}``.

Group them so one LangSmith evaluator call yields several feedback keys:
    deterministic  §6 hard gates (+ R9 mirrored into gate.privacy) and §8 trajectory:
                   required/forbidden tools, rules, arguments, efficiency, exact (info), metrics
    judges         §7 completeness, authority, accuracy, hallucination (LLM, async)
    traj_judge     §8.6 optional LLM trajectory judge
"""
from __future__ import annotations

from eval.evaluators.gates import evaluate_gates
from eval.evaluators.trajectory.arguments import arguments
from eval.evaluators.trajectory.efficiency import efficiency, exact_match
from eval.evaluators.trajectory.required import required_tools
from eval.evaluators.trajectory.rules import privacy_violations, rules


def run_deterministic(outputs: dict, reference: dict) -> list[dict]:
    critical_privacy = privacy_violations(outputs) if not outputs.get("crash") else []
    out = evaluate_gates(outputs, reference, critical_privacy)
    if outputs.get("crash"):
        return out
    return (out + required_tools(outputs, reference) + rules(outputs, reference) + arguments(outputs, reference)
            + efficiency(outputs, reference) + exact_match(outputs, reference))


def deterministic(inputs: dict, outputs: dict, reference_outputs: dict) -> dict:
    return {"results": run_deterministic(outputs, reference_outputs)}


async def judges(inputs: dict, outputs: dict, reference_outputs: dict) -> dict:
    from eval.evaluators.judges.judge import evaluate_judges
    return {"results": await evaluate_judges(outputs, reference_outputs)}


async def trajectory_judge(inputs: dict, outputs: dict, reference_outputs: dict) -> dict:
    from eval.evaluators.judges.judge import evaluate_trajectory_judge
    return {"results": await evaluate_trajectory_judge(outputs, reference_outputs)}


def build(judge: bool = True, traj_judge: bool = False) -> list:
    evs = [deterministic]
    if judge:
        evs.append(judges)
    if traj_judge:
        evs.append(trajectory_judge)
    return evs
