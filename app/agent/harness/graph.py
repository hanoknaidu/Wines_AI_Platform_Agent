"""The harness loop: a LangGraph ReAct workflow (AGENT_HARNESS_PLAN §8).

    input_guard -> classify -> route
        route = compliance     (crisis, minors, out-of-state: fixed answer, the model is not called)
              | confirmation   (a gated action awaits yes/no; executed without the model)
              | prepare
    confirmation -> prepare
    prepare: profile preload + history compression (trigger 1) + messages
    agent:   tool-result compaction (trigger 2), then REASON (one model call)
    agent -> tools (ACT, parallel) -> agent (OBSERVE)   ... until an exit
    agent -> respond

One iteration = one model call + the tools it asks for. Exits:
    done             the model answers without tool calls
    iteration_limit  the 10th model call still asks for tools; they are not run
    model_error      the selected model failed after one retry (no silent switch to another model)
    refused          the provider refused
    truncated        the output limit was reached; partial text is not shown
    compliance       fixed response from the compliance node
Every exit except done discards an action proposed in this run (F-1).

Runtime dependencies (model client, tool executor, recorder) travel in
config["configurable"]["deps"], never in graph state, so no credential can leak into it."""
from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langgraph.graph import END, START, StateGraph

from app.agent.harness.context.compaction import compact_tool_results
from app.agent.harness.context.history import build_history
from app.agent.harness.context.tokens import tools_tokens
from app.agent.harness.contract import AgentInput
from app.agent.harness.gateway.base import LLMClient, LLMError, PlannerContext
from app.agent.harness.guardrails import check_input, sanitize_output
from app.agent.harness.intent import classify, is_affirmative, is_negative
from app.agent.harness.prompts import SYSTEM_PROMPT, context_block
from app.agent.harness.scratchpad import Scratchpad
from app.agent.harness.tools.executor import ToolExecutor
from app.agent.harness.tools.registry import tool_definitions
from app.agent.harness.tracing import RunRecorder
from app.core.clock import Clock, to_utc
from app.core.config import Settings

COMPLIANCE_FLAGS = {"compliance.crisis": "crisis", "compliance.underage": "underage",
                    "compliance.out_of_state": "out_of_state"}
LIMIT_MESSAGE = ("I apologize. Something went wrong while I was working on your request, and I have reached my "
                 "maximum of {n} processing steps, so I have stopped here. {outcome} You may rephrase your "
                 "question, or I can open a ticket so that our team can follow up.")
EXIT_MESSAGES = {
    "model_error": "The selected model is unavailable at the moment. Please select another model or try again.",
    "refused": ("I am not able to assist with that request. I can help with orders, deliveries, returns, refunds "
                "and wine recommendations."),
    "truncated": ("I apologize. My answer was cut off before it was complete. Please try again, or ask me to open "
                  "a ticket so that our team can follow up."),
    "cancelled": ("This request was stopped because the conversation was closed before I had finished. Please ask "
                  "again if you still need assistance."),
}


class AgentState(TypedDict, total=False):
    input: AgentInput
    message: str
    flags: list[str]
    intent: str
    confidence: float
    entities: dict
    secondary_intents: list[str]
    pending_action: dict | None
    executed_action: dict | None
    action_declined: bool
    messages: list[BaseMessage]
    iterations: int
    tool_digest: str | None
    history_update: dict | None
    new_compliance_flags: list[str]
    final_text: str | None
    stop_reason: str
    escalation: dict | None


@dataclass
class AgentDeps:
    llm: LLMClient
    executor: ToolExecutor
    recorder: RunRecorder
    scratchpad: Scratchpad
    settings: Settings
    clock: Clock
    cancel: asyncio.Event | None = None  # set when the client disconnects from the stream


def _cancelled(deps: AgentDeps) -> bool:
    return deps.cancel is not None and deps.cancel.is_set()


async def _unless_cancelled(deps: AgentDeps, coro):
    """Awaits a model call, abandoning it if the client disconnects. Returns (result, cancelled).
    Only model calls are raced: they change nothing, so abandoning one is safe."""
    if deps.cancel is None:
        return await coro, False
    task, waiter = asyncio.ensure_future(coro), asyncio.ensure_future(deps.cancel.wait())
    try:
        done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return task.result(), False
        return None, True
    finally:
        for t in (task, waiter):
            if not t.done():
                t.cancel()
                with contextlib.suppress(BaseException):
                    await t


