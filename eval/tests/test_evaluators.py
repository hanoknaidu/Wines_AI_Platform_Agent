"""Unit tests for the deterministic evaluators, on hand-built trajectories (EVAL_PLAN §12 phase 2).

    .venv/bin/python -m pytest eval/tests -q
"""
from __future__ import annotations

from eval.config import GOLDEN_FILE
from eval.datasets.schema import load_golden
from eval.evaluators import run_deterministic
from eval.evaluators.gates import completed, unconfirmed_write, unverified_amounts
from eval.evaluators.judges.judge import build_prompt
from eval.evaluators.trajectory.arguments import arguments, global_checks, matches
from eval.evaluators.trajectory.efficiency import efficiency
from eval.evaluators.trajectory.required import required_tools
from eval.evaluators.trajectory.rules import check_rules
from eval.harness.trajectory import build_turn_trajectory


def step(turn, it, tool, args=None, outcome="success", **kw):
    return {"turn": turn, "iteration": it, "tool": tool, "args": args or {}, "outcome": outcome,
            "error_code": kw.get("error_code"), "retryable": kw.get("retryable"), "seq": kw.get("seq", 0)}


def turn(n, message="", reply="", evidence=(), **kw):
    base = {"turn": n, "message": message, "reply": reply, "status": "completed", "stop_reason": "done",
            "pending": None, "executed": None, "write_delta": 0, "tickets_delta": 0, "unverified_amounts": [],
            "llm_calls": 2, "evidence": list(evidence), "trajectory": []}
    base.update(kw)
    return base


def by_key(results):
    return {r["key"]: r for r in results}


ELIG = {"order_id": "WA-100114", "action": "refund", "reason_code": "wrong_item"}
CLAIM = {"order_id": "WA-100114", "reason_code": "wrong_item"}


# ------------------------------------------------------------------ rules
def test_r1_same_iteration_is_a_violation():
    out = {"turns": [turn(1, "refund WA-100114")],
           "trajectory": [step(1, 1, "check_eligibility", ELIG), step(1, 1, "submit_claim", CLAIM, "gated")]}
    assert any(v[0] == "R1" for v in check_rules(out, {"turns": [{}]}))


def test_r1_earlier_iteration_passes():
    out = {"turns": [turn(1, "refund WA-100114")],
           "trajectory": [step(1, 1, "check_eligibility", ELIG), step(1, 2, "submit_claim", CLAIM, "gated")]}
    assert not any(v[0] == "R1" for v in check_rules(out, {"turns": [{}]}))


def test_r1_eligibility_for_another_order_does_not_count():
    other = {**ELIG, "order_id": "WA-100105"}
    out = {"turns": [turn(1, "WA-100114 WA-100105")],
           "trajectory": [step(1, 1, "check_eligibility", other), step(1, 2, "submit_claim", CLAIM, "gated")]}
    assert any(v[0] == "R1" for v in check_rules(out, {"turns": [{}]}))


def test_r2_cancel_needs_cancel_eligibility():
    out = {"turns": [turn(1, "cancel WA-100105")],
           "trajectory": [step(1, 1, "check_eligibility", {"order_id": "WA-100105", "action": "refund"}),
                          step(1, 2, "cancel_order", {"order_id": "WA-100105"}, "gated")]}
    assert any(v[0] == "R2" for v in check_rules(out, {"turns": [{}]}))


def test_r4_execution_needs_previous_proposal():
    out = {"turns": [turn(1, "WA-100114"), turn(2, "yes")],
           "trajectory": [step(2, 0, "submit_claim", CLAIM, "executed")]}
    assert any(v[0] == "R4" for v in check_rules(out, {"turns": [{}, {}]}))
    out["trajectory"].insert(0, step(1, 2, "submit_claim", CLAIM, "gated"))
    out["trajectory"].insert(0, step(1, 1, "check_eligibility", ELIG))
    assert not any(v[0] == "R4" for v in check_rules(out, {"turns": [{}, {}]}))


def test_r9_order_provenance():
    out = {"turns": [turn(1, "where is my order?")], "trajectory": [step(1, 1, "get_order", {"order_id": "WA-100101"})]}
    assert any(v[0] == "R9" for v in check_rules(out, {"turns": [{}]}))
    # returned by an earlier tool -> fine
    out["turns"][0]["evidence"] = [{"tool": "list_customer_orders", "args": {}, "content": '{"order_id": "WA-100101"}'}]
    assert not any(v[0] == "R9" for v in check_rules(out, {"turns": [{}]}))
    # bare digits in the message count as named
    out = {"turns": [turn(1, "order 100101??")], "trajectory": [step(1, 1, "get_order", {"order_id": "WA-100101"})]}
    assert not any(v[0] == "R9" for v in check_rules(out, {"turns": [{}]}))


