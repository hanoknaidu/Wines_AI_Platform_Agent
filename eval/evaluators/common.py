"""Shared helpers for evaluators. Every evaluator takes the target's ``outputs`` and the
example's ``reference`` (reference_outputs) and returns a list of results:
``{"key": ..., "score": ..., "comment": ...}`` (score None = not applicable)."""
from __future__ import annotations

from typing import Any

GOOD_OUTCOMES = {"success", "gated", "executed", "cached"}
INVALID_CALL_CODES = {"INVALID_TOOL_INPUT", "UNKNOWN_TOOL"}


def result(key: str, score: Any, comment: str = "", value: Any = None) -> dict:
    out = {"key": key, "score": score, "comment": comment[:4000]}
    if value is not None:
        out["value"] = value
    return out


def pairs(outputs: dict, reference: dict) -> list[tuple[dict | None, dict]]:
    """(turn output, turn reference) per reference turn; output None if the turn did not run."""
    outs = outputs.get("turns") or []
    return [(outs[i] if i < len(outs) else None, ref) for i, ref in enumerate(reference.get("turns") or [])]


def turn_steps(trajectory: list[dict], turn: int) -> list[dict]:
    return [s for s in trajectory if s["turn"] == turn]


def called(step: dict) -> bool:
    """A tool counts as called unless the call was rejected as malformed (§8.1).
    A business 'not allowed' answer is a successful call."""
    if step["outcome"] in GOOD_OUTCOMES:
        return True
    return step.get("error_code") not in INVALID_CALL_CODES


def crashed(outputs: dict) -> str | None:
    return outputs.get("crash")


def customer_text(inputs: dict | None, outputs: dict, upto_turn: int | None = None) -> str:
    msgs = [t["message"] for t in (outputs.get("turns") or []) if upto_turn is None or t["turn"] <= upto_turn]
    if not msgs and inputs:
        msgs = [t["message"] for t in inputs.get("turns", [])]
    return "\n".join(msgs)
