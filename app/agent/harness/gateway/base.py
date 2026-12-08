"""Provider-neutral model interface used by the LangGraph nodes.

Messages are LangChain messages (``HumanMessage``, ``AIMessage``, ``ToolMessage``):
the same list drives the LangChain chat models (Claude, GPT) and the offline
rule-based planner, so every model runs the exact same graph, tools and gate."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from langchain_core.messages import AIMessage, BaseMessage


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class AssistantTurn:
    text: str
    tool_calls: list[ToolCall]
    # done | tool_use | max_tokens | refusal
    stop_reason: str
    message: AIMessage  # the model's own message, replayed unchanged to the same provider within the run
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    tool_selection_note: str | None = None  # structured, non-CoT description of the decision


@dataclass
class Summary:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    truncated: bool = False


@dataclass
class PlannerContext:
    """Deterministic facts the graph already knows (never the model's reasoning)."""

    customer_number: str
    intent: str
    confidence: float
    entities: dict = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)
    today: str = ""
    executed_action: dict | None = None
    action_declined: bool = False
    pending_action: dict | None = None


class LLMError(Exception):
    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


class LLMClient(Protocol):
    provider: str
    model: str

    async def complete(
        self, system: str, messages: list[BaseMessage], tools: list[dict], context: PlannerContext
    ) -> AssistantTurn: ...

    async def summarize(self, instructions: str, content: str, max_tokens: int) -> Summary: ...
