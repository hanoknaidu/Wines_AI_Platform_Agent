"""Short-term memory: one scratchpad per run (AGENT_HARNESS_PLAN §11).

Created with the run recorder and discarded when the run ends; nothing persists
across runs (long-term memory is out of scope). Harness-only: the model never reads
or writes it (decision Q7). It feeds the limit message, compaction stubs and the
decision log."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

FACT_KEYS = ("order_id", "status", "decision", "eligible", "max_refundable_amount", "ticket_number",
             "rma_number", "refund_id", "route", "amount", "refund_amount", "cancelled")


@dataclass
class Decision:
    stage: str
    name: str | None
    status: str
    detail: str


@dataclass
class Scratchpad:
    run_key: str
    request_name: str | None = None
    entities: dict = field(default_factory=dict)
    model: str | None = None
    facts: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict] = field(default_factory=list)
    proposed_action: dict | None = None
    tickets: list[str] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    compression_events: list[dict] = field(default_factory=list)
    summarizer_calls: int = 0
    exit: dict = field(default_factory=dict)

    def decide(self, stage: str, name: str | None, status: str, detail: str | None) -> None:
        self.decisions.append(Decision(stage, name, status, detail or ""))

    def record_tool(self, name: str, ok: bool, content: Any) -> None:
        self.tool_calls.append({"name": name, "ok": ok})
        if not ok or not isinstance(content, dict):
            return
        sources = [("", content)] + [(f"{k}.", v) for k, v in content.items() if isinstance(v, dict)]
        for prefix, src in sources:
            for k in FACT_KEYS:
                if k in src and not isinstance(src[k], (dict, list)) and src[k] is not None:
                    self.facts[f"{name}.{prefix}{k}"] = src[k]
        ticket = content.get("ticket_number")
        if ticket and ticket not in self.tickets:
            self.tickets.append(ticket)

    def outcome_sentence(self) -> str:
        """For the iteration-limit message: what, if anything, changed before stopping."""
        if self.tickets:
            return f"Before stopping, I opened ticket {self.tickets[-1]}."
        return "No changes were made to your account or orders."
