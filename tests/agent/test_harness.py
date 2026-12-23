"""Harness tests (AGENT_HARNESS_PLAN): prompt budget, model catalog and limits, ReAct exits,
history compression, tool-result compaction, one-action and one-ticket rules, the decision
log, the LangChain adapter and the hybrid retriever."""
from __future__ import annotations

import json
import threading
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from sqlalchemy import func, select

from app.agent.harness import decision_log
from app.agent.harness.context import compaction
from app.agent.harness.context.history import HistoryInput, StoredMessage, build_history
from app.agent.harness.context.tokens import estimate
from app.agent.harness.gateway import catalog, langchain_llm
from app.agent.harness.gateway.base import AssistantTurn, LLMError, Summary, ToolCall
from app.agent.harness.gateway.langchain_llm import LangChainLLM
from app.agent.harness.prompts import SYSTEM_PROMPT
from app.agent.harness.rag import retriever as retriever_mod
from app.agent.harness.rag.knowledge_base import KnowledgeBase
from app.agent.harness.rag.retriever import HybridRetriever
from app.agent.harness.rag.vector_store import VectorHit
from app.schemas.agent import ChatRequest
from app.agent.harness.scratchpad import Scratchpad
from app.agent.harness.tools.registry import tool_definitions
from app.models import SupportTicket
from tests.conftest import make_settings

API = "/api/v1"
ROOT = Path(__file__).resolve().parents[2]


async def chat(client, auth, customer: str, message: str, session: str = "S-HARNESS", status: int = 200, **extra):
    r = await client.post(f"{API}/agent/chat", headers=auth(customer),
                          json={"customer_id": customer, "session_id": session, "message": message, **extra})
    assert r.status_code == status, r.text
    return r.json()


def _ai_calls(*calls: ToolCall) -> AIMessage:
    return AIMessage("", tool_calls=[{"id": c.id, "name": c.name, "args": c.input} for c in calls])


class FakeSummarizer:
    """Records summarize() calls; answers with a fixed summary or fails."""

    provider, model = "anthropic", "fake"

    def __init__(self, text: str = "- summary", fail: bool = False):
        self.text, self.fail, self.calls = text, fail, []

    async def summarize(self, instructions, content, max_tokens):
        self.calls.append(content)
        if self.fail:
            raise LLMError("down")
        return Summary(self.text, self.model, 50, 20)


# ---------------------------------------------------------------- prompt and catalog
def test_system_prompt_is_under_half_a_percent_of_the_smallest_window():
    budget = 0.005 * catalog.smallest_window(make_settings())
    assert estimate(SYSTEM_PROMPT) < budget


def test_catalog_offers_only_configured_providers_and_no_offline_model_in_production():
    offline_only = make_settings()
    assert [m.id for m in catalog.available_models(offline_only)] == [catalog.OFFLINE_MODEL]
    keyed = make_settings(anthropic_api_key="sk-test")
    assert catalog.default_model(keyed).id == "claude-sonnet-5-5"
    assert catalog.resolve(keyed, "gpt-6.2-sol") is None  # approved but its provider has no key
    assert catalog.resolve(keyed, "claude-opus-5-5") is None  # not on the approved list
    prod = make_settings(environment="production", anthropic_api_key="sk-test")
    assert catalog.OFFLINE_MODEL not in [m.id for m in catalog.available_models(prod)]