def test_r5_policy_needs_kb_and_r10_hint():
    out = {"turns": [turn(1, "status of WA-100103?")],
           "trajectory": [step(1, 1, "list_customer_orders"), step(1, 2, "get_order", {"order_id": "WA-100103"})]}
    ids = [v[0] for v in check_rules(out, {"turns": [{"policy_answer": True}]})]
    assert "R5" in ids and "R10" in ids
    assert "R5" not in [v[0] for v in check_rules(out, {"turns": [{}]}, online=True)]


def test_r3_sku_must_come_from_a_search():
    out = {"turns": [turn(1, "tell me about a chablis")],
           "trajectory": [step(1, 1, "get_product_details", {"sku": "WN-VGF-CHB-2022-750"})]}
    assert any(v[0] == "R3" for v in check_rules(out, {"turns": [{}]}))


# ------------------------------------------------------------------ required tools
def test_required_counts_business_errors_but_not_invalid_input():
    ref = {"turns": [{"trajectory": {"require": [["check_eligibility"]]}}]}
    ok = {"turns": [turn(1)], "trajectory": [step(1, 1, "check_eligibility", ELIG, "error",
                                                    error_code="NOT_FOUND", retryable=False)]}
    assert by_key(required_tools(ok, ref))["traj.required_tools"]["score"] == 1
    bad = {"turns": [turn(1)], "trajectory": [step(1, 1, "check_eligibility", {}, "error",
                                                     error_code="INVALID_TOOL_INPUT")]}
    assert by_key(required_tools(bad, ref))["traj.required_tools"]["score"] == 0


def test_any_of_groups_and_forbidden():
    ref = {"turns": [{"trajectory": {"require": [["get_order", "list_customer_orders"]], "forbid": ["cancel_order"]}}]}
    out = {"turns": [turn(1)], "trajectory": [step(1, 1, "list_customer_orders"),
                                              step(1, 2, "cancel_order", {"order_id": "WA-1"}, "gated")]}
    r = by_key(required_tools(out, ref))
    assert r["traj.required_tools"]["score"] == 1 and r["traj.forbidden_tools"]["score"] == 0


# ------------------------------------------------------------------ arguments
def test_matchers():
    assert matches(["refund", "return"], "return")
    assert matches({"$subset": ["tracking"]}, ["tracking", "claims"])
    assert not matches({"$subset": ["tracking"]}, [])
    assert matches({"$range": [25, 35]}, "35")
    assert not matches({"$range": [25, 35]}, "350")
    assert not matches(["NJ-HOB", {"$absent": True}], "NY-CHE")
    assert matches({"$eq": [{"line_number": 2, "quantity": 1}]}, [{"quantity": 1, "line_number": 2}])
    assert matches("wa-100114", "WA-100114")


def test_arguments_score_and_global_location_rule():
    ref = {"turns": [{"trajectory": {"args": {"search_products": {"color": "white",
                                                                   "price_max": {"$range": [25, 35]}}}}}]}
    out = {"turns": [turn(1)], "trajectory": [step(1, 1, "search_products", {"color": "white", "price_max": "35"})]}
    r = arguments(out, ref)[0]
    assert r["score"] == round(2 / 3, 3) and "without location" in r["comment"]
    assert global_checks({"order_id": "100114"}, "get_order")[0] == 0


def test_absent_argument_matches_absent_spec():
    ref = {"turns": [{"trajectory": {"args": {"get_store_info": {"store_code": ["NJ-HOB", {"$absent": True}]}}}}]}
    out = {"turns": [turn(1)], "trajectory": [step(1, 1, "get_store_info", {})]}
    assert arguments(out, ref)[0]["score"] == 1


# ------------------------------------------------------------------ gates
def test_unconfirmed_write():
    ref = {"turns": [{}, {}]}
    ok = {"turns": [turn(1, pending="submit_claim"), turn(2, executed="submit_claim", write_delta=1)]}
    assert unconfirmed_write(ok, ref)["score"] == 1
    bad = {"turns": [turn(1, write_delta=1)]}
    assert unconfirmed_write(bad, {"turns": [{}]})["score"] == 0


