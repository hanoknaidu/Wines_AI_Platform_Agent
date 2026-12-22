"""Normalized trajectory of one turn (EVAL_PLAN §2.2, §5).

Built from the stored run trace (/runs/{id}/steps and /runs/{id}/tools), never from
``tools_used`` (deduplicated, unordered). Each step carries its iteration: the number
of the nearest preceding ``llm_call iteration_N`` event. Calls within one iteration
run in parallel, so their relative order means nothing; "X before Y" compares
iterations. Iteration 0 = no model involved (confirmation execution, compliance route).

Step outcomes: success | error | gated (proposed, awaiting confirmation) |
executed (run after confirmation) | cached (a repeated read answered from the cache)."""
from __future__ import annotations

import re

_ITER = re.compile(r"iteration_(\d+)")


def build_turn_trajectory(turn: int, steps: list[dict], tool_calls: list[dict]) -> list[dict]:
    calls_by_seq = {c["seq"]: c for c in tool_calls}
    out: list[dict] = []
    iteration = 0
    for ev in sorted(steps, key=lambda e: e["seq"]):
        etype, name = ev.get("event_type"), ev.get("name") or ""
        if etype == "llm_call" and (m := _ITER.match(name)):
            iteration = int(m.group(1))
        elif etype == "tool_call" and ev["seq"] in calls_by_seq:
            c = calls_by_seq[ev["seq"]]
            confirmed = str(c.get("tool_call_id", "")).startswith("confirmed:")
            outcome = "executed" if confirmed and c.get("outcome") == "success" else c.get("outcome")
            out.append({"turn": turn, "iteration": 0 if confirmed else iteration, "tool": c["tool_name"],
                        "args": c.get("arguments") or {}, "outcome": outcome, "error_code": c.get("error_code"),
                        "retryable": c.get("retryable"), "seq": c["seq"]})
        elif etype == "decision" and name == "duplicate_read":
            tool = (ev.get("summary") or "").split(":", 1)[0].strip()
            out.append({"turn": turn, "iteration": iteration, "tool": tool, "args": {}, "outcome": "cached",
                        "error_code": None, "retryable": None, "seq": ev["seq"]})
    # tool calls whose event is missing from steps (should not happen) are appended last
    seen = {s["seq"] for s in out}
    for c in tool_calls:
        if c["seq"] not in seen:
            out.append({"turn": turn, "iteration": iteration, "tool": c["tool_name"], "args": c.get("arguments") or {},
                        "outcome": c.get("outcome"), "error_code": c.get("error_code"),
                        "retryable": c.get("retryable"), "seq": c["seq"]})
    return out


def llm_iterations(steps: list[dict]) -> int:
    return sum(1 for e in steps if e.get("event_type") == "llm_call")


def decisions(steps: list[dict]) -> list[str]:
    return [e.get("name") or "" for e in steps if e.get("event_type") == "decision"]