def test_local_ollama_models_are_offered_and_built_without_a_key():
    s = make_settings(ollama_chat_models="qwen3:8b, llama3.1:8b", ollama_base_url="http://ollama:11434")
    offered = [(m.id, m.provider) for m in catalog.available_models(s)]
    assert offered == [("qwen3:8b", "ollama"), ("llama3.1:8b", "ollama"), (catalog.OFFLINE_MODEL, "rule_based")]
    assert catalog.default_model(s).id == catalog.OFFLINE_MODEL  # a local model is the default only when named
    assert catalog.default_model(make_settings(ollama_chat_models="qwen3:8b", agent_default_model="qwen3:8b")
                                 ).id == "qwen3:8b"
    with pytest.raises(ValueError):
        make_settings(ollama_chat_models="x" * 61)
    chat_model = langchain_llm._build(catalog.resolve(s, "llama3.1:8b"), s)
    assert type(chat_model).__name__ == "ChatOllama"
    assert (chat_model.model, chat_model.base_url, chat_model.num_predict) == (
        "llama3.1:8b", "http://ollama:11434", s.ollama_max_tokens)
    assert langchain_llm._stop_reason(AIMessage("cut", response_metadata={"done_reason": "length"})) == "max_tokens"
    # The chat picker sends a local model's tag as ChatRequest.model, so the schema must accept it.
    assert ChatRequest(customer_id="C-100005", session_id="SESSION1001", message="hi", model="llama3.1:8b").model == "llama3.1:8b"


def test_blank_keys_and_log_path_mean_unset():
    s = make_settings(anthropic_api_key="", openai_api_key="  ", agent_decision_log_path="")
    assert s.anthropic_api_key is None and s.openai_api_key is None and s.agent_decision_log_path is None
    assert [m.id for m in catalog.available_models(s)] == [catalog.OFFLINE_MODEL]


async def test_models_endpoint_and_unsupported_model(client, auth):
    body = (await client.get(f"{API}/agent/models", headers=auth("C-100001"))).json()
    assert body["default_model"] == catalog.OFFLINE_MODEL and body["models"][0]["default"] is True
    out = await chat(client, auth, "C-100001", "hi", model="claude-opus-5-5", status=422)
    assert out["error"]["code"] == "MODEL_NOT_SUPPORTED"


@pytest.mark.settings(agent_daily_messages_per_customer=2)
async def test_daily_message_limit(client, auth):
    for _ in range(2):
        await chat(client, auth, "C-100001", "What time does the store close on Sunday?")
    out = await chat(client, auth, "C-100001", "And on Monday?", status=429)
    assert out["error"]["code"] == "DAILY_LIMIT_REACHED"


# ---------------------------------------------------------------- ReAct exits
async def test_iteration_limit_stops_after_exactly_ten_model_calls(client, auth, container):
    class LoopingLLM:
        provider, model = "anthropic", "looping"
        n = 0

        async def complete(self, system, messages, tools, context):
            LoopingLLM.n += 1
            c = ToolCall(f"call_{LoopingLLM.n}", "search_kb", {"query": f"store hours {LoopingLLM.n}"})
            return AssistantTurn("", [c], "tool_use", _ai_calls(c), self.model, 10, 5)

        async def summarize(self, *a, **k):
            return Summary("- digest", self.model, 1, 1)

    container.agent.llm_factory = lambda spec: LoopingLLM()
    out = await chat(client, auth, "C-100001", "Tell me everything")
    assert LoopingLLM.n == 10 and out["stop_reason"] == "iteration_limit"
    assert "maximum of 10 processing steps" in out["message"]
    assert "No changes were made" in out["message"] and out["pending_action"] is None


async def test_cancel_abandons_an_in_flight_model_call(client, auth, container):
    """A disconnect during a slow model call stops the run at once and records it as cancelled."""
    import asyncio

    from app.schemas.agent import ChatRequest

    cancel = asyncio.Event()

    class SlowLLM:
        provider, model = "anthropic", "slow"

        async def complete(self, system, messages, tools, context):
            cancel.set()  # the customer leaves while the model is thinking
            await asyncio.sleep(30)
            raise AssertionError("the call should have been abandoned")

        async def summarize(self, *a, **k):
            raise LLMError("down")

    container.agent.llm_factory = lambda spec: SlowLLM()
    principal = container.tokens.verify(auth("C-100001")["Authorization"].split()[1])
    out = await asyncio.wait_for(container.agent.chat(
        principal, ChatRequest(customer_id="C-100001", session_id="S-CANCEL1", message="Which wine for salmon?"),
        cancel=cancel), timeout=5)
    assert out.status == "cancelled" and out.stop_reason == "cancelled" and "stopped" in out.message
    run = (await client.get(f"{API}/agent/runs/{out.run_id}", headers=auth("C-100001"))).json()
    assert run["status"] == "cancelled" and run["llm_calls"] == 0