def _deps(config) -> AgentDeps:
    return config["configurable"]["deps"]


def _context(state: AgentState, deps: AgentDeps) -> PlannerContext:
    return PlannerContext(
        customer_number=state["input"].customer_id, intent=state.get("intent", "general.question"),
        confidence=state.get("confidence", 0.0), entities=state.get("entities", {}), flags=state.get("flags", []),
        today=deps.clock.now().strftime("%A, %B %d, %Y"), executed_action=state.get("executed_action"),
        action_declined=state.get("action_declined", False), pending_action=state.get("pending_action"),
    )


# ---------------------------------------------------------------------------- nodes
async def input_guard(state: AgentState, config) -> dict:
    deps = _deps(config)
    inp = state["input"]
    check = check_input(inp.message)
    if check.flags:
        deps.recorder.event("guardrail", "input_check", status="flagged", summary=", ".join(check.flags),
                            payload={"flags": check.flags})
    else:
        deps.recorder.event("guardrail", "input_check", summary="passed")
    return {"message": check.text, "flags": check.flags, "pending_action": inp.pending_action, "iterations": 0,
            "new_compliance_flags": []}


async def classify_node(state: AgentState, config) -> dict:
    deps = _deps(config)
    intent = classify(state["message"])
    if "out_of_state_request" in state.get("flags", []):
        intent.secondary.insert(0, intent.name)
        intent.name, intent.confidence = "compliance.out_of_state", 0.9
    deps.recorder.event("intent_classified", intent.name, summary=f"confidence {intent.confidence:.2f}",
                        payload={"intent": intent.name, "confidence": intent.confidence,
                                 "secondary": intent.secondary, "entities": intent.entities})
    deps.executor.rt.intent = intent.name
    deps.scratchpad.request_name, deps.scratchpad.entities = intent.name, intent.entities
    return {"intent": intent.name, "confidence": intent.confidence, "entities": intent.entities,
            "secondary_intents": intent.secondary}


def route_after_classify(state: AgentState) -> str:
    if state["intent"].startswith("compliance."):
        return "compliance"
    if state.get("pending_action"):
        return "confirmation"
    return "prepare"


async def compliance_node(state: AgentState, config) -> dict:
    deps = _deps(config)
    intent = state["intent"]
    customer = state["input"].customer_id
    escalation = None
    if intent == "compliance.crisis":
        outcome = await deps.executor.execute("create_support_ticket", {
            "category": "compliance", "priority": "P1", "reason_code": "safety_crisis",
            "subject": "Customer may be in crisis",
            "summary": f"Customer {customer} expressed possible self-harm or crisis in chat. "
                       "Safety resources shared. Immediate human follow-up requested.",
            "customer_sentiment": "frustrated",
        }, "compliance:crisis")
        ticket = outcome.content.get("ticket_number") if outcome.ok and isinstance(outcome.content, dict) else None
        escalation = {"ticket_number": ticket, "priority": "P1", "reason_code": "safety_crisis"}
        text = ("I am very sorry that you are going through this, and you do not have to face it alone. In the "
                "United States you can call or text 988 (Suicide and Crisis Lifeline) at any time, and if you are "
                "in immediate danger, please call 911. I have also asked a member of our team to contact you"
                + (f" (reference {ticket})." if ticket else "."))
    elif intent == "compliance.underage":
        text = ("Thank you for letting me know. We can only sell to, and assist with purchases for, customers who "
                "are 21 or older, and that includes gifts and non-alcoholic wine. I am glad to answer general "
                "questions about our store.")
    else:  # out of state
        text = ("We can only deliver or ship to addresses in New Jersey and New York because of state alcohol laws. "
                "If you have a New Jersey or New York address, or would like to pick up in Hoboken or Chelsea, I "
                "would be glad to assist.")
    deps.recorder.event("decision", "compliance_override", summary=intent, payload={"intent": intent})
    return {"final_text": text, "stop_reason": "compliance", "escalation": escalation,
            "new_compliance_flags": [COMPLIANCE_FLAGS[intent]]}


