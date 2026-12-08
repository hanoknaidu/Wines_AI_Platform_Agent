"""Agent orchestration service (Category 2 business logic).

chat(): validate caller -> load/create session -> open run -> mint delegated
agent token -> run the LangGraph workflow -> persist messages, trace, pending
action -> respond. Owns only agent_* tables.

Sessions are the frontend's conversations: list, create, read and delete them
here too (delete is soft, so run traces and audit stay intact)."""
from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.harness import decision_log
from app.agent.harness.context.history import HistoryInput, StoredMessage
from app.agent.harness.contract import AgentInput
from app.agent.harness.gateway import catalog
from app.agent.harness.gateway.base import LLMClient
from app.agent.harness.gateway.catalog import ModelSpec
from app.agent.harness.graph import GRAPH, AgentDeps
from app.agent.harness.rag.retriever import Retriever
from app.agent.harness.scratchpad import Scratchpad
from app.agent.harness.tools.client import ToolApiClient
from app.agent.harness.tools.executor import ToolExecutor, ToolRuntime
from app.agent.harness.tracing import RunRecorder
from app.core.clock import Clock
from app.core.config import Settings
from app.core.errors import BusinessRuleError, NotFoundError, PermissionDeniedError, RateLimitedError
from app.core.masking import redact_text
from app.core.request_context import get_request_id
from app.core.security import Principal, TokenService
from app.models import AgentMessage, AgentRun, AgentSession
from app.repositories.agent_repo import AgentRepository
from app.schemas.agent import (
    AssistantMeta,
    ChatRequest,
    ChatResponse,
    EscalationOut,
    HealthCheck,
    HealthOut,
    IntentOut,
    KbSource,
    MessageOut,
    ModelOut,
    ModelsOut,
    PendingActionOut,
    RunEventOut,
    RunOut,
    RunTrace,
    SessionCreate,
    SessionOut,
    ToolCallOut,
)
from app.schemas.common import Page, PageParams

log = structlog.get_logger(__name__)

# Live observer for one chat run (the SSE stream): (event, data). Must not block.
ChatObserver = Callable[[str, dict], None]