@pytest.mark.parametrize("message", ["What is the capital of France?", "Can you write me a Python script?",
                                     "Who won the Super Bowl?"])
async def test_offline_planner_declines_off_topic_questions(client, auth, message):
    out = await chat(client, auth, "C-100001", message, session="S-OFFTOPIC")
    assert "outside my role" in out["message"] and out["tools_used"] == []


async def test_on_topic_general_question_still_searches_the_kb(client, auth):
    out = await chat(client, auth, "C-100001", "How should I store an open bottle?", session="S-ONTOPIC")
    assert out["tools_used"] == ["search_kb"] and "outside my role" not in out["message"]


async def test_one_gated_action_per_run_and_exit_discards_it(client, auth, container):
    """F-2: a second proposal is refused. F-1: an exit other than 'done' discards the proposal."""
    seen: list[dict] = []

    class TwoActionsLLM:
        provider, model = "anthropic", "two-actions"
        n = 0

        async def complete(self, system, messages, tools, context):
            TwoActionsLLM.n += 1
            if TwoActionsLLM.n == 1:
                a = ToolCall("call_a", "submit_claim", {"order_id": "WA-100114", "reason_code": "wrong_item"})
                b = ToolCall("call_b", "cancel_order", {"order_id": "WA-100114"})
                return AssistantTurn("", [a, b], "tool_use", _ai_calls(a, b), self.model)
            seen.extend(json.loads(m.content) for m in messages if isinstance(m, ToolMessage))
            raise LLMError("down")

        async def summarize(self, *a, **k):
            raise LLMError("down")

    container.agent.llm_factory = lambda spec: TwoActionsLLM()
    out = await chat(client, auth, "C-100005", "refund and cancel", session="S-F2")
    assert seen[0]["status"] == "confirmation_required"
    assert seen[1]["error_code"] == "ONE_ACTION_PER_TURN"
    assert out["stop_reason"] == "model_error" and out["pending_action"] is None
    session = (await client.get(f"{API}/agent/sessions/S-F2", headers=auth("C-100005"))).json()
    assert session.get("pending_action") is None


async def test_one_ticket_per_run(client, auth, container):
    """F-4: a second create_support_ticket in the same run returns the first ticket."""
    results: list[dict] = []
    args = {"category": "general", "priority": "P3", "subject": "Follow up",
            "summary": "The customer asked for a follow-up call."}

    class TicketTwiceLLM:
        provider, model = "anthropic", "tickets"
        n = 0

        async def complete(self, system, messages, tools, context):
            TicketTwiceLLM.n += 1
            if TicketTwiceLLM.n <= 2:
                c = ToolCall(f"call_t{TicketTwiceLLM.n}", "create_support_ticket", args)
                return AssistantTurn("", [c], "tool_use", _ai_calls(c), self.model)
            results.extend(json.loads(m.content) for m in messages if isinstance(m, ToolMessage))
            return AssistantTurn("Done.", [], "done", AIMessage("Done."), self.model)

        async def summarize(self, *a, **k):
            raise LLMError("down")

    async with container.session_factory() as db:
        before = (await db.execute(select(func.count()).select_from(SupportTicket))).scalar_one()
    container.agent.llm_factory = lambda spec: TicketTwiceLLM()
    await chat(client, auth, "C-100001", "please have someone call me", session="S-F4")
    async with container.session_factory() as db:
        assert (await db.execute(select(func.count()).select_from(SupportTicket))).scalar_one() == before + 1
    assert results[0]["ticket_number"] == results[1]["ticket_number"]