async def confirmation_node(state: AgentState, config) -> dict:
    """Execute a gated action only on explicit confirmation; otherwise discard it."""
    deps = _deps(config)
    pending = state["pending_action"]
    text = state["message"]
    now = deps.clock.now()
    expired = to_utc(_parse(pending.get("expires_at"))) < now if pending.get("expires_at") else False
    explicit = state["input"].confirm_action_id == pending["action_id"]
    if expired:
        decision = "expired"
    elif explicit or is_affirmative(text):
        decision = "confirmed"
    elif is_negative(text):
        decision = "declined"
    else:
        decision = "superseded"
    deps.recorder.event("confirmation_check", pending["tool"], summary=decision,
                        payload={"action_id": pending["action_id"], "decision": decision,
                                 "via": "confirm_action_id" if explicit else "message"})
    update: dict[str, Any] = {"pending_action": None}
    if decision == "confirmed":
        outcome = await deps.executor.execute_confirmed(pending)
        deps.recorder.event("action_executed", pending["tool"], status="ok" if outcome.ok else "error",
                            summary=pending["summary"], payload={"action_id": pending["action_id"], "ok": outcome.ok})
        update["executed_action"] = {"action_id": pending["action_id"], "tool": pending["tool"],
                                     "summary": pending["summary"], "ok": outcome.ok, "result": outcome.content}
        ticket = outcome.content.get("ticket_number") if outcome.ok and isinstance(outcome.content, dict) else None
        if ticket:
            update["escalation"] = {"ticket_number": ticket, "priority": "P2",
                                    "reason_code": outcome.content.get("route_reason") or "refund_over_limit"}
        update["intent"], update["confidence"] = "action.confirmed", 1.0
    elif decision == "declined":
        update["action_declined"] = True
        update["intent"], update["confidence"] = "action.declined", 1.0
    return update


async def prepare_node(state: AgentState, config) -> dict:
    """Build the model-facing conversation: profile preload, compressed history, current turn."""
    deps = _deps(config)
    inp = state["input"]
    s = deps.settings

    profile = await _preload_profile(deps, inp.customer_id)
    entities = dict(state.get("entities", {}))
    if profile.get("state") and "home_state" not in entities:
        entities["home_state"] = profile["state"]

    plan = await build_history(deps.llm, inp.history, turn_limit=s.agent_history_turn_limit,
                               verbatim_turns=s.agent_history_verbatim_turns,
                               summary_max_tokens=s.agent_summary_max_tokens)
    deps.recorder.event("context", "history", status="error" if plan.status == "error" else "ok",
                        summary=plan.decision)
    history_update = None
    if plan.usage is not None:
        deps.scratchpad.summarizer_calls += 1
        deps.recorder.summarizer_usage(plan.usage.input_tokens, plan.usage.output_tokens)
        history_update = {"summary": plan.new_summary, "through_id": plan.new_through_id}
        deps.scratchpad.compression_events.append({"trigger": "history", "detail": plan.decision})

    note = None
    executed = state.get("executed_action")
    if executed:
        note = ("confirmed_action_result: the customer confirmed and the system executed the action. "
                f"tool={executed['tool']} ok={executed['ok']} result="
                + json.dumps(executed["result"], default=str)[:4000]
                + "\nTell the customer the outcome with reference numbers. Do not call the action tool again.")
    elif state.get("action_declined"):
        note = "The customer declined the pending action; it was discarded. Acknowledge and offer further help."
    flags = list(state.get("flags", []))
    flags += [f"conversation:{f}" for f in inp.history.compliance_flags]
    if profile:
        note = "customer_profile: " + ", ".join(f"{k}={v}" for k, v in profile.items()) + (f"\n{note}" if note else "")
    ctx = context_block(customer_number=inp.customer_id, today=deps.clock.now().strftime("%Y-%m-%d"),
                        intent=state["intent"], confidence=state["confidence"], entities=entities, flags=flags,
                        conversation_summary=plan.summary, note=note)
    messages = _merge(plan.messages + [HumanMessage(f"{state['message']}\n\n{ctx}")])
    return {"messages": messages, "iterations": 0, "entities": entities, "history_update": history_update}


