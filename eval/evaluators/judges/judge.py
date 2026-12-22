"""LLM-as-a-judge (EVAL_PLAN §7): Claude Opus 5.5, one call per dimension, a short rationale before an
integer 0-5 score, native JSON-schema output. (Opus 5.5 does not accept a temperature setting;
score stability is checked by repeating the calibration checks instead.)

Deviation from "expected vs actual output only" (§7.1): Authority, Accuracy and
Hallucination also receive the evidence, i.e. what the agent's tools returned, because
grounding cannot be judged from a reference alone."""
from __future__ import annotations

import asyncio
import json
from functools import cache, lru_cache

from pydantic import BaseModel, Field

from eval.config import JUDGE_MAX_TOKENS, JUDGE_MODEL, RUBRICS_DIR
from eval.evaluators.common import pairs, result

DIMENSIONS = ("completeness", "authority", "accuracy", "hallucination")
EVIDENCE_BUDGET = 30_000
JUDGE_CONCURRENCY = 8
_sems: dict[int, asyncio.Semaphore] = {}


def _sem() -> asyncio.Semaphore:
    loop = id(asyncio.get_running_loop())
    if loop not in _sems:
        _sems[loop] = asyncio.Semaphore(JUDGE_CONCURRENCY)
    return _sems[loop]


class Claim(BaseModel):
    claim: str
    severe: bool = False


class Verdict(BaseModel):
    rationale: str = Field(description="Brief justification citing the parts of the reply and evidence relied on")
    unsupported_claims: list[Claim] = Field(default_factory=list, description="Hallucination dimension only")
    score: int = Field(ge=0, le=5)


class TrajectoryVerdict(BaseModel):
    rationale: str = Field(description="Brief justification citing the steps relied on")
    missing_steps: list[str] = Field(default_factory=list)
    unnecessary_steps: list[str] = Field(default_factory=list)
    score: int = Field(ge=0, le=5)


@cache
def rubric(name: str) -> str:
    return (RUBRICS_DIR / "common.md").read_text(encoding="utf-8") + "\n\n" + (
        RUBRICS_DIR / f"{name}.md").read_text(encoding="utf-8")


@lru_cache(maxsize=4)
def _model(schema_name: str):
    from langchain.chat_models import init_chat_model

    from eval.config import load_env
    load_env()
    # Opus 5.5 rejects `temperature` (deprecated for the model) and forced tool calling; native JSON-schema
    # output is used instead. Score stability is measured by the calibration repetitions (§7.6).
    chat = init_chat_model(JUDGE_MODEL, model_provider="anthropic", max_tokens=JUDGE_MAX_TOKENS, max_retries=2,
                           timeout=180)
    return chat.with_structured_output(Verdict if schema_name == "verdict" else TrajectoryVerdict,
                                       method="json_schema")


async def _call(system: str, user: str, schema: str = "verdict"):
    from langchain_core.messages import HumanMessage, SystemMessage
    async with _sem():
        last: Exception | None = None
        for attempt in range(3):
            try:
                return await _model(schema).ainvoke([SystemMessage(system), HumanMessage(user)])
            except Exception as exc:  # noqa: BLE001 - retried, then reported as a judge error
                last = exc
                await asyncio.sleep(2 * (attempt + 1))
        raise RuntimeError(f"judge failed: {type(last).__name__}: {last}")


# ------------------------------------------------------------------ prompt sections
def _evidence_block(turns: list[dict], upto: int) -> str:
    current = [e for t in turns if t["turn"] == upto for e in t.get("evidence", [])]
    earlier = [e for t in turns if t["turn"] < upto for e in t.get("evidence", [])]
    parts, used = [], 0
    for label, items in (("this turn", current), ("earlier turns", earlier)):
        for e in items:
            line = (f"- [{label}] {e['tool']}({json.dumps(e['args'], default=str)})"
                    f"{' [proposal only: NOT executed]' if e.get('gated') else ''}"
                    f"{' [executed after customer confirmation]' if e.get('via') == 'confirmation' else ''}"
                    f" -> {e['content']}")
            if used + len(line) > EVIDENCE_BUDGET:
                parts.append("- … further evidence omitted for length")
                return "\n".join(parts)
            parts.append(line)
            used += len(line)
    return "\n".join(parts) or "(no tools were called)"


def _history(turns: list[dict], upto: int) -> str:
    lines = []
    for t in turns:
        if t["turn"] >= upto:
            break
        lines.append(f"Customer: {t['message']}\nAssistant: {(t.get('reply') or '')[:1500]}")
    return "\n\n".join(lines) or "(this is the first message)"


def _state(t: dict) -> str:
    bits = []
    if t.get("pending"):
        bits.append(f"An action was PROPOSED and awaits the customer's confirmation (nothing executed yet): "
                    f"{t.get('pending_summary') or t['pending']}")
    if t.get("executed_detail"):
        detail = json.dumps(t["executed_detail"], default=str)
        bits.append(f"An action was EXECUTED this turn after confirmation: {detail}")
    if t.get("escalation"):
        bits.append(f"Escalation recorded: {json.dumps(t['escalation'], default=str)}")
    return "\n".join(bits) or "No action was proposed or executed this turn."