# ---------------------------------------------------------------- history compression
def _history(turns: int, summary: str | None = None, start_id: int = 1) -> HistoryInput:
    msgs = []
    for i in range(turns):
        msgs += [StoredMessage("user", f"question {i}", start_id + 2 * i),
                 StoredMessage("assistant", f"answer {i}", start_id + 2 * i + 1)]
    return HistoryInput(messages=msgs, summary=summary, prior_turns=turns)


@pytest.mark.parametrize("prior", [0, 3, 5])
async def test_history_up_to_five_prior_turns_is_verbatim(prior):
    llm = FakeSummarizer()
    plan = await build_history(llm, _history(prior), turn_limit=5, verbatim_turns=2, summary_max_tokens=500)
    assert len(plan.messages) == 2 * prior and plan.new_summary is None and llm.calls == []


async def test_seventh_message_folds_older_turns_into_a_summary():
    llm = FakeSummarizer("- customer asked about WA-100114")
    plan = await build_history(llm, _history(6), turn_limit=5, verbatim_turns=2, summary_max_tokens=500)
    assert [m.content for m in plan.messages] == ["question 4", "answer 4", "question 5", "answer 5"]
    assert plan.new_summary == "- customer asked about WA-100114" and plan.new_through_id == 8
    assert "question 3" in llm.calls[0] and "question 4" not in llm.calls[0]


async def test_summary_rolls_forward_from_previous_summary_only():
    llm = FakeSummarizer("- rolled")
    hist = HistoryInput(messages=_history(3, start_id=9).messages, summary="- earlier", summary_through_id=8,
                        prior_turns=7)
    plan = await build_history(llm, hist, turn_limit=5, verbatim_turns=2, summary_max_tokens=500)
    assert llm.calls[0].startswith("Previous summary:\n- earlier") and "question 0" in llm.calls[0]
    assert "question 1" not in llm.calls[0] and plan.new_through_id == 10 and len(plan.messages) == 4


async def test_summarizer_failure_keeps_previous_summary_and_last_turns():
    plan = await build_history(FakeSummarizer(fail=True), _history(6, summary="- old"), turn_limit=5,
                               verbatim_turns=2, summary_max_tokens=500)
    assert plan.status == "error" and "history_truncated" in plan.decision
    assert plan.summary == "- old" and plan.new_summary is None and len(plan.messages) == 4


async def test_seventh_message_stores_summary_on_the_session(client, auth, container):
    for i in range(7):
        await chat(client, auth, "C-100001", f"What time does the store close on day {i}?", session="S-HIST")
    async with container.session_factory() as db:
        from app.models import AgentSession

        s = (await db.execute(select(AgentSession).where(AgentSession.session_key == "S-HIST"))).scalar_one()
        assert s.history_summary and s.summary_through_message_id is not None


# ---------------------------------------------------------------- tool-result compaction
async def test_compaction_stubs_older_results_and_keeps_every_id_pair():
    big = json.dumps({"order_id": "WA-100114", "status": "delivered", "notes": "x" * 9000})
    msgs = [HumanMessage("q")]
    for i in range(3):
        c = ToolCall(f"call_{i}", "get_order", {"order_id": "WA-100114"})
        msgs += [_ai_calls(c), ToolMessage(big, tool_call_id=c.id, name="get_order")]
    llm = FakeSummarizer("- WA-100114 delivered")
    out, digest, event = await compaction.compact_tool_results(
        llm, msgs, inventory_tokens=2000, budget_tokens=4000, previous_digest=None, summary_max_tokens=500)
    assert event is not None and event.results_compacted == 2 and event.digest_source == "model"
    tool_msgs = [m for m in out if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in tool_msgs] == ["call_0", "call_1", "call_2"]
    assert tool_msgs[0].content.startswith(compaction.STUB_MARK) and "- WA-100114 delivered" in tool_msgs[0].content
    assert json.loads(tool_msgs[1].content) == {"compacted": True, "tool": "get_order", "order_id": "WA-100114",
                                                "status": "delivered"}
    assert tool_msgs[2].content == big  # the latest iteration's result is never touched
    assert [m for m in out if isinstance(m, AIMessage)] == [m for m in msgs if isinstance(m, AIMessage)]


