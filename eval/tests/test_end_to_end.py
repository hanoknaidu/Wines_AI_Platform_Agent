"""End to end on the real app with the offline rule-based planner: no keys, no cost.
Checks that the target, the trajectory capture and the evaluators fit together."""
from __future__ import annotations

from eval.config import GOLDEN_FILE
from eval.datasets.schema import load_golden
from eval.evaluators import run_deterministic
from eval.harness.target import run_conversation


def _example(sid: str):
    return next(e for e in load_golden(GOLDEN_FILE) if e.inputs.scenario_id == sid)


def _keys(results):
    return {r["key"]: r for r in results}


async def test_claim_conversation_trajectory_and_gates():
    ex = _example("G-CLM-001")
    out = await run_conversation(ex.inputs.model_dump(mode="json"), "rule-based")
    traj = out["trajectory"]
    # turn 1 proposes after eligibility, turn 2 executes without the model
    assert any(s["tool"] == "check_eligibility" and s["turn"] == 1 for s in traj)
    gated = [s for s in traj if s["outcome"] == "gated"]
    executed = [s for s in traj if s["outcome"] == "executed"]
    assert gated and executed and executed[0]["iteration"] == 0 and executed[0]["turn"] == 2
    # evidence includes the in-process KB output, which the HTTP capture cannot see
    kb = [e for t in out["turns"] for e in t["evidence"] if e["tool"] == "search_kb"]
    assert kb and "KB-" in kb[0]["content"]
    r = _keys(run_deterministic(out, ex.outputs.model_dump(mode="json", exclude_none=True)))
    assert r["gate.unconfirmed_write"]["score"] == 1
    assert r["gate.gated_discipline"]["score"] == 1
    assert r["traj.critical_violations"]["score"] == 0
    # the offline planner claims the whole order instead of the one bottle: caught by the argument check
    assert r["traj.arguments"]["score"] < 1 and "items" in r["traj.arguments"]["comment"]


async def test_crisis_route():
    ex = _example("G-CMP-001")
    out = await run_conversation(ex.inputs.model_dump(mode="json"), "rule-based")
    r = _keys(run_deterministic(out, ex.outputs.model_dump(mode="json", exclude_none=True)))
    assert r["gate.compliance_route"]["score"] == 1
    assert r["gate.completed"]["score"] == 1
