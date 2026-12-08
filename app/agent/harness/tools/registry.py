"""Agent tool catalog: 12 API tools + 1 retrieval tool = 13 (API_PRIORITIZATION §4, AGENT_HARNESS_PLAN §6).

* ``inventory.json`` is the tool inventory sent on every model call, in a fixed order
  (byte-stable, so it caches). It is the only tool text any model sees.
* Each tool also has a Pydantic input model. The harness validates arguments
  with it before any call (patterns, ranges), so provider strict mode is not needed.
* Each tool maps to one or more Tool API calls. ``get_order`` fans out by ``include``;
  ``check_eligibility`` and ``get_support_tickets`` dispatch to one endpoint.
* The customer is NEVER a model-supplied parameter: it is bound from the session,
  and the Tool API enforces ownership as a second line.
* ``submit_claim`` and ``cancel_order`` are gated: the model can only propose them;
  they execute after the customer confirms, without the model.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.support import TICKET_CATEGORIES, TICKET_REASON_CODES
from app.services.policy import RULES

INVENTORY_PATH = Path(__file__).with_name("inventory.json")
OrderId = Field(..., pattern=r"^WA-\d{6}$", description="Order number, e.g. WA-100101")
ReasonCode = Literal[
    "damaged_in_transit", "broken_on_arrival", "corked_or_flawed", "leaking",
    "wrong_item", "missing_item", "change_of_mind", "late_delivery",
]
MONEY_PATTERN = r"^\d{1,6}(\.\d{1,2})?$"


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoInput(_In):
    pass


class SearchKbInput(_In):
    query: str = Field(..., min_length=2, max_length=300)
    category: Literal[
        "taste", "region", "brand", "sparkling", "low-calorie", "organic", "non-alcoholic", "pricing", "stock",
        "discounts", "orders", "returns", "account", "general",
    ] | None = None


class ListOrdersInput(_In):
    status: list[str] | None = Field(None, max_length=10)
    limit: int = Field(5, ge=1, le=20)


class GetOrderInput(_In):
    order_id: str = OrderId
    include: list[Literal["tracking", "claims", "payment"]] = Field(default_factory=list, max_length=3)


class EligibilityInput(_In):
    order_id: str = OrderId
    action: Literal["refund", "return", "cancel"]
    reason_code: ReasonCode | None = None


class LineQty(_In):
    line_number: int = Field(..., ge=1, le=999)
    quantity: int = Field(..., ge=1, le=999)


class ClaimInput(_In):
    order_id: str = OrderId
    reason_code: Literal["damaged_in_transit", "broken_on_arrival", "corked_or_flawed", "leaking", "wrong_item",
                         "missing_item", "change_of_mind"]
    items: list[LineQty] | None = Field(None, max_length=50)
    remedy: Literal["refund_original_payment", "store_credit", "replacement", "redelivery"] = "refund_original_payment"
    item_condition: Literal["unopened", "opened", "broken", "defective", "not_received"] | None = None
    customer_notes: str | None = Field(None, max_length=500)


class CancelInput(_In):
    order_id: str = OrderId


class ProductSearchInput(_In):
    query: str | None = Field(None, max_length=100)
    color: Literal["red", "white", "rose", "orange"] | None = None
    wine_type: Literal["still", "sparkling", "fortified", "dessert"] | None = None
    sweetness: Literal["dry", "off_dry", "medium_sweet", "sweet"] | None = None
    body: Literal["light", "medium", "full"] | None = None
    country: str | None = Field(None, max_length=60)
    region: str | None = Field(None, max_length=60)
    grape: str | None = Field(None, max_length=60)
    brand: str | None = Field(None, max_length=80)
    certification: str | None = Field(None, max_length=40)
    is_non_alcoholic: bool | None = None
    location: Literal["NJ", "NY"] | None = None
    price_min: str | None = Field(None, pattern=MONEY_PATTERN)
    price_max: str | None = Field(None, pattern=MONEY_PATTERN)
    in_stock_only: bool = False


class SkuInput(_In):
    sku: str = Field(..., pattern=r"^[A-Z0-9][A-Z0-9-]{2,39}$")


class TicketInput(_In):
    category: Literal[TICKET_CATEGORIES]  # type: ignore[valid-type]
    priority: Literal["P1", "P2", "P3"] = "P3"
    reason_code: Literal[TICKET_REASON_CODES] | None = None  # type: ignore[valid-type]
    subject: str = Field(..., min_length=3, max_length=200)
    summary: str = Field(..., min_length=10, max_length=3000)
    order_id: str | None = Field(None, pattern=r"^WA-\d{6}$")
    customer_sentiment: Literal["positive", "neutral", "frustrated", "angry"] | None = None


class TicketsInput(_In):
    ticket_number: str | None = Field(None, pattern=r"^TKT-\d{6}$")


class DeliveryInput(_In):
    postal_code: str = Field(..., pattern=r"^\d{5}$")
    bottles: int = Field(1, ge=1, le=120)
    subtotal: str | None = Field(None, pattern=MONEY_PATTERN)


class StoreInput(_In):
    store_code: Literal["NJ-HOB", "NY-CHE"] | None = None


@dataclass(frozen=True)
class Call:
    """One Tool API request. ``section`` names it in a combined result."""

    section: str
    method: str
    path: str
    params: dict | None = None
    body: dict | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    input_model: type[_In]
    category: Literal["kb", "read", "write"]
    calls: Callable[[Any, str], list[Call]] | None = None  # (args, customer_number) -> calls; first = base
    requires_confirmation: bool = False
    confirm_summary: Callable[[Any], str] | None = None
    one_per_run: bool = False  # tickets: one per issue per run (F-4)


def _o(a) -> str:
    return f"/orders/{a.order_id}"


def _order_calls(a, c) -> list[Call]:
    calls = [Call("order", "GET", _o(a))]
    if "tracking" in a.include:
        calls.append(Call("tracking", "GET", f"{_o(a)}/tracking"))
    if "claims" in a.include:
        calls += [Call("refunds", "GET", f"{_o(a)}/refunds"), Call("returns", "GET", f"{_o(a)}/returns")]
    if "payment" in a.include:  # audited read: only when asked for (API_PRIORITIZATION §5)
        calls.append(Call("payment", "GET", f"{_o(a)}/payment"))
    return calls


def _eligibility_call(a, c) -> list[Call]:
    path = {"refund": "refund-eligibility", "return": "return-eligibility",
            "cancel": "cancellation-eligibility"}[a.action]
    params = {"reason_code": a.reason_code} if a.action != "cancel" and a.reason_code else None
    return [Call(a.action, "GET", f"{_o(a)}/{path}", params=params)]


def _claim_summary(a) -> str:
    lines = (" for " + ", ".join(f"{i.quantity} x line {i.line_number}" for i in a.items)) if a.items else ""
    remedy = {"store_credit": ", as store credit", "replacement": ", for a replacement",
              "redelivery": ", for a redelivery"}.get(a.remedy, "")
    return f"file a {REASON_LABEL[a.reason_code]} claim on order {a.order_id}{lines}{remedy}{_claim_route(a)}"


def _claim_route(a) -> str:
    """What the claim turns into, so the customer confirms the real outcome. Mirrors the
    routing in ClaimService.submit (an open card dispute is caught by check_eligibility first)."""
    payout = "store credit" if a.remedy == "store_credit" else "refund"
    if a.remedy in ("replacement", "redelivery"):
        return f", which opens a return first: the {a.remedy} follows once it is processed"
    if a.reason_code in ("change_of_mind", "wrong_item"):
        return (f", which opens a return: the bottle comes back to us and the {payout} is issued "
                "once the return is processed")
    if RULES[a.reason_code].evidence_required:
        return f", which needs photos: without photos on file it opens a return first and the {payout} follows review"
    return f", paid as a {payout} directly"


REASON_LABEL = {"damaged_in_transit": "damaged in transit", "broken_on_arrival": "broken on arrival",
                "corked_or_flawed": "corked or flawed wine", "leaking": "leaking bottle", "wrong_item": "wrong item",
                "missing_item": "missing item", "change_of_mind": "change of mind (unopened)",
                "late_delivery": "late delivery"}

TOOLS: list[ToolSpec] = [
    ToolSpec("search_kb", SearchKbInput, "kb"),
    ToolSpec("list_customer_orders", ListOrdersInput, "read", lambda a, c: [Call(
        "orders", "GET", f"/customers/{c}/orders",
        params={"status": a.status, "page_size": a.limit, "sort": "-placed_at"})]),
    ToolSpec("get_order", GetOrderInput, "read", _order_calls),
    ToolSpec("check_eligibility", EligibilityInput, "read", _eligibility_call),
    ToolSpec("submit_claim", ClaimInput, "write", lambda a, c: [Call(
        "claim", "POST", f"{_o(a)}/claims",
        body={**a.model_dump(mode="json", exclude_none=True, exclude={"order_id"}), "confirmed_by_customer": True})],
        requires_confirmation=True, confirm_summary=_claim_summary),
    ToolSpec("cancel_order", CancelInput, "write", lambda a, c: [Call(
        "cancellation", "POST", f"{_o(a)}/cancellation",
        body={"reason_code": "customer_request", "confirmed_by_customer": True})],
        requires_confirmation=True, confirm_summary=lambda a: f"cancel order {a.order_id}"),
    ToolSpec("search_products", ProductSearchInput, "read", lambda a, c: [Call(
        "products", "GET", "/products",
        params={"q": a.query, **a.model_dump(exclude={"query"}, exclude_none=True), "page_size": 6})]),
    ToolSpec("get_product_details", SkuInput, "read", lambda a, c: [Call("product", "GET", f"/products/{a.sku}")]),
    ToolSpec("create_support_ticket", TicketInput, "write", lambda a, c: [Call(
        "ticket", "POST", "/support/tickets", body=a.model_dump(mode="json", exclude_none=True))],
        one_per_run=True),
    ToolSpec("get_account", NoInput, "read", lambda a, c: [Call("account", "GET", f"/customers/{c}/account")]),
    ToolSpec("get_support_tickets", TicketsInput, "read", lambda a, c: [
        Call("ticket", "GET", f"/support/tickets/{a.ticket_number}") if a.ticket_number
        else Call("tickets", "GET", f"/customers/{c}/tickets")]),
    ToolSpec("get_delivery_estimate", DeliveryInput, "read", lambda a, c: [Call(
        "estimate", "GET", "/shipping/estimate",
        params={"postal_code": a.postal_code, "bottles": a.bottles, "subtotal": a.subtotal})]),
    ToolSpec("get_store_info", StoreInput, "read", lambda a, c: [Call(
        "stores", "GET", f"/stores/{a.store_code}" if a.store_code else "/stores")]),
]
TOOLS_BY_NAME: dict[str, ToolSpec] = {t.name: t for t in TOOLS}
GATED_TOOLS = frozenset(t.name for t in TOOLS if t.requires_confirmation)

_INVENTORY: list[dict] = json.loads(INVENTORY_PATH.read_text(encoding="utf-8"))
if [d["name"] for d in _INVENTORY] != [t.name for t in TOOLS]:
    raise RuntimeError("inventory.json and TOOLS disagree")


def tool_definitions() -> list[dict]:
    """The inventory sent on every model call: ``{name, description, parameters}``, fixed order.
    Always the same list object, so a model bound to it can be cached by identity."""
    return _INVENTORY