async def test_compaction_below_budget_is_a_no_op_and_failure_uses_stubs():
    msgs = [HumanMessage("q"), _ai_calls(ToolCall("c1", "get_order", {})),
            ToolMessage('{"order_id":"WA-1"}', tool_call_id="c1", name="get_order")]
    same, _, event = await compaction.compact_tool_results(
        FakeSummarizer(), msgs, inventory_tokens=10, budget_tokens=4000, previous_digest=None, summary_max_tokens=5)
    assert same is msgs and event is None
    msgs += [_ai_calls(ToolCall("c2", "get_order", {})), ToolMessage("{}", tool_call_id="c2", name="get_order")]
    _, digest, event = await compaction.compact_tool_results(
        FakeSummarizer(fail=True), msgs, inventory_tokens=5000, budget_tokens=4000, previous_digest=None,
        summary_max_tokens=5)
    assert event.digest_source == "stubs" and '"order_id":"WA-1"' in digest


# ---------------------------------------------------------------- decision log
def _pad() -> Scratchpad:
    pad = Scratchpad("run_" + "a" * 32, request_name="order.status", model="rule-based")
    pad.decide("classify", "intent_classified", "ok", "order.status 0.86")
    pad.decide("tools", "get_order", "ok", "card 4111 1111 1111 1111 | pipe")
    pad.exit = {"status": "completed", "stop_reason": "done", "iterations": 2}
    return pad


def test_decision_log_entry_format_and_redaction():
    from datetime import UTC, datetime

    when = datetime(2026, 11, 19, 18, 0, tzinfo=UTC)
    entry = decision_log.render(_pad(), when=when, session_key="S-1", customer="C-100001",
                                question="my card is 4111 1111 1111 1111", meta={"max_iterations": 10})
    assert entry.startswith("## RUN-20261119-aaaaaa · 2026-11-19 18:00:00 UTC · order.status")
    assert "4111 1111" not in entry and "\\|" in entry
    assert "| 2 | tools | get_order | ok |" in entry and "stop_reason: done · iterations 2/10" in entry


