"""The boundary between the API layer and the harness (AGENT_HARNESS_PLAN §3).

``AgentService`` builds one ``AgentInput`` per customer message and passes it to the
graph. History is loaded from the database by the API layer, never accepted from the
client: a client-supplied history could carry a forged "refund approved" turn."""
from __future__ import annotations

from dataclasses import dataclass, field

from app.agent.harness.context.history import HistoryInput


@dataclass
class AgentInput:
    message: str  # 1-4,000 characters, as typed
    conversation_id: str  # session_id
    model: str  # catalog ID, already validated
    customer_id: str  # from the JWT, never from the model
    confirm_action_id: str | None = None
    pending_action: dict | None = None  # on the session; never depends on history or summaries
    history: HistoryInput = field(default_factory=HistoryInput)