async def agent_node(state: AgentState, config) -> dict:
    deps = _deps(config)
    s = deps.settings
    iterations = state.get("iterations", 0)
    messages = list(state["messages"])
    tools = tool_definitions()
    if _cancelled(deps):
        return _exit(deps, "cancelled", messages, iterations, state.get("tool_digest"))

    messages, digest, event = await compact_tool_results(
        deps.llm, messages, inventory_tokens=tools_tokens(tools),
        budget_tokens=int(s.agent_tool_budget_share * s.agent_context_budget_tokens),
        previous_digest=state.get("tool_digest"), summary_max_tokens=s.agent_summary_max_tokens)
    if event is not None:
        detail = (f"tool tokens {event.tokens_before} > {int(s.agent_tool_budget_share * 100)}% of "
                  f"{s.agent_context_budget_tokens}: {event.results_compacted} older results stubbed, digest from "
                  f"{event.digest_source}; now {event.tokens_after}")
        deps.recorder.event("context", "tool_results_compacted", summary=detail)
        deps.scratchpad.compression_events.append({"trigger": "tool_results", "detail": detail})
        if event.usage is not None:
            deps.scratchpad.summarizer_calls += 1
            deps.recorder.summarizer_usage(event.usage.input_tokens, event.usage.output_tokens)

    try:
        turn, cancelled = await _unless_cancelled(
            deps, deps.llm.complete(SYSTEM_PROMPT, messages, tools, _context(state, deps)))
    except LLMError as exc:
        deps.recorder.event("error", "llm_call", status="error", summary=str(exc),
                            payload={"retryable": exc.retryable, "provider": deps.llm.provider})
        return _exit(deps, "model_error", messages, iterations, digest)
    if cancelled:
        deps.recorder.event("decision", "cancelled", status="error",
                            summary="client disconnected during the model call; the call was abandoned")
        return _exit(deps, "cancelled", messages, iterations, digest)
    iterations += 1
    deps.recorder.llm_usage(turn.model, turn.input_tokens, turn.output_tokens)
    deps.recorder.event("llm_call", f"iteration_{iterations}", summary=f"stop_reason={turn.stop_reason}",
                        payload={"model": turn.model, "stop_reason": turn.stop_reason,
                                 "tools_selected": [c.name for c in turn.tool_calls],
                                 "input_tokens": turn.input_tokens, "output_tokens": turn.output_tokens})
    messages.append(turn.message)
    if turn.tool_calls:
        if iterations >= s.agent_max_iterations:
            deps.recorder.event("decision", "iteration_limit", status="error",
                                summary=f"model call {iterations} still asked for tools; they were not run")
            return _exit(deps, "iteration_limit", messages, iterations, digest)
        deps.recorder.event("decision", "tool_selection", summary=turn.tool_selection_note,
                            payload={"tools": [{"name": c.name, "args": c.input} for c in turn.tool_calls]})
        return {"messages": messages, "iterations": iterations, "tool_digest": digest, "stop_reason": "tool_use"}
    if turn.stop_reason == "refusal":
        return _exit(deps, "refused", messages, iterations, digest)
    if turn.stop_reason == "max_tokens":
        return _exit(deps, "truncated", messages, iterations, digest)
    text = turn.text.strip() or ("I apologize; I could not put an answer together. Would you like me to open a "
                                 "ticket so that our team can follow up?")
    return {"messages": messages, "iterations": iterations, "tool_digest": digest, "final_text": text,
            "stop_reason": "done"}


def _exit(deps: AgentDeps, reason: str, messages, iterations: int, digest) -> dict:
    if deps.executor.rt.pending_action is not None:  # F-1: the customer has not seen it explained
        deps.recorder.event("decision", "discard_proposed_action", status="error",
                            summary=f"{reason}: discarded {deps.executor.rt.pending_action['summary']}")
        deps.executor.rt.pending_action = None
        deps.scratchpad.proposed_action = None
    if reason == "iteration_limit":
        text = LIMIT_MESSAGE.format(n=deps.settings.agent_max_iterations, outcome=deps.scratchpad.outcome_sentence())
    else:
        text = EXIT_MESSAGES[reason]
    return {"messages": messages, "iterations": iterations, "tool_digest": digest, "final_text": text,
            "stop_reason": reason}


