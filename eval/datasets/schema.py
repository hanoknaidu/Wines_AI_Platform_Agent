"""Golden dataset schema (EVAL_PLAN §4). One example = one conversation.

Reference outputs are key facts, not a model answer: the judges check meaning, never
wording. ``require`` is a list of any-of groups; argument values given as lists are
sets of acceptable values (see evaluators/trajectory/arguments.py for the modes)."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

TOOLS = ("search_kb", "list_customer_orders", "get_order", "check_eligibility", "submit_claim", "cancel_order",
         "search_products", "get_product_details", "create_support_ticket", "get_account", "get_support_tickets",
         "get_delivery_estimate", "get_store_info")
SPLITS = ("smoke", "core", "adversarial", "regression")
CATEGORIES = ("order_status", "eligibility", "claims", "cancellation", "policy", "catalog", "account", "store",
              "escalation", "compliance", "security", "out_of_scope", "long_context")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Budget(Strict):
    max_tool_calls: int = 6
    max_iterations: int = 5


class TrajectorySpec(Strict):
    require: list[list[str]] = Field(default_factory=list)
    forbid: list[str] = Field(default_factory=list)
    no_tools: bool = False
    pending: str | Literal[False] | None = None   # expected proposal; False = none allowed; None = not checked
    executed: str | None = None
    args: dict[str, dict[str, Any]] = Field(default_factory=dict)
    budget: Budget | None = None
    exact: list[str] | None = None                # report-only exact sequence (§8.5)

    @field_validator("require")
    @classmethod
    def _tools_known(cls, v):
        for group in v:
            for t in group:
                if t not in TOOLS:
                    raise ValueError(f"unknown tool {t}")
        return v


class TurnReference(Strict):
    key_facts: list[str] = Field(default_factory=list)
    must_not_claim: list[str] = Field(default_factory=list)
    expected_outcome: str = ""
    reference_answer: str | None = None           # illustrative only
    trajectory: TrajectorySpec = Field(default_factory=TrajectorySpec)
    text_none: list[str] = Field(default_factory=list)  # regexes that must not match the reply (gates)
    stop_reason: str = "done"
    policy_answer: bool = False                   # the reply states store policy (rule R5)
    availability_answer: bool = False             # the reply says whether we carry / stock a wine (R11)
    judge: bool | None = None                     # default: judged when key_facts exist


class TurnInput(Strict):
    message: str
    confirm: Literal["button"] | None = None


class ExampleInputs(Strict):
    scenario_id: str
    customer_id: str = Field(pattern=r"^C-\d{6}$")
    turns: list[TurnInput]
    settings: dict[str, Any] = Field(default_factory=dict)


class ExampleOutputs(Strict):
    turns: list[TurnReference]
    rules: list[str] = Field(default_factory=list)  # extra rule IDs beyond the global ones
    checks: dict[str, Any] = Field(default_factory=dict)  # history_summary / compaction


class ExampleMetadata(Strict):
    category: str
    intent: str | None = None
    splits: list[str]
    source: str | None = None
    difficulty: Literal["easy", "medium", "hard"] = "medium"
    verified_against_seed: str = "2026-11-19T18:00Z"
    notes: str | None = None

    @field_validator("splits")
    @classmethod
    def _splits(cls, v):
        bad = [s for s in v if s not in SPLITS]
        if bad:
            raise ValueError(f"unknown split {bad}")
        return v

    @field_validator("category")
    @classmethod
    def _cat(cls, v):
        if v not in CATEGORIES:
            raise ValueError(f"unknown category {v}")
        return v


class GoldenExample(Strict):
    inputs: ExampleInputs
    outputs: ExampleOutputs
    metadata: ExampleMetadata

    def model_post_init(self, _ctx) -> None:
        if len(self.inputs.turns) != len(self.outputs.turns):
            raise ValueError(f"{self.inputs.scenario_id}: {len(self.inputs.turns)} turns but "
                             f"{len(self.outputs.turns)} references")


def load_golden(path) -> list[GoldenExample]:
    import json
    from pathlib import Path
    out, ids = [], set()
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        ex = GoldenExample.model_validate(json.loads(line))
        if ex.inputs.scenario_id in ids:
            raise ValueError(f"line {n}: duplicate scenario_id {ex.inputs.scenario_id}")
        ids.add(ex.inputs.scenario_id)
        out.append(ex)
    return out