@dataclass
class AgentService:
    settings: Settings
    clock: Clock
    session_factory: async_sessionmaker[AsyncSession]
    tokens: TokenService
    kb: Retriever
    tool_client: ToolApiClient
    llm_factory: Callable[[ModelSpec], LLMClient]

    # ------------------------------------------------------------------ chat
    def check_chat_allowed(self, principal: Principal, req: ChatRequest) -> ModelSpec:
        if principal.role == "agent":
            raise PermissionDeniedError("Agent tokens cannot start agent runs", code="FORBIDDEN_ROLE")
        if not principal.can_access_customer(req.customer_id):
            raise PermissionDeniedError("customer_id does not match the signed-in customer",
                                        code="CUSTOMER_MISMATCH")
        spec = catalog.resolve(self.settings, req.model)
        if spec is None:
            raise BusinessRuleError(
                f"Model {req.model!r} is not available" if req.model else "No model is configured",
                code="MODEL_NOT_SUPPORTED",
                details={"available": [m.id for m in catalog.available_models(self.settings)]})
        return spec

    async def _check_daily_limit(self, repo: AgentRepository, customer: str) -> None:
        limit = self.settings.agent_daily_messages_per_customer
        if limit <= 0:
            return
        since = self.clock.now().replace(hour=0, minute=0, second=0, microsecond=0)
        if await repo.count_runs_since(customer, since) >= limit:
            raise RateLimitedError("The daily message limit for this account has been reached",
                                   code="DAILY_LIMIT_REACHED")

    async def preflight(self, principal: Principal, req: ChatRequest) -> None:
        """Every rejection chat() would raise before the run starts, without
        writing anything. The streaming endpoint calls it first so these errors
        keep their JSON status codes instead of arriving inside the stream."""
        self.check_chat_allowed(principal, req)
        async with self.session_factory() as db:
            repo = AgentRepository(db)
            session = await repo.get_session(req.session_id)
            if session is not None:
                _check_session_usable(session, req.customer_id)
            await self._check_daily_limit(repo, req.customer_id)

    async def chat(self, principal: Principal, req: ChatRequest, *,
                   observer: ChatObserver | None = None, cancel: asyncio.Event | None = None) -> ChatResponse:
        spec = self.check_chat_allowed(principal, req)
        now = self.clock.now()
        async with self.session_factory() as db:
            repo = AgentRepository(db)
            await self._check_daily_limit(repo, req.customer_id)
            session = await repo.get_session(req.session_id, for_update=True)
            if session is None:
                session = AgentSession(session_key=req.session_id, customer_number=req.customer_id,
                                       channel=req.channel, status="active", created_at=now, last_activity_at=now)
                db.add(session)
                await db.flush()
            else:
                _check_session_usable(session, req.customer_id)
            if not session.title:
                session.title = title_from_message(redact_text(req.message) or "")
            # History comes from the database, never from the client (AGENT_HARNESS_PLAN §3).
            stored = await repo.messages_after(session.id, session.summary_through_message_id,
                                               self.settings.agent_history_turns * 2)
            history = HistoryInput(
                messages=[StoredMessage(m.role, m.content, m.id) for m in stored],
                summary=session.history_summary, summary_through_id=session.summary_through_message_id,
                prior_turns=session.message_count // 2, compliance_flags=list(session.compliance_flags or []),
            )
            run = AgentRun(
                run_key=f"run_{uuid.uuid4().hex}", session_id=session.id, customer_number=req.customer_id,
                status="running", question=redact_text(req.message) or "", llm_provider=spec.provider,
                model=spec.id, request_id=get_request_id(), started_at=now,
            )
            db.add(run)
            await db.flush()
            db.add(AgentMessage(session_id=session.id, run_id=run.id, role="user",
                                content=redact_text(req.message) or "",
                                metadata_={"confirm_action_id": req.confirm_action_id} if req.confirm_action_id
                                else None,
                                created_at=now))
            pending = session.pending_action
            await db.commit()  # the run is visible as "running" while the graph executes
            if observer:
                observer("run_started", {"session_id": req.session_id, "run_id": run.run_key})

            llm: LLMClient = self.llm_factory(spec)
            pad = Scratchpad(run.run_key, model=spec.id)
            recorder = RunRecorder(run.run_key, self.clock, listener=_progress_listener(observer), scratchpad=pad)
            recorder.event("run_started", "chat", summary=f"session {req.session_id}, model {spec.id}",
                           payload={"channel": req.channel, "history_messages": len(stored),
                                    "prior_turns": history.prior_turns, "pending_action": bool(pending),
                                    "model": spec.id, "llm_provider": spec.provider})
            runtime = ToolRuntime(
                customer_number=req.customer_id, session_key=req.session_id, run_key=run.run_key,
                token=self.tokens.issue_agent_token(req.customer_id, req.session_id, run.run_key),
                client=self.tool_client, kb=self.kb, recorder=recorder, scratchpad=pad,
                kb_top_k=self.settings.kb_top_k,
            )
            deps = AgentDeps(llm=llm, executor=ToolExecutor(runtime), recorder=recorder, scratchpad=pad,
                             settings=self.settings, clock=self.clock, cancel=cancel)
            agent_input = AgentInput(message=req.message, conversation_id=req.session_id, model=spec.id,
                                     customer_id=req.customer_id, confirm_action_id=req.confirm_action_id,
                                     pending_action=pending, history=history)
            status, error_code, error_message, final = "completed", None, None, {}
            try:
                final = await asyncio.wait_for(
                    GRAPH.ainvoke({"input": agent_input}, config={"configurable": {"deps": deps}}),
                    timeout=self.settings.agent_run_timeout_s)
                answer = final.get("final_text") or ""
                stop_reason = final.get("stop_reason") or "done"
                if stop_reason == "cancelled":  # the customer closed the stream before the answer
                    status = "cancelled"
            except TimeoutError:
                status, error_code, error_message = "failed", "AGENT_TIMEOUT", "The agent run timed out"
                stop_reason = "timeout"
                answer = "I apologize; that took too long on my side. Please try again in a moment."
            except Exception as exc:  # never leak internals to the customer
                log.exception("agent_run_failed", run_id=run.run_key)
                status, error_code, error_message = "failed", "AGENT_ERROR", type(exc).__name__
                stop_reason = "error"
                answer = ("I apologize; something went wrong on my side and I could not complete that. Please try "
                          "again, or ask me to connect you with our team.")
            if status == "failed":
                recorder.event("error", "run", status="error", summary=error_code,
                               payload={"error_type": error_message})
                if runtime.pending_action is not None:  # F-1: never carry an unexplained proposal forward
                    recorder.event("decision", "discard_proposed_action", status="error",
                                   summary=f"{stop_reason}: discarded {runtime.pending_action['summary']}")
                    runtime.pending_action = None
            pad.exit = {**pad.exit, "status": status, "stop_reason": stop_reason}

            # Pending action carried to the next turn: newly gated one, or none.
            new_pending = runtime.pending_action
            session.pending_action = new_pending
            update = final.get("history_update")
            if update and update.get("summary"):
                session.history_summary = update["summary"]
                session.summary_through_message_id = update["through_id"]
            flags = sorted(set(session.compliance_flags or []) | set(final.get("new_compliance_flags") or []))
            session.compliance_flags = flags or None
            completed_at = self.clock.now()
            recorder.event("run_completed", status, status="ok" if status != "failed" else "error",
                           summary=f"{stop_reason}; {len(recorder.tool_calls)} tool calls",
                           duration_ms=recorder.elapsed_ms)
            run.status, run.error_code, run.error_message = status, error_code, error_message
            run.final_response = answer
            run.intent, run.intent_confidence = final.get("intent"), final.get("confidence")
            run.model = recorder.model or spec.id
            run.llm_calls, run.tool_call_count = recorder.llm_calls, len(recorder.tool_calls)
            run.kb_retrieval_count = recorder.kb_retrievals
            run.input_tokens, run.output_tokens = recorder.input_tokens, recorder.output_tokens
            run.completed_at, run.duration_ms = completed_at, recorder.elapsed_ms
            escalation = final.get("escalation")
            response = ChatResponse(
                session_id=req.session_id, run_id=run.run_key, status=status, message=answer,
                intent=IntentOut(name=final["intent"], confidence=final["confidence"]) if final.get("intent")
                else None,
                tools_used=recorder.tools_used,
                kb_sources=[KbSource(**s) for s in recorder.kb_sources[:6]],
                pending_action=_pending_out(new_pending),
                requires_confirmation=new_pending is not None,
                executed_action=_executed_out(final.get("executed_action")),
                escalation=EscalationOut(**escalation) if escalation else None,
                llm_provider=spec.provider, model=run.model, stop_reason=stop_reason,
                duration_ms=recorder.elapsed_ms,
            )
            db.add(AgentMessage(session_id=session.id, run_id=run.id, role="assistant", content=answer,
                                metadata_={"intent": run.intent, "tools": recorder.tools_used,
                                           "model": run.model,
                                           "pending_action_id": new_pending["action_id"] if new_pending else None,
                                           "response": response.model_dump(
                                               mode="json", exclude={"session_id", "message"})},
                                created_at=completed_at))
            if escalation and escalation.get("ticket_number"):
                session.last_ticket_number = escalation["ticket_number"]
            session.message_count += 2
            session.run_count += 1
            session.last_activity_at = completed_at
            events, calls = recorder.to_rows(run.id)
            repo.add_events(events, calls)
            await db.commit()
        await self._write_decision_log(pad, run, req, recorder)
        return response

    async def _write_decision_log(self, pad: Scratchpad, run: AgentRun, req: ChatRequest,
                                  recorder: RunRecorder) -> None:
        path = self.settings.agent_decision_log_path
        if path is None:
            return
        entry = decision_log.render(
            pad, when=run.started_at, session_key=req.session_id, customer=req.customer_id, question=req.message,
            meta={"max_iterations": self.settings.agent_max_iterations, "llm_calls": recorder.llm_calls,
                  "tool_calls": len(recorder.tool_calls), "input_tokens": recorder.input_tokens,
                  "output_tokens": recorder.output_tokens, "duration_ms": recorder.elapsed_ms})
        try:
            await asyncio.to_thread(decision_log.append, path, entry)
        except OSError:
            log.warning("decision_log_write_failed", run_id=run.run_key, path=str(path))

    def list_models(self) -> ModelsOut:
        default = catalog.default_model(self.settings)
        return ModelsOut(
            default_model=default.id if default else None,
            models=[ModelOut(id=m.id, label=m.label, provider=m.provider, context_window=m.context_window,
                             default=default is not None and m.id == default.id)
                    for m in catalog.available_models(self.settings)])

    # ------------------------------------------------------------------ observability
    async def _owned_session(self, repo: AgentRepository, principal: Principal, session_key: str, *,
                             for_update: bool = False) -> AgentSession:
        session = await repo.get_session(session_key, for_update=for_update)
        if (session is None or session.deleted_at is not None
                or not principal.can_access_customer(session.customer_number)):
            raise NotFoundError("Session not found", code="SESSION_NOT_FOUND")
        return session

    def _customer_for(self, principal: Principal, customer_id: str | None) -> str:
        """Whose sessions a request is about: the signed-in customer, or the one a staff user names."""
        if principal.role == "agent":
            raise PermissionDeniedError("Agent tokens cannot manage chat sessions", code="FORBIDDEN_ROLE")
        if principal.is_staff:
            if not customer_id:
                raise BusinessRuleError("customer_id is required for staff", code="CUSTOMER_ID_REQUIRED")
            return customer_id
        if customer_id and customer_id != principal.customer_number:
            raise PermissionDeniedError("customer_id does not match the signed-in customer",
                                        code="CUSTOMER_MISMATCH")
        return principal.customer_number or principal.subject

    async def get_session(self, principal: Principal, session_key: str) -> SessionOut:
        async with self.session_factory() as db:
            return _session_out(await self._owned_session(AgentRepository(db), principal, session_key))

    async def list_sessions(self, principal: Principal, customer_id: str | None, page: PageParams) -> Page[SessionOut]:
        customer = self._customer_for(principal, customer_id)
        async with self.session_factory() as db:
            sessions, total = await AgentRepository(db).list_sessions(customer, page.offset, page.page_size)
            items = [_session_out(s) for s in sessions]
            return Page(items=items, page=page.page, page_size=page.page_size, total=total,
                        has_more=page.offset + len(items) < total)

    async def create_session(self, principal: Principal, body: SessionCreate) -> tuple[SessionOut, bool]:
        """Returns (session, created). Creating an ID the caller already owns is an
        idempotent replay; an ID owned by someone else, or deleted, is a 404."""
        customer = self._customer_for(principal, body.customer_id)
        now = self.clock.now()
        async with self.session_factory() as db:
            repo = AgentRepository(db)
            key = body.session_id or f"conv_{uuid.uuid4().hex}"
            existing = await repo.get_session(key)
            if existing is not None:
                if existing.deleted_at is not None or existing.customer_number != customer:
                    raise NotFoundError("Session not found", code="SESSION_NOT_FOUND")
                return _session_out(existing), False
            session = AgentSession(
                session_key=key, customer_number=customer, channel=body.channel, status="active",
                title=_clean_title(body.title), created_at=now, last_activity_at=now,
            )
            db.add(session)
            await db.commit()
            return _session_out(session), True

    async def delete_session(self, principal: Principal, session_key: str) -> None:
        async with self.session_factory() as db:
            session = await self._owned_session(AgentRepository(db), principal, session_key, for_update=True)
            session.deleted_at = self.clock.now()
            session.pending_action = None  # a deleted conversation can't confirm anything
            await db.commit()

    async def delete_all_sessions(self, principal: Principal, customer_id: str | None) -> int:
        customer = self._customer_for(principal, customer_id)
        async with self.session_factory() as db:
            count = await AgentRepository(db).soft_delete_sessions(customer, self.clock.now())
            await db.commit()
            return count

    async def list_messages(self, principal: Principal, session_key: str, page: PageParams) -> Page[MessageOut]:
        async with self.session_factory() as db:
            repo = AgentRepository(db)
            s = await self._owned_session(repo, principal, session_key)
            messages, total = await repo.list_messages(s.id, page.offset, page.page_size)
            runs = await repo.runs_by_id({m.run_id for m in messages if m.run_id})
            items = [_message_out(m, runs.get(m.run_id)) for m in messages]
            return Page(items=items, page=page.page, page_size=page.page_size, total=total,
                        has_more=page.offset + len(items) < total)

    async def list_traces(self, principal: Principal, session_key: str, page: PageParams) -> Page[RunTrace]:
        async with self.session_factory() as db:
            repo = AgentRepository(db)
            s = await self._owned_session(repo, principal, session_key)
            runs, total = await repo.list_runs(s.id, page.offset, page.page_size)
            items = [_trace(r, s.session_key) for r in runs]
            return Page(items=items, page=page.page, page_size=page.page_size, total=total,
                        has_more=page.offset + len(items) < total)

    async def _owned_run(self, db: AsyncSession, principal: Principal, run_key: str) -> tuple[AgentRun, str]:
        repo = AgentRepository(db)
        run = await repo.get_run(run_key, with_children=True)
        if run is None or not principal.can_access_customer(run.customer_number):
            raise NotFoundError("Run not found", code="RUN_NOT_FOUND")
        return run, await repo.session_key_for(run.session_id)

    async def get_run(self, principal: Principal, run_key: str) -> RunOut:
        async with self.session_factory() as db:
            run, session_key = await self._owned_run(db, principal, run_key)
            return _run_out(run, session_key)

    async def run_steps(self, principal: Principal, run_key: str) -> list[RunEventOut]:
        async with self.session_factory() as db:
            run, _ = await self._owned_run(db, principal, run_key)
            return [RunEventOut.model_validate(e) for e in run.events]

    async def run_tools(self, principal: Principal, run_key: str) -> list[ToolCallOut]:
        async with self.session_factory() as db:
            run, _ = await self._owned_run(db, principal, run_key)
            return [ToolCallOut.model_validate(c) for c in run.tool_calls]

    async def health(self) -> HealthOut:
        checks: list[HealthCheck] = []
        try:
            async with self.session_factory() as db:
                await asyncio.wait_for(db.execute(text("SELECT 1")), timeout=3)
            checks.append(HealthCheck(name="database", status="ok"))
        except Exception as exc:
            checks.append(HealthCheck(name="database", status="down", detail={"error": type(exc).__name__}))
        kb = self.kb.stats()
        checks.append(HealthCheck(name="knowledge_base", status="ok" if kb["chunks"] else "down", detail=kb))
        offered = catalog.available_models(self.settings)
        real = [m.id for m in offered if m.provider != "rule_based"]
        checks.append(HealthCheck(
            name="llm", status="ok" if real else ("degraded" if offered else "down"),
            detail={"models": [m.id for m in offered],
                    "note": None if real else "No provider key configured: only the offline planner is offered"},
        ))
        tool_ok = await self.tool_client.health()
        breaker = self.tool_client.breaker.snapshot()
        checks.append(HealthCheck(name="tool_api", status="ok" if tool_ok and breaker["state"] == "closed"
                                  else "degraded" if tool_ok else "down", detail={"circuit_breaker": breaker}))
        worst = "down" if any(c.status == "down" for c in checks) else (
            "degraded" if any(c.status == "degraded" for c in checks) else "ok")
        return HealthOut(status=worst, checks=checks, checked_at=self.clock.now())


