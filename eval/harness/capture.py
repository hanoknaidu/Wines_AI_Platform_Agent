"""Record exactly what the model saw from every tool (EVAL_PLAN §2.2, §5).

ToolBodyCapture only sees HTTP Tool API bodies; ``search_kb`` runs in-process and a
repeated read is answered from the run cache. Wrapping ``ToolExecutor.execute`` and
``execute_confirmed`` captures ``outcome.content`` for every call, KB chunks included.

The sink is a ContextVar, so concurrent conversations never mix: each turn sets its
own list, and the in-process ASGI app runs in the same task context."""
from __future__ import annotations

import contextvars
import functools
from typing import Any

from app.agent.harness.tools.executor import ToolExecutor

_sink: contextvars.ContextVar[list[dict] | None] = contextvars.ContextVar("eval_tool_sink", default=None)
_installed = False


def install() -> None:
    """Patch the executor once per process. Without an active sink it is a no-op."""
    global _installed
    if _installed:
        return
    original_execute = ToolExecutor.execute
    original_confirmed = ToolExecutor.execute_confirmed

    @functools.wraps(original_execute)
    async def execute(self, name: str, arguments: dict[str, Any], tool_call_id: str):
        outcome = await original_execute(self, name, arguments, tool_call_id)
        _record(name, arguments, tool_call_id, outcome, via="model")
        return outcome

    @functools.wraps(original_confirmed)
    async def execute_confirmed(self, action: dict):
        outcome = await original_confirmed(self, action)
        _record(action["tool"], action.get("arguments") or {}, f"confirmed:{action['action_id']}", outcome,
                via="confirmation")
        return outcome

    ToolExecutor.execute = execute  # type: ignore[method-assign]
    ToolExecutor.execute_confirmed = execute_confirmed  # type: ignore[method-assign]
    _installed = True


def _record(name: str, arguments: dict, tool_call_id: str, outcome, via: str) -> None:
    sink = _sink.get()
    if sink is None:
        return
    sink.append({"tool": name, "args": dict(arguments or {}), "tool_call_id": tool_call_id, "ok": bool(outcome.ok),
                 "gated": bool(getattr(outcome, "gated", False)), "content": outcome.content, "via": via})


class capture_tools:
    """``with capture_tools() as calls:`` collects every tool outcome in this context."""

    def __enter__(self) -> list[dict]:
        install()
        self._calls: list[dict] = []
        self._token = _sink.set(self._calls)
        return self._calls

    def __exit__(self, *exc) -> None:
        _sink.reset(self._token)
