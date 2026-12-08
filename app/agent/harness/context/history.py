"""Compress framework, trigger 1: chat history (once per customer message, inline in ``prepare``).

A *turn* is one customer message plus the agent's reply. With N = 5 and K = 2:

    prior turns 0-5  (messages 1-6)  -> every prior turn verbatim
    prior turns 6+   (messages 7+)   -> rolling summary + the last K turns verbatim

The summary rolls forward: each update folds only *previous summary + the turns that
just left the verbatim window*, never the whole conversation. The graph returns the new
summary in state; ``AgentService`` stores it on the session after the run.
If the summarizer fails, the previous summary (if any) and the last K turns are used and
the decision is logged as ``history_truncated``; the customer's message never fails.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from app.agent.harness.context.summarizer import HISTORY_INSTRUCTIONS, SummaryFailed, summarize
from app.agent.harness.gateway.base import LLMClient, Summary


@dataclass
class StoredMessage:
    role: str  # user | assistant
    content: str  # PII-redacted text, as stored
    message_id: int


@dataclass
class HistoryInput:
    """What the API layer loads from the database (never from the client)."""

    messages: list[StoredMessage] = field(default_factory=list)  # after the summary, chronological
    summary: str | None = None
    summary_through_id: int | None = None
    prior_turns: int = 0  # completed turns in the whole conversation before this message
    compliance_flags: list[str] = field(default_factory=list)


@dataclass
class HistoryPlan:
    messages: list[BaseMessage]
    summary: str | None  # what goes in the context block
    new_summary: str | None = None  # to store on the session (None = unchanged)
    new_through_id: int | None = None
    status: str = "ok"
    decision: str = ""
    usage: Summary | None = None


def pair_turns(messages: list[StoredMessage]) -> list[list[StoredMessage]]:
    """Group stored messages into turns: a user message plus the replies that follow it."""
    turns: list[list[StoredMessage]] = []
    for m in messages:
        if m.role == "user" or not turns:
            turns.append([m])
        else:
            turns[-1].append(m)
    return turns


def _as_lc(turns: list[list[StoredMessage]]) -> list[BaseMessage]:
    out: list[BaseMessage] = []
    for turn in turns:
        for m in turn:
            out.append(HumanMessage(m.content) if m.role == "user" else AIMessage(m.content))
    return out


def _render(turns: list[list[StoredMessage]]) -> str:
    return "\n".join(f"{'Customer' if m.role == 'user' else 'Assistant'}: {m.content}" for t in turns for m in t)


async def build_history(llm: LLMClient, hist: HistoryInput, *, turn_limit: int, verbatim_turns: int,
                        summary_max_tokens: int) -> HistoryPlan:
    turns = pair_turns(hist.messages)
    if hist.prior_turns <= turn_limit:
        return HistoryPlan(_as_lc(turns), hist.summary,
                           decision=f"{hist.prior_turns} prior turns <= {turn_limit}: all verbatim")

    keep = turns[-verbatim_turns:] if verbatim_turns else []
    fold = turns[: len(turns) - len(keep)]
    if not fold:
        return HistoryPlan(_as_lc(keep), hist.summary,
                           decision=f"{hist.prior_turns} prior turns > {turn_limit}: stored summary + last "
                                    f"{len(keep)} verbatim")
    content = (f"Previous summary:\n{hist.summary}\n\n" if hist.summary else "") + "New turns:\n" + _render(fold)
    try:
        summary = await summarize(llm, HISTORY_INSTRUCTIONS, content, summary_max_tokens)
    except SummaryFailed as exc:
        return HistoryPlan(_as_lc(keep), hist.summary, status="error",
                           decision=f"history_truncated: summarizer failed ({exc}); previous summary + last "
                                    f"{len(keep)} verbatim, {len(fold)} older turns dropped")
    return HistoryPlan(
        _as_lc(keep), summary.text, new_summary=summary.text, new_through_id=fold[-1][-1].message_id,
        decision=f"{hist.prior_turns} prior turns > {turn_limit}: folded {len(fold)} turns into the summary; "
                 f"last {len(keep)} verbatim",
        usage=summary,
    )