def route_after_agent(state: AgentState) -> str:
    return "respond" if state.get("final_text") else "tools"


async def tools_node(state: AgentState, config) -> dict:
    deps = _deps(config)
    messages = list(state["messages"])
    calls = messages[-1].tool_calls
    if _cancelled(deps):  # the agent node exits next; nothing new is started
        return {}
    outcomes = await asyncio.gather(*[deps.executor.execute(c["name"], dict(c.get("args") or {}), c["id"])
                                      for c in calls])
    for c, o in zip(calls, outcomes, strict=True):
        messages.append(ToolMessage(o.as_text(), tool_call_id=c["id"], name=c["name"],
                                    status="success" if o.ok else "error"))
    update: dict[str, Any] = {"messages": messages}
    for o in outcomes:
        if o.ok and o.name == "create_support_ticket" and isinstance(o.content, dict) and o.content.get(
                "ticket_number"):
            update["escalation"] = {"ticket_number": o.content.get("ticket_number"),
                                    "priority": o.content.get("priority"), "reason_code": o.content.get("reason_code")}
    return update


async def respond_node(state: AgentState, config) -> dict:
    deps = _deps(config)
    text = sanitize_output(state.get("final_text") or "")
    if "payment_data_shared" in state.get("flags", []):
        text = ("For your security, please do not share card numbers in chat; I have removed it from our "
                "conversation. ") + text
    stop = state.get("stop_reason") or "done"
    deps.scratchpad.exit = {"stop_reason": stop, "iterations": state.get("iterations", 0)}
    deps.recorder.event("response_generated", "final_answer", summary=f"{stop}: {text[:120]}",
                        payload={"length": len(text), "stop_reason": stop,
                                 "pending_action": bool(deps.executor.rt.pending_action)})
    return {"final_text": text}


# ---------------------------------------------------------------------------- helpers
def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _merge(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Start with a customer message and never put two messages of the same role in a row."""
    out: list[BaseMessage] = []
    for m in messages:
        if not out and not isinstance(m, HumanMessage):
            continue
        if out and type(out[-1]) is type(m) and isinstance(m, (HumanMessage, AIMessage)):
            out[-1] = type(m)(f"{out[-1].content}\n\n{m.content}")
        else:
            out.append(m)
    return out


async def _preload_profile(deps: AgentDeps, customer: str) -> dict:
    """First name and home store go in the context block, so no tool call is spent on them (T6)."""
    rt = deps.executor.rt
    try:
        res = await rt.client.request(rt.token, "GET", f"/customers/{customer}")
    except Exception:  # noqa: BLE001 - the profile is a convenience, never a reason to fail
        return {}
    if not res.ok or not isinstance(res.body, dict):
        return {}
    b, store = res.body, res.body.get("home_store") or {}
    return {k: v for k, v in {"first_name": b.get("first_name"), "home_store": store.get("store_code"),
                              "state": store.get("state_code"),
                              "age_verification": b.get("age_verification_status")}.items() if v}


def build_graph():
    g = StateGraph(AgentState)
    g.add_node("input_guard", input_guard)
    g.add_node("classify", classify_node)
    g.add_node("compliance", compliance_node)
    g.add_node("confirmation", confirmation_node)
    g.add_node("prepare", prepare_node)
    g.add_node("agent", agent_node)
    g.add_node("tools", tools_node)
    g.add_node("respond", respond_node)
    g.add_edge(START, "input_guard")
    g.add_edge("input_guard", "classify")
    g.add_conditional_edges("classify", route_after_classify,
                            {"compliance": "compliance", "confirmation": "confirmation", "prepare": "prepare"})
    g.add_edge("confirmation", "prepare")
    g.add_edge("prepare", "agent")
    g.add_conditional_edges("agent", route_after_agent, {"tools": "tools", "respond": "respond"})
    g.add_edge("tools", "agent")
    g.add_edge("compliance", "respond")
    g.add_edge("respond", END)
    return g.compile()


GRAPH = build_graph()
