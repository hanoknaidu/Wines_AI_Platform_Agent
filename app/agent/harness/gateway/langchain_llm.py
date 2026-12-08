"""The model gateway's provider adapter: one LangChain chat model per catalog entry.

* Built with ``init_chat_model`` (``langchain-anthropic``, ``langchain-openai``).
* Tools are bound with ``bind_tools`` from our own JSON schemas, in a fixed order,
  so the tool list stays byte-stable and caches.
* Claude: the system prompt carries ``cache_control``; effort goes in ``output_config``.
  No server-side refusal fallback: the selected model answers or the user is told (M2).
* OpenAI: the Responses API with encrypted reasoning items, nothing stored server-side.
* Ollama: a local model (``langchain-ollama``) at ``OLLAMA_BASE_URL``. It must support
  tool calling to run the agent loop; one that does not is rejected by Ollama (400).
* The model's ``AIMessage`` is returned unchanged; the graph replays it to the same
  provider within the run (thinking blocks, reasoning items). It is never stored or shown.
* One retry with backoff on rate limits, 5xx and timeouts; then ``LLMError``.
"""
from __future__ import annotations

import asyncio
from typing import Any

from langchain.chat_models import init_chat_model
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from app.agent.harness.gateway.base import AssistantTurn, LLMError, PlannerContext, Summary, ToolCall
from app.agent.harness.gateway.catalog import ModelSpec
from app.core.config import Settings

RETRY_DELAY_S = 1.5


class LangChainLLM:
    def __init__(self, spec: ModelSpec, settings: Settings, chat_model: Any | None = None) -> None:
        self.spec = spec
        self.provider = spec.provider
        self.model = spec.id
        self._settings = settings
        self._chat = chat_model or _build(spec, settings)
        self._bound: dict[int, Any] = {}

    # ------------------------------------------------------------------ calls
    async def complete(self, system: str, messages: list[BaseMessage], tools: list[dict],
                       context: PlannerContext) -> AssistantTurn:
        runnable = self._with_tools(tools)
        msg = await self._invoke(runnable, [self._system(system), *messages])
        calls = [ToolCall(c["id"], c["name"], dict(c.get("args") or {})) for c in msg.tool_calls]
        usage = msg.usage_metadata or {}
        return AssistantTurn(
            text=_text(msg), tool_calls=calls, stop_reason=_stop_reason(msg), message=msg,
            model=(msg.response_metadata or {}).get("model_name") or (msg.response_metadata or {}).get("model")
            or self.model,
            input_tokens=int(usage.get("input_tokens", 0)), output_tokens=int(usage.get("output_tokens", 0)),
            tool_selection_note=f"selected {', '.join(c.name for c in calls)}" if calls else None,
        )

    async def summarize(self, instructions: str, content: str, max_tokens: int) -> Summary:
        # A copy with a lower output cap (a per-call kwarg is ignored by the OpenAI Responses payload).
        cap = "num_predict" if self.provider == "ollama" else "max_tokens"
        runnable = self._chat.model_copy(update={cap: max_tokens})
        msg = await self._invoke(runnable, [SystemMessage(instructions), HumanMessage(content)])
        usage = msg.usage_metadata or {}
        return Summary(text=_text(msg).strip(), model=self.model, input_tokens=int(usage.get("input_tokens", 0)),
                       output_tokens=int(usage.get("output_tokens", 0)), truncated=_stop_reason(msg) == "max_tokens")

    # ------------------------------------------------------------------ internals
    def _system(self, system: str) -> SystemMessage:
        if self.provider == "anthropic":
            return SystemMessage([{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}])
        return SystemMessage(system)

    def _with_tools(self, tools: list[dict]):
        if not tools:
            return self._chat
        key = id(tools)
        if key not in self._bound:
            self._bound = {key: self._chat.bind_tools(tools)}
        return self._bound[key]

    async def _invoke(self, runnable, messages: list[BaseMessage]) -> AIMessage:
        for attempt in (1, 2):
            try:
                return await asyncio.wait_for(runnable.ainvoke(messages), timeout=self._settings.llm_timeout_s)
            except Exception as exc:  # noqa: BLE001 - mapped to a typed error below
                err = _map_error(exc)
                if attempt == 1 and err.retryable:
                    await asyncio.sleep(RETRY_DELAY_S)
                    continue
                raise err from exc
        raise LLMError("unreachable")  # pragma: no cover


def _build(spec: ModelSpec, settings: Settings):
    common: dict[str, Any] = {"max_retries": 0, "timeout": settings.llm_timeout_s}
    if spec.provider == "anthropic":
        key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else None
        return init_chat_model(spec.id, model_provider="anthropic", api_key=key,
                               max_tokens=settings.anthropic_max_tokens,
                               output_config={"effort": settings.anthropic_effort}, **common)
    if spec.provider == "openai":
        key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
        return init_chat_model(spec.id, model_provider="openai", api_key=key,
                               max_tokens=settings.openai_max_tokens, use_responses_api=True,
                               output_version="responses/v1", store=False,
                               include=["reasoning.encrypted_content"],
                               reasoning={"effort": settings.openai_reasoning_effort}, **common)
    if spec.provider == "ollama":
        return init_chat_model(spec.id, model_provider="ollama", base_url=settings.ollama_base_url,
                               num_ctx=settings.ollama_context_window, num_predict=settings.ollama_max_tokens,
                               client_kwargs={"timeout": settings.llm_timeout_s})
    raise ValueError(f"No LangChain provider for {spec.provider}")


def _text(msg: AIMessage) -> str:
    text = msg.text  # a str property in langchain-core 1.x; a method in older releases
    if isinstance(text, str):
        return str(text)
    return text() if callable(text) else ""


def _stop_reason(msg: AIMessage) -> str:
    if msg.tool_calls:
        return "tool_use"
    meta = msg.response_metadata or {}
    reason = str(meta.get("stop_reason") or meta.get("finish_reason") or meta.get("done_reason") or "")
    incomplete = (meta.get("incomplete_details") or {}).get("reason") if isinstance(
        meta.get("incomplete_details"), dict) else None
    blocks = msg.content if isinstance(msg.content, list) else []
    if reason == "refusal" or any(isinstance(b, dict) and b.get("type") == "refusal" for b in blocks):
        return "refusal"
    if reason in ("max_tokens", "length") or incomplete == "max_output_tokens":
        return "max_tokens"
    return "done"


def _map_error(exc: Exception) -> LLMError:
    if isinstance(exc, LLMError):
        return exc
    if isinstance(exc, TimeoutError):
        return LLMError("Model call timed out", retryable=True)
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    name = type(exc).__name__
    if status == 429 or "RateLimit" in name:
        return LLMError("Model rate limited", retryable=True)
    if status in (401, 403) or "Authentication" in name or "PermissionDenied" in name:
        return LLMError("Model credentials rejected", retryable=False)
    if status == 400 or "BadRequest" in name or "NotFound" in name:
        return LLMError(f"Model rejected the request ({name})", retryable=False)
    if isinstance(status, int) and status >= 500:
        return LLMError(f"Model error {status}", retryable=True)
    if "Connection" in name or "Timeout" in name:
        return LLMError("Model unreachable", retryable=True)
    return LLMError(f"Model call failed ({name})", retryable=False)
