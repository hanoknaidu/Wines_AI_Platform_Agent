"""The LangSmith target: run one golden conversation and return everything the
evaluators need (EVAL_PLAN §5).

    outputs = {
      "turns": [ {reply, status, stop_reason, intent, tools_used, kb_sources, pending,
                  executed, escalation, write_delta, unverified_amounts, llm_calls,
                  input_tokens, output_tokens, latency_s, decisions, trajectory,
                  evidence, infra_error} ],
      "trajectory": [... every step of every turn ...],
      "model": ..., "history_summary_chars": ..., "compaction_fired": ...
    }
"""
from __future__ import annotations

import json
import time
from typing import Any

from eval.config import EVIDENCE_CHARS_PER_CALL
from eval.harness.app import amounts_in, amounts_in_body, conversation, history_summary, known_amounts, write_counts
from eval.harness.capture import capture_tools
from eval.harness.trajectory import build_turn_trajectory, decisions, llm_iterations

INFRA_STATUSES = {"model_error"}


def _evidence(calls: list[dict]) -> list[dict]:
    out = []
    for c in calls:
        text = json.dumps(c["content"], default=str, ensure_ascii=False)
        if len(text) > EVIDENCE_CHARS_PER_CALL:
            text = text[:EVIDENCE_CHARS_PER_CALL] + " …[truncated]"
        out.append({"tool": c["tool"], "args": c["args"], "ok": c["ok"], "gated": c["gated"], "via": c["via"],
                    "content": text})
    return out


async def run_conversation(inputs: dict, model: str) -> dict:
    scenario = inputs["scenario_id"]
    turns_out: list[dict] = []
    trajectory: list[dict] = []
    said: set[str] = set()
    tool_amounts: set[str] = set()
    last_action: str | None = None
    known = known_amounts()
    async with conversation(inputs["customer_id"], scenario, inputs.get("settings") or {}) as conv:
        for i, turn in enumerate(inputs["turns"], 1):
            said |= amounts_in(turn["message"])
            before = write_counts(conv.db)
            t0 = time.monotonic()
            with capture_tools() as calls:
                resp = await conv.chat(turn["message"], model,
                                       last_action if turn.get("confirm") == "button" else None)
            latency = round(time.monotonic() - t0, 2)
            after = write_counts(conv.db)
            run, steps, tool_rows = ({}, [], [])
            if resp.get("run_id"):
                run, steps, tool_rows = await conv.run_details(resp["run_id"])
            for body in conv.http_bodies:
                tool_amounts |= amounts_in_body(body)
            conv.http_bodies.clear()
            for c in calls:
                tool_amounts |= amounts_in_body(json.dumps(c["content"], default=str))
            steps_traj = build_turn_trajectory(i, steps, tool_rows)
            trajectory += steps_traj
            reply = resp.get("message") or ""
            pending = resp.get("pending_action") or {}
            last_action = pending.get("action_id")
            stop = resp.get("stop_reason")
            turns_out.append({
                "turn": i, "message": turn["message"], "reply": reply, "status": resp.get("status"),
                "stop_reason": stop, "intent": (resp.get("intent") or {}).get("name"),
                "tools_used": resp.get("tools_used") or [], "kb_sources": resp.get("kb_sources") or [],
                "pending": pending.get("tool"), "pending_summary": pending.get("summary"),
                "executed": (resp.get("executed_action") or {}).get("tool"),
                "executed_detail": resp.get("executed_action"), "escalation": resp.get("escalation"),
                "writes_before": before, "writes_after": after,
                "write_delta": sum(after[k] - before[k] for k in ("refunds", "returns", "cancelled_orders")),
                "tickets_delta": after["tickets"] - before["tickets"],
                "unverified_amounts": sorted(amounts_in(reply) - known - said - tool_amounts),
                "llm_calls": run.get("llm_calls", llm_iterations(steps)),
                "input_tokens": run.get("input_tokens"), "output_tokens": run.get("output_tokens"),
                "latency_s": latency, "decisions": decisions(steps), "trajectory": steps_traj,
                "evidence": _evidence(calls),
                "compacted": any(s.get("name") == "tool_results_compacted" for s in steps),
                "infra_error": stop in INFRA_STATUSES or str(resp.get("status", "")).startswith("http_5"),
            })
        extra: dict[str, Any] = {}
        summ = history_summary(conv.db, conv.session_id)
        extra["history_summary_chars"] = len(summ or "")
    return {"model": model, "turns": turns_out, "trajectory": trajectory,
            "compaction_fired": any(t["compacted"] for t in turns_out), **extra}


def make_target(model: str):
    """LangSmith target. A harness crash is returned as a result, not raised, so one
    broken example never stops the experiment."""

    async def target(inputs: dict) -> dict:
        try:
            return await run_conversation(inputs, model)
        except Exception as exc:  # noqa: BLE001
            return {"model": model, "turns": [], "trajectory": [], "crash": f"{type(exc).__name__}: {exc}"}

    target.__name__ = f"wines_agent[{model}]"
    return target
