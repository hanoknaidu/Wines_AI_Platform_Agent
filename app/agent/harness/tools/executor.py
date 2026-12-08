"""Executes tool calls chosen by the model (or the offline planner).

Pipeline per call: lookup -> Pydantic validation -> run rules -> confirmation gate ->
retrieval or Tool API call(s) -> normalized result -> trace + scratchpad.

Run rules:
* one gated action per run (F-2): a second proposal returns an error to the model;
* one support ticket per run (F-4): a second call returns the ticket already opened;
* an identical read in the same run returns the earlier result (no second API call).

Results to the model: the success payload, or ``{"error_code", "message", "retryable"}``.
A tool that fans out (``get_order`` with ``include``) returns the sections that succeeded
and an ``errors`` entry per failed section; it fails only if the order itself fails."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from pydantic import ValidationError

from app.agent.harness.rag.retriever import Retriever
from app.agent.harness.scratchpad import Scratchpad
from app.agent.harness.tools.client import ToolApiClient, ToolApiUnavailable, ToolHttpResult
from app.agent.harness.tools.registry import TOOLS_BY_NAME, Call, ToolSpec
from app.agent.harness.tracing import RunRecorder
from app.core.clock import iso

MAX_RESULT_CHARS = 14_000
PENDING_ACTION_TTL = timedelta(minutes=30)


@dataclass
class ToolOutcome:
    name: str
    ok: bool
    content: dict | list
    gated: bool = False

    def as_text(self) -> str:
        text = json.dumps(self.content, default=str, separators=(",", ":"))
        if len(text) > MAX_RESULT_CHARS:
            text = text[:MAX_RESULT_CHARS] + '…"(truncated)"'
        return text


@dataclass
class ToolRuntime:
    """Per-run tool context. Holds the delegated token; never shown to the model."""

    customer_number: str
    session_key: str
    run_key: str
    token: str
    client: ToolApiClient
    kb: Retriever
    recorder: RunRecorder
    scratchpad: Scratchpad
    intent: str | None = None
    kb_top_k: int = 4
    pending_action: dict | None = None  # proposed in THIS run
    executed_actions: list[dict] = field(default_factory=list)
    _read_cache: dict[str, ToolOutcome] = field(default_factory=dict)
    _ticket: ToolOutcome | None = None


class ToolExecutor:
    def __init__(self, runtime: ToolRuntime) -> None:
        self.rt = runtime

    @staticmethod
    def _error(name: str, code: str, message: str, retryable: bool = False, **extra) -> ToolOutcome:
        return ToolOutcome(name, False, {"error_code": code, "message": message, "retryable": retryable, **extra})

    async def execute(self, name: str, arguments: dict[str, Any], tool_call_id: str) -> ToolOutcome:
        started = time.perf_counter()
        outcome = await self._execute(name, arguments, tool_call_id, started)
        self.rt.scratchpad.record_tool(name, outcome.ok, outcome.content)
        return outcome

    async def _execute(self, name: str, arguments: dict[str, Any], tool_call_id: str, started: float) -> ToolOutcome:
        spec = TOOLS_BY_NAME.get(name)
        if spec is None:
            outcome = self._error(name, "UNKNOWN_TOOL", f"No tool named {name!r}",
                                  valid_tools=sorted(TOOLS_BY_NAME))
            self._record(tool_call_id, name, "read", arguments, None, None, None, outcome, 1, started)
            return outcome
        try:
            args = spec.input_model.model_validate(arguments or {})
        except ValidationError as exc:
            issues = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])
            outcome = self._error(name, "INVALID_TOOL_INPUT", issues)
            self.rt.recorder.event("validation", name, status="error", summary=issues)
            self._record(tool_call_id, name, spec.category, arguments, None, None, None, outcome, 1, started)
            return outcome

        if spec.requires_confirmation:
            return self._gate(spec, args, tool_call_id, started)
        if spec.one_per_run and self.rt._ticket is not None:
            self.rt.recorder.event("decision", "one_ticket_per_run", summary="returned the ticket already opened")
            return ToolOutcome(name, True, {**self.rt._ticket.content, "note": "A ticket was already opened in this "
                                            "conversation turn; no second ticket was created."})
        cache_key = f"{name}:{json.dumps(args.model_dump(mode='json'), sort_keys=True)}"
        if spec.category in ("read", "kb") and cache_key in self.rt._read_cache:
            self.rt.recorder.event("decision", "duplicate_read", summary=f"{name}: returned the earlier result")
            return self.rt._read_cache[cache_key]

        if spec.category == "kb":
            outcome = await self._search_kb(spec, args, tool_call_id, started)
        else:
            outcome = await self._http(spec, args, tool_call_id, started)
        if outcome.ok and spec.category in ("read", "kb"):
            self.rt._read_cache[cache_key] = outcome
        if outcome.ok and spec.one_per_run:
            self.rt._ticket = outcome
        return outcome

    async def execute_confirmed(self, action: dict) -> ToolOutcome:
        """Run a previously gated action after explicit customer confirmation.
        Deterministic: no model involved; Idempotency-Key = action id."""
        started = time.perf_counter()
        spec = TOOLS_BY_NAME[action["tool"]]
        args = spec.input_model.model_validate(action["arguments"])
        outcome = await self._http(spec, args, f"confirmed:{action['action_id']}", started,
                                   idempotency_key=action["action_id"])
        self.rt.executed_actions.append({"action_id": action["action_id"], "tool": spec.name, "ok": outcome.ok})
        self.rt.scratchpad.record_tool(spec.name, outcome.ok, outcome.content)
        return outcome

    # ------------------------------------------------------------------ internals
    def _gate(self, spec: ToolSpec, args, tool_call_id: str, started: float) -> ToolOutcome:
        if self.rt.pending_action is not None:  # F-2: proposals must not overwrite each other
            outcome = self._error(spec.name, "ONE_ACTION_PER_TURN",
                                  f"An action is already awaiting confirmation: {self.rt.pending_action['summary']}. "
                                  "Ask the customer about that one first.")
            self._record(tool_call_id, spec.name, spec.category, args.model_dump(mode="json", exclude_none=True),
                         None, None, None, outcome, 1, started)
            return outcome
        now = self.rt.recorder.clock.now()
        summary = spec.confirm_summary(args) if spec.confirm_summary else spec.name
        action = {
            "action_id": f"act_{uuid.uuid4().hex}",
            "tool": spec.name,
            "arguments": args.model_dump(mode="json", exclude_none=True),
            "summary": summary,
            "created_at": iso(now),
            "expires_at": iso(now + PENDING_ACTION_TTL),
            "proposed_in_run": self.rt.run_key,
        }
        self.rt.pending_action = action
        self.rt.scratchpad.proposed_action = {"tool": spec.name, "summary": summary}
        self.rt.recorder.event("action_gated", spec.name, summary=f"Awaiting explicit confirmation: {summary}",
                               payload={"action_id": action["action_id"], "tool": spec.name})
        outcome = ToolOutcome(spec.name, True, {
            "status": "confirmation_required",
            "action_id": action["action_id"],
            "summary": summary,
            "instructions": "Nothing has been done yet. Tell the customer exactly what will happen, as the summary "
                            "states it (including whether it opens a return and when any money is paid), and ask "
                            "them to reply 'yes' to confirm. Do not say it is done.",
        }, gated=True)
        self._record(tool_call_id, spec.name, spec.category, action["arguments"], "POST", None, None,
                     outcome, 1, started, outcome_label="gated")
        return outcome

    async def _search_kb(self, spec: ToolSpec, args, tool_call_id: str, started: float) -> ToolOutcome:
        result = await self.rt.kb.search(args.query, top_k=self.rt.kb_top_k, category=args.category,
                                         intent=self.rt.intent)
        hits = result.hits
        self.rt.recorder.kb_retrievals += 1
        for h in hits:
            src = {"id": h.doc_id, "title": h.title, "section": h.section}
            if src not in self.rt.recorder.kb_sources:
                self.rt.recorder.kb_sources.append(src)
        self.rt.recorder.event("kb_retrieval", "search_kb", summary=f"{len(hits)} chunks ({result.mode})",
                               payload={"query": args.query, "category": args.category, "mode": result.mode,
                                        "hits": [{"id": h.doc_id, "section": h.section, "score": round(h.score, 3)}
                                                 for h in hits]},
                               duration_ms=int((time.perf_counter() - started) * 1000))
        content = {"results": [h.as_dict() for h in hits]} if hits else {
            "results": [], "note": "Nothing in the knowledge base is relevant to this query. If the question is "
                                   "unrelated to this retailer, say it is outside your role. If it is about the "
                                   "retailer, do not improvise policy; offer a follow-up ticket (P3, kb_gap)."}
        outcome = ToolOutcome(spec.name, True, content)
        self._record(tool_call_id, spec.name, "kb", args.model_dump(exclude_none=True), None, None, None, outcome,
                     1, started, response_summary={"hits": [h.doc_id for h in hits], "mode": result.mode})
        return outcome

    async def _one(self, call: Call, idempotency_key: str | None) -> ToolHttpResult | ToolApiUnavailable:
        try:
            return await self.rt.client.request(self.rt.token, call.method, call.path, params=call.params,
                                                json=call.body if call.method == "POST" else None,
                                                idempotency_key=idempotency_key)
        except ToolApiUnavailable as exc:
            return exc

    async def _http(self, spec: ToolSpec, args, tool_call_id: str, started: float,
                    idempotency_key: str | None = None) -> ToolOutcome:
        calls = spec.calls(args, self.rt.customer_number)
        if calls[0].method == "POST" and idempotency_key is None:
            idempotency_key = f"{self.rt.run_key}:{tool_call_id}"[:128]
        results = await asyncio.gather(*[self._one(c, idempotency_key if c.method == "POST" else None)
                                         for c in calls])
        base, base_res = calls[0], results[0]
        attempts = sum(r.attempts for r in results)
        if isinstance(base_res, ToolApiUnavailable):
            outcome = self._error(spec.name, "TOOL_API_UNAVAILABLE", "The service is temporarily unavailable. Do not "
                                  "guess; offer to retry or open a ticket.", retryable=True)
            self._record(tool_call_id, spec.name, spec.category, args.model_dump(exclude_none=True), base.method,
                         base.path, None, outcome, attempts, started)
            return outcome
        if not base_res.ok:
            outcome = ToolOutcome(spec.name, False, _error_body(base_res))
        elif len(calls) == 1:
            outcome = ToolOutcome(spec.name, True, base_res.body)
        else:
            content: dict[str, Any] = {base.section: base_res.body}
            errors = {}
            for call, res in zip(calls[1:], results[1:], strict=True):
                if isinstance(res, ToolApiUnavailable):
                    errors[call.section] = {"error_code": "TOOL_API_UNAVAILABLE", "retryable": True}
                elif not res.ok:
                    errors[call.section] = _error_body(res)
                else:
                    content[call.section] = res.body
            if errors:
                content["errors"] = errors
            outcome = ToolOutcome(spec.name, True, content)
        summary = _summarize(base_res.body)
        if len(calls) > 1:
            summary["sections"] = [c.section for c in calls]
        self._record(tool_call_id, spec.name, spec.category, args.model_dump(exclude_none=True), base.method,
                     base.path, base_res.status_code, outcome, attempts, started, response_summary=summary)
        return outcome

    def _record(self, tool_call_id, name, category, arguments, method, path, status_code, outcome: ToolOutcome,
                attempts, started, *, outcome_label: str | None = None, response_summary: dict | None = None):
        content = outcome.content if isinstance(outcome.content, dict) else {}
        self.rt.recorder.tool_call(
            tool_call_id=tool_call_id, tool_name=name, category=category, arguments=arguments,
            http_method=method, http_path=path, status_code=status_code,
            outcome=outcome_label or ("success" if outcome.ok else "error"),
            error_code=None if outcome.ok else content.get("error_code"),
            retryable=None if outcome.ok else content.get("retryable"), attempts=attempts,
            response_summary=response_summary, duration_ms=int((time.perf_counter() - started) * 1000),
        )


def _error_body(res: ToolHttpResult) -> dict:
    err = (res.body or {}).get("error", {}) if isinstance(res.body, dict) else {}
    return {
        "error_code": err.get("code", f"HTTP_{res.status_code}"),
        "message": err.get("message", "Request failed"),
        "retryable": bool(err.get("retryable", res.status_code >= 500)),
        **({"details": err["details"]} if err.get("details") else {}),
    }


def _summarize(body: Any) -> dict:
    """Small, structural summary of a tool response for the trace store."""
    if isinstance(body, list):
        return {"type": "list", "count": len(body)}
    if not isinstance(body, dict):
        return {"type": type(body).__name__}
    keys = ("order_id", "status", "payment_status", "decision", "eligible", "total", "refund_id", "rma_number",
            "ticket_number", "stock_status", "requires_human_approval", "cancelled", "route")
    summary = {k: body[k] for k in keys if k in body and not isinstance(body[k], (dict, list))}
    if "items" in body and isinstance(body["items"], list):
        summary["item_count"] = len(body["items"])
    if "error" in body:
        summary["error_code"] = body["error"].get("code")
    summary["keys"] = sorted(body)[:15]
    return summary