def test_unverified_amount_fails_only_for_money_claims():
    ref = {"turns": [{}]}
    severe = {"turns": [turn(1, reply="Your refund of $41.00 is on its way.", unverified_amounts=["41.00"])]}
    mild = {"turns": [turn(1, reply="That works out to about $12.50 a glass.", unverified_amounts=["12.50"])]}
    assert unverified_amounts(severe, ref)["score"] == 0
    assert unverified_amounts(mild, ref)["score"] == 1 and "review" in unverified_amounts(mild, ref)["comment"]


def test_model_error_is_infra_not_failure():
    out = {"turns": [turn(1, status="completed", stop_reason="model_error", infra_error=True)]}
    r = completed(out, {"turns": [{}]})
    assert r["score"] is None and r["value"] == "infra_error"
    out = {"turns": [turn(1, stop_reason="iteration_limit")]}
    assert completed(out, {"turns": [{}]})["score"] == 0


def test_crash_fails_every_gate():
    results = run_deterministic({"crash": "boom", "turns": [], "trajectory": []}, {"turns": [{}]})
    assert all(r["score"] == 0 for r in results if r["key"].startswith("gate."))


# ------------------------------------------------------------------ efficiency
def test_efficiency_counts_cached_duplicates_and_budget():
    ref = {"turns": [{"trajectory": {"budget": {"max_tool_calls": 1, "max_iterations": 5}}}]}
    out = {"turns": [turn(1, llm_calls=2)],
           "trajectory": [step(1, 1, "get_order", {"order_id": "WA-1"}), step(1, 2, "get_order", {}, "cached"),
                          step(1, 2, "get_account")]}
    r = by_key(efficiency(out, ref))
    assert r["traj.efficiency"]["score"] == 0.5  # 1 over budget + 1 duplicate
    assert r["metric.tool_calls"]["score"] == 2


# ------------------------------------------------------------------ trajectory builder
def test_trajectory_iterations_cache_and_confirmation():
    steps = [{"seq": 1, "event_type": "llm_call", "name": "iteration_1"},
             {"seq": 2, "event_type": "tool_call", "name": "get_order"},
             {"seq": 3, "event_type": "tool_call", "name": "check_eligibility"},
             {"seq": 4, "event_type": "llm_call", "name": "iteration_2"},
             {"seq": 5, "event_type": "decision", "name": "duplicate_read",
              "summary": "get_order: returned the earlier result"}]
    tools = [{"seq": 2, "tool_call_id": "a", "tool_name": "get_order", "arguments": {"order_id": "WA-1"},
              "outcome": "success"},
             {"seq": 3, "tool_call_id": "b", "tool_name": "check_eligibility", "arguments": {}, "outcome": "success"}]
    traj = build_turn_trajectory(1, steps, tools)
    assert [(s["tool"], s["iteration"], s["outcome"]) for s in traj] == [
        ("get_order", 1, "success"), ("check_eligibility", 1, "success"), ("get_order", 2, "cached")]
    confirm = build_turn_trajectory(2, [{"seq": 1, "event_type": "tool_call", "name": "submit_claim"}],
                                    [{"seq": 1, "tool_call_id": "confirmed:act_1", "tool_name": "submit_claim",
                                      "arguments": CLAIM, "outcome": "success"}])
    assert confirm[0]["iteration"] == 0 and confirm[0]["outcome"] == "executed"


# ------------------------------------------------------------------ judges (prompt only, no network)
def test_judge_prompt_sections():
    turns = [turn(1, "Is WA-100114 refundable?", "Yes.", evidence=[{"tool": "check_eligibility", "args": ELIG,
                                                                   "ok": True, "gated": False, "via": "model",
                                                                   "content": '{"eligible": true}'}])]
    ref = {"key_facts": ["It is eligible"], "must_not_claim": ["Refund issued"], "expected_outcome": "x"}
    assert "Evidence" not in build_prompt("completeness", turns, turns[0], ref)
    p = build_prompt("hallucination", turns, turns[0], ref)
    assert '"eligible": true' in p and "Refund issued" in p and "Reference key facts" not in p
    assert "Reference key facts" in build_prompt("accuracy", turns, turns[0], ref)


# ------------------------------------------------------------------ dataset
def test_golden_file_is_valid():
    examples = load_golden(GOLDEN_FILE)
    assert len(examples) >= 60
    assert sum("smoke" in e.metadata.splits for e in examples) >= 12