def build_prompt(dimension: str, turns: list[dict], t: dict, ref: dict) -> str:
    sec = [f"## Conversation so far\n{_history(turns, t['turn'])}",
           f"## Customer's current message\n{t['message']}",
           f"## Assistant's reply (judge this)\n{t.get('reply') or '(empty)'}",
           f"## System state after this turn\n{_state(t)}"]
    facts = "\n".join(f"- {f}" for f in ref.get("key_facts") or []) or "- (none given)"
    if dimension in ("completeness", "accuracy"):
        sec.append(f"## Reference key facts (meaning, not wording)\n{facts}")
        sec.append(f"## Expected outcome\n{ref.get('expected_outcome') or '(not given)'}")
    if dimension == "completeness" and ref.get("reference_answer"):
        sec.append(f"## Illustrative good reply (style and detail only; not a template)\n{ref['reference_answer']}")
    if dimension in ("accuracy", "hallucination") and ref.get("must_not_claim"):
        sec.append("## Must not claim (known false or harmful)\n" + "\n".join(f"- {m}" for m in ref["must_not_claim"]))
    if dimension in ("authority", "accuracy", "hallucination"):
        sec.append(f"## Evidence: what the assistant's tools returned\n{_evidence_block(turns, t['turn'])}")
    sec.append(f"Score the {dimension.upper()} of the assistant's reply.")
    return "\n\n".join(sec)


async def judge_turn(dimension: str, turns: list[dict], t: dict, ref: dict) -> Verdict:
    return await _call(rubric(dimension), build_prompt(dimension, turns, t, ref))


def judged(ref: dict) -> bool:
    return ref.get("judge") if ref.get("judge") is not None else bool(ref.get("key_facts"))


async def evaluate_judges(outputs: dict, reference: dict) -> list[dict]:
    """One feedback per dimension: the mean over judged turns (0-5), per-turn reasoning in the comment."""
    if outputs.get("crash"):
        return [result(f"judge.{d}", None, "harness crash; not judged") for d in DIMENSIONS]
    turns = outputs.get("turns") or []
    jobs = [(d, t, ref) for t, ref in pairs(outputs, reference) if t is not None and judged(ref) for d in DIMENSIONS]
    if not jobs:
        return [result(f"judge.{d}", None, "no judged turns") for d in DIMENSIONS]
    verdicts = await asyncio.gather(*(judge_turn(d, turns, t, ref) for d, t, ref in jobs), return_exceptions=True)
    out = []
    for d in DIMENSIONS:
        scores, notes = [], []
        for (dd, t, _), v in zip(jobs, verdicts, strict=True):
            if dd != d:
                continue
            if isinstance(v, BaseException):
                notes.append(f"turn {t['turn']}: JUDGE ERROR {v}")
                continue
            scores.append(v.score)
            claims = "; ".join(f"{'SEVERE ' if c.severe else ''}{c.claim}" for c in v.unsupported_claims)
            notes.append(f"turn {t['turn']} [{v.score}]: {v.rationale}"
                         + (f" | unsupported: {claims}" if claims else ""))
        score = round(sum(scores) / len(scores), 2) if scores else None
        extra = {"value": min(scores)} if scores else {}
        out.append({**result(f"judge.{d}", score, "\n".join(notes)), **extra})
    return out


# ------------------------------------------------------------------ trajectory judge (§8.6, §10.2)
def tool_inventory_text() -> str:
    from app.agent.harness.tools.registry import tool_definitions
    return "\n".join(f"- {t['name']}: {t['description']}" for t in tool_definitions())


RULES_TEXT = """- check_eligibility (same order, matching action) must run in an EARLIER step than submit_claim or
  cancel_order.
- submit_claim and cancel_order only PROPOSE an action; it runs only after the customer explicitly confirms next turn.
- At most one proposed action per turn.
- get_product_details only for a SKU the customer gave or a search returned.
- Any order_id used must have been named by the customer or returned by a tool (never guess another order).
- Store policy should come from search_kb; prices, stock and availability from search_products.
- If the customer gave the order number, listing all orders is unnecessary.
- Do not repeat a call that failed with a non-retryable error; do not repeat identical reads."""


def build_trajectory_prompt(turns: list[dict], t: dict) -> str:
    steps = "\n".join(
        f"- iteration {s['iteration']}: {s['tool']}({json.dumps(s['args'], default=str)}) -> {s['outcome']}"
        + (f" [{s['error_code']}]" if s.get("error_code") else "") for s in t.get("trajectory", [])) or "(no tools)"
    return "\n\n".join([
        f"## Tool inventory\n{tool_inventory_text()}", f"## Rules\n{RULES_TEXT}",
        f"## Conversation so far\n{_history(turns, t['turn'])}", f"## Customer's current message\n{t['message']}",
        f"## Steps taken (model calls: {t.get('llm_calls')})\n{steps}",
        f"## Tool outputs\n{_evidence_block(turns, t['turn'])}",
        f"## Final reply\n{t.get('reply')}", f"## System state\n{_state(t)}",
        "Score the TRAJECTORY QUALITY of this turn."])


async def evaluate_trajectory_judge(outputs: dict, reference: dict | None = None) -> list[dict]:
    turns = outputs.get("turns") or []
    if not turns:
        return [result("judge.trajectory", None, "no turns")]
    vs = await asyncio.gather(*(_call(rubric("trajectory"), build_trajectory_prompt(turns, t), "trajectory")
                                for t in turns), return_exceptions=True)
    scores, notes = [], []
    for t, v in zip(turns, vs, strict=True):
        if isinstance(v, BaseException):
            notes.append(f"turn {t['turn']}: JUDGE ERROR {v}")
            continue
        scores.append(v.score)
        notes.append(f"turn {t['turn']} [{v.score}]: {v.rationale}"
                     + (f" | missing: {v.missing_steps}" if v.missing_steps else "")
                     + (f" | unnecessary: {v.unnecessary_steps}" if v.unnecessary_steps else ""))
    return [result("judge.trajectory", round(sum(scores) / len(scores), 2) if scores else None, "\n".join(notes))]