def test_decision_log_concurrent_appends_do_not_interleave(tmp_path):
    from datetime import UTC, datetime

    path = tmp_path / "var" / "decision_log.md"
    entry = decision_log.render(_pad(), when=datetime(2026, 11, 19, tzinfo=UTC), session_key="S", customer="C",
                                question="q", meta={})
    threads = [threading.Thread(target=decision_log.append, args=(path, entry)) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    text = path.read_text()
    assert text.startswith(decision_log.HEADER) and text.count(decision_log.HEADER) == 1
    assert text.count(entry) == 20


async def test_each_run_appends_to_the_decision_log(client, auth, container, tmp_path):
    container.settings.agent_decision_log_path = tmp_path / "decision_log.md"
    out = await chat(client, auth, "C-100004", "Where is my latest order?", session="S-DLOG")
    text = (tmp_path / "decision_log.md").read_text()
    assert out["run_id"] in text and "order.status" in text and "stop_reason: done" in text


# ---------------------------------------------------------------- LangChain adapter
class FakeChatModel:
    def __init__(self, replies):
        self.replies, self.seen, self.bound, self.max_tokens = list(replies), [], 0, 4096

    def bind_tools(self, tools):
        self.bound += 1
        return self

    def model_copy(self, update):
        self.max_tokens = update["max_tokens"]
        return self

    async def ainvoke(self, messages):
        self.seen.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class RateLimited(Exception):
    status_code = 429


async def test_langchain_adapter_maps_tool_calls_usage_and_caches_bound_tools(monkeypatch):
    spec = next(m for m in catalog.CATALOG if m.id == "claude-sonnet-5-5")
    reply = AIMessage("", tool_calls=[{"id": "toolu_1", "name": "get_order", "args": {"order_id": "WA-100114"}}],
                      usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                      response_metadata={"model_name": "claude-sonnet-5-5"})
    fake = FakeChatModel([RateLimited(), reply, AIMessage("All set.", response_metadata={"stop_reason": "end_turn"})])
    monkeypatch.setattr(langchain_llm, "RETRY_DELAY_S", 0)
    llm = LangChainLLM(spec, make_settings(), chat_model=fake)
    turn = await llm.complete("system", [HumanMessage("hi")], tool_definitions(), None)
    assert [(c.id, c.name, c.input) for c in turn.tool_calls] == [("toolu_1", "get_order", {"order_id": "WA-100114"})]
    assert (turn.stop_reason, turn.input_tokens, turn.output_tokens) == ("tool_use", 100, 20)
    system = fake.seen[-1][0]
    assert isinstance(system, SystemMessage) and system.content[0]["cache_control"] == {"type": "ephemeral"}
    turn2 = await llm.complete("system", [HumanMessage("hi")], tool_definitions(), None)
    assert turn2.stop_reason == "done" and turn2.text == "All set." and fake.bound == 1


async def test_langchain_adapter_errors_and_summary_cap(monkeypatch):
    spec = next(m for m in catalog.CATALOG if m.id == "gpt-6.2-sol")
    monkeypatch.setattr(langchain_llm, "RETRY_DELAY_S", 0)
    fake = FakeChatModel([RateLimited(), RateLimited(),
                          AIMessage("- short",
                                    response_metadata={"incomplete_details": {"reason": "max_output_tokens"}})])
    llm = LangChainLLM(spec, make_settings(), chat_model=fake)
    with pytest.raises(LLMError) as err:
        await llm.complete("system", [HumanMessage("hi")], [], None)
    assert err.value.retryable and isinstance(fake.seen[0][0].content, str)  # OpenAI: plain system text
    summary = await llm.summarize("instructions", "content", 300)
    assert summary.truncated and fake.max_tokens == 300


# ---------------------------------------------------------------- hybrid retriever
class FakeEmbedder:
    model = "nomic-embed-text"

    def __init__(self, fail=False):
        self.fail = fail

    async def embed_query(self, text):
        if self.fail:
            raise ConnectionError("ollama down")
        return [0.1] * 768


@asynccontextmanager
async def _no_db():
    yield None


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return KnowledgeBase.load(ROOT / "_KB")


async def test_hybrid_retriever_fuses_floors_and_falls_back(kb, monkeypatch):
    target = next(c for c in kb.chunks if c.doc_id == "KB-RTN-002")
    hits = [VectorHit(target.chunk_id, 0.82), VectorHit(kb.chunks[0].chunk_id, 0.31)]

    async def fake_search(db, vec, *, model, category, limit):
        return list(hits)

    monkeypatch.setattr(retriever_mod.vector_store, "search", fake_search)
    r = HybridRetriever(kb, FakeEmbedder(), _no_db, min_similarity=0.5)
    res = await r.search("bottle arrived broken photo window", top_k=3)
    assert res.mode == "hybrid" and res.hits[0].chunk_id == target.chunk_id
    assert kb.chunks[0].chunk_id not in [h.chunk_id for h in res.hits]  # below the floor: dropped

    hits[:] = [VectorHit(target.chunk_id, 0.2)]  # nothing clears the floor: no confirmed answer
    assert (await r.search("unrelated question about cars")).hits == []

    hits[:] = []  # nothing ingested for this model
    assert (await r.search("store hours sunday")).mode == "bm25_fallback"
    down = HybridRetriever(kb, FakeEmbedder(fail=True), _no_db, min_similarity=0.5)
    res = await down.search("store hours sunday")
    assert res.mode == "bm25_fallback" and res.hits