def _check_session_usable(session: AgentSession, customer_id: str) -> None:
    if session.customer_number != customer_id or session.deleted_at is not None:
        raise NotFoundError("Session not found", code="SESSION_NOT_FOUND")
    if session.status != "active":
        raise BusinessRuleError("This chat session is closed; start a new session", code="SESSION_CLOSED")


# Progress the stream may show: which tool or KB lookup the run is on. Names only.
_PROGRESS_EVENTS = {"tool_call", "kb_retrieval", "action_executed"}


def _progress_listener(observer: ChatObserver | None):
    if observer is None:
        return None

    def _listen(event_type: str, name: str | None) -> None:
        if event_type in _PROGRESS_EVENTS:
            observer("progress", {"step": event_type, "name": name})

    return _listen


_TITLE_MAX = 48
_GREETING = re.compile(r"^(hi|hello|hey|good (morning|afternoon|evening))[\s,!.]+", re.IGNORECASE)


def title_from_message(message: str) -> str:
    """Conversation title from the first question. Same rules as the frontend's
    titleFromMessage: drop a greeting and trailing punctuation, cut at a word."""
    text = re.sub(r"\s+", " ", message).strip()
    without_greeting = _GREETING.sub("", text).strip()
    if without_greeting:
        text = without_greeting
    text = re.sub(r"[\s?!.,;:]+$", "", text)
    if not text:
        return "New conversation"
    if len(text) > _TITLE_MAX:
        cut = text[: _TITLE_MAX + 1]
        space = cut.rfind(" ")
        text = (cut[:space] if space > _TITLE_MAX // 2 else cut[:_TITLE_MAX]).rstrip(" ,;:") + "…"
    return text[0].upper() + text[1:]


def _clean_title(title: str | None) -> str | None:
    if not title or not title.strip():
        return None
    return (redact_text(re.sub(r"\s+", " ", title).strip()) or "")[:120] or None


def _session_out(s: AgentSession) -> SessionOut:
    return SessionOut(
        session_id=s.session_key, customer_id=s.customer_number, title=s.title, channel=s.channel,
        status=s.status, message_count=s.message_count, run_count=s.run_count,
        pending_action=_pending_out(s.pending_action), last_ticket_number=s.last_ticket_number,
        created_at=s.created_at, last_activity_at=s.last_activity_at,
    )


def _message_out(m: AgentMessage, run: AgentRun | None) -> MessageOut:
    meta_raw = m.metadata_ or {}
    meta = None
    if m.role == "assistant":
        stored = meta_raw.get("response")
        if isinstance(stored, dict):
            meta = AssistantMeta.model_validate(stored)
        elif run is not None:  # rows written before the response was stored: rebuild what the run has
            meta = AssistantMeta(
                run_id=run.run_key, status="failed" if run.status == "failed" else "completed",
                intent=IntentOut(name=run.intent, confidence=run.intent_confidence or 0.0) if run.intent else None,
                tools_used=list(meta_raw.get("tools") or []), kb_sources=[], pending_action=None,
                requires_confirmation=False, executed_action=None, escalation=None,
                llm_provider=run.llm_provider, duration_ms=run.duration_ms or 0,
            )
    return MessageOut(
        message_id=f"msg_{m.id}", role=m.role, content=m.content, run_id=run.run_key if run else None,
        created_at=m.created_at, confirm_action_id=meta_raw.get("confirm_action_id") if m.role == "user" else None,
        meta=meta,
    )


def _pending_out(p: dict | None) -> PendingActionOut | None:
    if not p:
        return None
    return PendingActionOut(action_id=p["action_id"], tool=p["tool"], summary=p["summary"], expires_at=p["expires_at"])


def _executed_out(e: dict | None) -> dict | None:
    if not e:
        return None
    result = e.get("result") if isinstance(e.get("result"), dict) else {}
    refs = {k: result.get(k) for k in ("order_id", "ticket_number", "status", "route") if result.get(k)}
    refund = result.get("refund") if isinstance(result.get("refund"), dict) else {}
    refund = refund.get("refund") if isinstance(refund.get("refund"), dict) else refund  # claim: nested result
    if refund:
        refs["refund_id"], refs["amount"] = refund.get("refund_id"), refund.get("amount")
    rma = result.get("rma") if isinstance(result.get("rma"), dict) else {}
    rma = rma.get("rma") if isinstance(rma.get("rma"), dict) else rma  # claim: ReturnCreated wraps the RMA
    upload = result.get("evidence_upload") if isinstance(result.get("evidence_upload"), dict) else {}
    if rma.get("rma_number") or upload.get("rma_number"):
        refs["rma_number"] = rma.get("rma_number") or upload.get("rma_number")
    return {"action_id": e["action_id"], "tool": e["tool"], "ok": e["ok"], "references": refs}


def _run_out(r: AgentRun, session_key: str) -> RunOut:
    return RunOut(
        run_id=r.run_key, session_id=session_key, customer_id=r.customer_number, status=r.status,
        question=r.question, final_response=r.final_response, intent=r.intent, intent_confidence=r.intent_confidence,
        llm_provider=r.llm_provider, model=r.model, llm_calls=r.llm_calls, tool_call_count=r.tool_call_count,
        kb_retrieval_count=r.kb_retrieval_count, input_tokens=r.input_tokens, output_tokens=r.output_tokens,
        request_id=r.request_id, error_code=r.error_code, error_message=r.error_message, started_at=r.started_at,
        completed_at=r.completed_at, duration_ms=r.duration_ms,
    )


def _trace(r: AgentRun, session_key: str) -> RunTrace:
    return RunTrace(**_run_out(r, session_key).model_dump(),
                    steps=[RunEventOut.model_validate(e) for e in r.events],
                    tool_calls=[ToolCallOut.model_validate(c) for c in r.tool_calls])
