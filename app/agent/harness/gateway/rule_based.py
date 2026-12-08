"""Deterministic planner implementing the model interface (catalog ID ``rule-based``).

Offered as an explicit offline model outside production, and used as the test double.
It is never a silent fallback for a failing model (M2). It selects tools step by step
from intent, entities and the results observed so far in the turn, reading the same
LangChain messages as the real models, so it exercises the exact same graph, tool
executor, confirmation gate and Tool APIs.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from app.agent.harness.gateway.base import AssistantTurn, PlannerContext, Summary, ToolCall
from app.agent.harness.gateway.catalog import OFFLINE_MODEL
from app.agent.harness.intent import looks_in_scope
from app.agent.harness.prompts import OUT_OF_SCOPE_MESSAGE

OPEN_STATUSES = ("placed", "age_verification_pending", "confirmed", "picking", "substitution_pending",
                 "ready_for_pickup", "on_hold", "out_for_delivery", "label_created", "in_transit",
                 "partially_fulfilled", "delivery_exception", "redelivery_scheduled")
NOT_SHIPPED = ("placed", "confirmed", "picking", "age_verification_pending", "substitution_pending")
REASON_LABEL = {
    "damaged_in_transit": "damaged in transit", "broken_on_arrival": "broken bottle", "leaking": "leaking bottle",
    "corked_or_flawed": "corked or flawed wine", "wrong_item": "wrong item", "missing_item": "missing item",
    "change_of_mind": "change of mind", "late_delivery": "late delivery",
}
INTENT_REASON = {"claim.flawed_wine": "corked_or_flawed", "claim.damaged": "broken_on_arrival",
                 "return.change_of_mind": "change_of_mind"}
_IDS = re.compile(r"\b(?:WA|TKT|RMA|RF)-?\d{6}\b")


def upload_needed(result: dict) -> bool:
    return bool(result.get("evidence_upload")) or bool((result.get("rma") or {}).get("evidence_required"))


def _date(value: str | None) -> str:
    if not value:
        return "an unknown date"
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return f"{d:%B} {d.day}, {d.year}"
    except ValueError:
        return value


def _user_text(msg: HumanMessage) -> str:
    content = msg.content if isinstance(msg.content, str) else " ".join(
        b.get("text", "") for b in msg.content if isinstance(b, dict))
    return content.split("<context>")[0].strip()


class _Turn:
    """Observations gathered since the customer's latest message."""

    def __init__(self, messages: list[BaseMessage]) -> None:
        self.user_text = ""
        self.results: dict[str, list[Any]] = {}
        self.errors: dict[str, dict] = {}
        start = 0
        for idx, msg in enumerate(messages):
            if isinstance(msg, HumanMessage):
                start, self.user_text = idx, _user_text(msg)
        names: dict[str, str] = {}
        for msg in messages[start:]:
            if isinstance(msg, AIMessage):
                for c in msg.tool_calls:
                    names[c["id"]] = c["name"]
            elif isinstance(msg, ToolMessage):
                name = msg.name or names.get(msg.tool_call_id, "?")
                try:
                    data = json.loads(msg.content) if isinstance(msg.content, str) else None
                except ValueError:
                    data = None
                if msg.status == "error":
                    self.errors[name] = data or {}
                self.results.setdefault(name, []).append(data)

    def done(self, name: str) -> bool:
        return name in self.results

    def get(self, name: str) -> Any:
        return self.results.get(name, [None])[-1]


def _order(result: Any) -> dict:
    """get_order returns the order itself, or {order, tracking, refunds, ...} with include."""
    if isinstance(result, dict) and isinstance(result.get("order"), dict):
        return result["order"]
    return result if isinstance(result, dict) else {}


class RuleBasedPlanner:
    provider = "rule_based"
    model = OFFLINE_MODEL

    async def complete(self, system: str, messages: list[BaseMessage], tools: list[dict],
                       context: PlannerContext) -> AssistantTurn:
        turn = _Turn(messages)
        step = self._plan(context, turn)
        if isinstance(step, str):
            return AssistantTurn(text=step, tool_calls=[], stop_reason="done", message=AIMessage(step),
                                 model=self.model)
        calls = [ToolCall(f"call_rb_{uuid.uuid4().hex[:20]}", name, args) for name, args in step]
        msg = AIMessage("", tool_calls=[{"id": c.id, "name": c.name, "args": c.input, "type": "tool_call"}
                                        for c in calls])
        return AssistantTurn(text="", tool_calls=calls, stop_reason="tool_use", message=msg, model=self.model,
                             tool_selection_note=f"rule plan for {context.intent}: {', '.join(c.name for c in calls)}")

    async def summarize(self, instructions: str, content: str, max_tokens: int) -> Summary:
        """Extractive and deterministic: one bullet per line, identifiers listed at the end."""
        lines = [ln.strip() for ln in content.splitlines() if ln.strip() and not ln.startswith(("New turns:",
                                                                                                  "Previous"))]
        bullets = [f"- {ln[:160]}" for ln in lines]
        ids = sorted(set(_IDS.findall(content)))
        text = "\n".join(bullets)[: max(200, max_tokens * 3 - 200)]
        if ids:
            text += "\nIdentifiers: " + ", ".join(ids)
        return Summary(text=text, model=self.model)

    # ------------------------------------------------------------------ planning
    def _plan(self, ctx: PlannerContext, t: _Turn):
        e = ctx.entities
        if ctx.executed_action is not None:
            return self._after_action(ctx.executed_action)
        if ctx.action_declined:
            return "Understood. I have not made any changes. Is there anything else I can assist you with?"
        intent = ctx.intent
        if intent == "chitchat":
            return ("Good day. I can assist with your orders, deliveries, returns and refunds, and I can recommend "
                    "wines. How may I help you?")
        if intent == "order.status":
            return self._order_status(ctx, t)
        if intent in ("refund.request", "claim.damaged", "claim.flawed_wine"):
            return self._refund_flow(ctx, t)
        if intent == "claim.wrong_or_missing":
            return self._wrong_item(ctx, t)
        if intent == "return.change_of_mind":
            return self._return_flow(ctx, t)
        if intent == "refund.status":
            return self._refund_status(ctx, t)
        if intent == "policy.returns_refunds":
            return self._kb_answer(t, "returns", "refund return policy rules windows methods")
        if intent == "order.cancel":
            return self._cancel_flow(ctx, t)
        if intent == "payment.invoice":
            return self._payment(ctx, t)
        if intent == "loyalty.balance":
            if not t.done("get_account"):
                return [("get_account", {})]
            return self._account(t.get("get_account") or {})
        if intent == "account.update_profile":
            return ("I cannot change account details. You can update your addresses, email and phone number in "
                    "your account settings, or I can open a ticket so that our team can assist.")
        if intent == "delivery.eligibility":
            if not e.get("postal_code"):
                return "Certainly. Which 5-digit ZIP code should we deliver to? We serve New Jersey and New York."
            if not t.done("get_delivery_estimate"):
                return [("get_delivery_estimate", {"postal_code": e["postal_code"]})]
            return self._delivery(t.get("get_delivery_estimate") or {})
        if intent == "store.info":
            if not t.done("get_store_info"):
                code = {"NJ": "NJ-HOB", "NY": "NY-CHE"}.get(e.get("location"))
                return [("get_store_info", {"store_code": code} if code else {})]
            return self._stores(t.get("get_store_info"))
        if intent.startswith("recommend"):
            return self._products(ctx, t)
        if intent == "human.request":
            return self._human(ctx, t)
        if not t.done("search_kb") and not looks_in_scope(t.user_text):
            return OUT_OF_SCOPE_MESSAGE
        return self._kb_answer(t, None, t.user_text)

    # --- order resolution -----------------------------------------------------------
    def _resolve_order(self, ctx: PlannerContext, t: _Turn, prefer: str):
        """Return an order number, a tool step to look one up, or None."""
        if ctx.entities.get("order_ids"):
            return ctx.entities["order_ids"][0]
        if not t.done("list_customer_orders"):
            return [("list_customer_orders", {"limit": 10})]
        page = t.get("list_customer_orders") or {}
        orders = page.get("items", []) if isinstance(page, dict) else []
        if not orders:
            return None
        if prefer == "delivered":
            pick = [o for o in orders if o.get("delivered_at")]
        elif prefer == "open":
            pick = [o for o in orders if o["status"] in OPEN_STATUSES]
        elif prefer == "refunded":
            pick = [o for o in orders if o["payment_status"] in ("refunded", "partially_refunded")]
        else:
            pick = [o for o in orders if o["status"] != "cancelled"]
        return (pick or orders)[0]["order_id"]

    # --- flows ------------------------------------------------------------------------
    def _order_status(self, ctx, t):
        order = self._resolve_order(ctx, t, "open")
        if isinstance(order, list):
            return order
        if order is None:
            return "I could not find any orders on your account. Could the order have been placed under another email address?"
        if not t.done("get_order"):
            return [("get_order", {"order_id": order})]
        if "get_order" in t.errors:
            return self._tool_error(t.errors["get_order"])
        result = t.get("get_order")
        detail = _order(result)
        shipped = detail.get("shipments") and detail.get("status") not in NOT_SHIPPED
        if shipped and "tracking" not in (result or {}):
            return [("get_order", {"order_id": order, "include": ["tracking"]})]
        return self._compose_status(detail, (result or {}).get("tracking"))

    def _refund_flow(self, ctx, t):
        e = ctx.entities
        reason = e.get("reason_code") or INTENT_REASON.get(ctx.intent)
        order = self._resolve_order(ctx, t, "delivered")
        if isinstance(order, list):
            return order
        if order is None:
            return "I could not find an order on your account to refund. Could you share the order number (WA-…)?"
        steps = []
        if not t.done("get_order"):
            steps.append(("get_order", {"order_id": order}))
        if not t.done("search_kb"):
            steps.append(("search_kb", {"query": f"refund policy {REASON_LABEL.get(reason, '')} window evidence",
                                        "category": "returns"}))
        if not t.done("check_eligibility"):
            steps.append(("check_eligibility", {"order_id": order, "action": "refund",
                                                **({"reason_code": reason} if reason else {})}))
        if steps:
            return steps
        if "get_order" in t.errors:
            return self._tool_error(t.errors["get_order"])
        if "check_eligibility" in t.errors:
            return self._tool_error(t.errors["check_eligibility"])
        elig = t.get("check_eligibility") or {}
        if e.get("wants_action") and reason and reason != "late_delivery" and elig.get("eligible") \
                and not t.done("submit_claim"):
            claim = {"order_id": order, "reason_code": reason}
            if e.get("refund_method") == "store_credit":
                claim["remedy"] = "store_credit"
            return [("submit_claim", claim)]
        return self._compose_eligibility(order, elig, reason, t.get("submit_claim"))

    def _wrong_item(self, ctx, t):
        if ctx.entities.get("wants_action"):
            return self._refund_flow(ctx, t)  # an explicit request: eligibility, then a gated claim
        reason = ctx.entities.get("reason_code", "wrong_item")
        order = self._resolve_order(ctx, t, "delivered")
        if isinstance(order, list):
            return order
        if order is None:
            return "Which order was this? Please share the order number (WA-…), and I will look into it."
        steps = []
        if not t.done("get_order"):
            steps.append(("get_order", {"order_id": order}))
        if not t.done("check_eligibility"):
            steps.append(("check_eligibility", {"order_id": order, "action": "refund", "reason_code": reason}))
        if steps:
            return steps
        elig = t.get("check_eligibility") or {}
        if not t.done("create_support_ticket"):
            if not elig.get("eligible"):
                return self._compose_eligibility(order, elig, reason, None)
            lines = "; ".join(f"line {i['line_number']}: {i['quantity']} x {i['product_name']}"
                              for i in _order(t.get("get_order")).get("lines", [])[:6])
            return [("create_support_ticket", {
                "category": "wrong_or_missing_item", "priority": "P3", "order_id": order,
                "subject": f"{REASON_LABEL[reason].capitalize()} reported on {order}",
                "summary": f"Customer reports a {REASON_LABEL[reason]} on {order}. Order lines: {lines}. "
                           f"Eligibility: {elig.get('decision')} (window ends {elig.get('window_ends_at')}). "
                           "Arrange correction: redelivery or refund, free return pickup for wrong items (A-31).",
            })]
        if "create_support_ticket" in t.errors:
            return self._tool_error(t.errors["create_support_ticket"])
        ticket = t.get("create_support_ticket") or {}
        return (f"I apologize for the {REASON_LABEL[reason]} on order {order}. I have opened ticket "
                f"{ticket.get('ticket_number')} so that our team can correct it at no cost: we can redeliver the "
                f"correct wine or refund it (up to ${elig.get('max_refundable_amount')}), and a wrong bottle is "
                f"collected free of charge. You will hear from us by {_date(ticket.get('sla_due_at'))}. Would you "
                "prefer a redelivery or a refund?")

    def _return_flow(self, ctx, t):
        reason = ctx.entities.get("reason_code") or "change_of_mind"
        order = self._resolve_order(ctx, t, "delivered")
        if isinstance(order, list):
            return order
        if order is None:
            return "Which order would you like to return? Please share the order number (WA-…)."
        steps = []
        if not t.done("get_order"):
            steps.append(("get_order", {"order_id": order}))
        if not t.done("check_eligibility"):
            steps.append(("check_eligibility", {"order_id": order, "action": "return", "reason_code": reason}))
        if not t.done("search_kb"):
            steps.append(("search_kb", {"query": "return policy change of mind unopened restocking fee",
                                        "category": "returns"}))
        if steps:
            return steps
        elig = t.get("check_eligibility") or {}
        if ctx.entities.get("wants_action") and elig.get("eligible") and not t.done("submit_claim"):
            return [("submit_claim", {"order_id": order, "reason_code": reason})]
        return self._compose_eligibility(order, elig, reason, t.get("submit_claim"), noun="return")

    def _refund_status(self, ctx, t):
        order = self._resolve_order(ctx, t, "refunded")
        if isinstance(order, list):
            return order
        if order is None:
            return "I could not find a refund on your account. Could you share the order number?"
        steps = []
        if not t.done("get_order"):
            steps.append(("get_order", {"order_id": order, "include": ["claims"]}))
        if not t.done("search_kb"):
            steps.append(("search_kb", {"query": "refund timing posting rejected claim ineligible window",
                                        "category": "returns"}))
        if steps:
            return steps
        if "get_order" in t.errors:
            return self._tool_error(t.errors["get_order"])
        result = t.get("get_order") or {}
        refunds, returns = result.get("refunds") or [], result.get("returns") or []
        rejected = [r for r in returns if r.get("status") == "rejected" or r.get("eligibility") == "ineligible"]
        parts = []
        for r in refunds:
            line = f"- {r['refund_id']}: ${r['amount']} ({r['customer_facing_reason'].lower()}), status {r['status']}"
            if r["status"] == "pending_approval":
                line += " (awaiting approval by a team member)"
            elif r.get("expected_posting"):
                line += f". {r['expected_posting']}"
            parts.append(line)
        for r in rejected:
            parts.append(f"- Claim {r['rma_number']} was not approved: {r.get('ineligible_reason') or 'outside policy'}.")
        if not parts:
            return f"There are no refunds or claims on order {order} yet. Would you like me to check the refund options?"
        return (f"This is what I see for order {order}:\n" + "\n".join(parts)
                + "\nIf a card refund has not posted within 10 business days, I can ask our finance team for a trace.")

    def _cancel_flow(self, ctx, t):
        order = self._resolve_order(ctx, t, "open")
        if isinstance(order, list):
            return order
        if order is None:
            return "I do not see any open orders to cancel. Could you share the order number?"
        if not t.done("check_eligibility"):
            return [("check_eligibility", {"order_id": order, "action": "cancel"})]
        if "check_eligibility" in t.errors:
            return self._tool_error(t.errors["check_eligibility"])
        elig = t.get("check_eligibility") or {}
        if elig.get("eligible") and ctx.entities.get("wants_action") and not t.done("cancel_order"):
            return [("cancel_order", {"order_id": order})]
        reason = (elig.get("reasons") or [{}])[0].get("message", "")
        if t.done("cancel_order"):
            gated = t.get("cancel_order") or {}
            if gated.get("status") != "confirmation_required":
                return self._tool_error(gated)
            refund = elig.get("refund_preview") or "0.00"
            money = (f"You will be refunded ${refund} to your original payment. " if refund != "0.00"
                     else "The pending card authorization will be released. ")
            return (f"Order {order} has not started packing, so it can be cancelled free of charge. {money}"
                    "Shall I go ahead and cancel it? Please reply \"yes\" to confirm.")
        if elig.get("eligible"):
            return f"Order {order} can still be cancelled free of charge. {reason} Would you like me to cancel it?"
        return f"I regret that order {order} cannot be cancelled at this stage. {reason}"

    def _payment(self, ctx, t):
        order = self._resolve_order(ctx, t, "any")
        if isinstance(order, list):
            return order
        if order is None:
            return "Which order is this about? Please share the order number."
        wants_receipt = bool(re.search(r"invoice|receipt", t.user_text, re.I))
        include = [] if wants_receipt else ["payment"]
        if not t.done("get_order"):
            return [("get_order", {"order_id": order, **({"include": include} if include else {})})]
        if "get_order" in t.errors:
            return self._tool_error(t.errors["get_order"])
        result = t.get("get_order") or {}
        detail = _order(result)
        totals = detail.get("totals", {})
        if wants_receipt:
            return (f"The receipt summary for order {order}: items ${totals.get('items_subtotal')}, discounts "
                    f"-${totals.get('discount_total')}, delivery ${totals.get('shipping_fee')}, tax "
                    f"${totals.get('tax_total')}, total ${totals.get('grand_total')}. The full receipt is in your "
                    "order confirmation email and in your account.")
        pay = result.get("payment") or {}
        tenders = ", ".join(f"{p['card_brand'] or p['tender_type']} {('ending ' + p['card_last4']) if p['card_last4'] else ''}"
                            f" ${p['amount']}".replace("  ", " ") for p in pay.get("tenders", []))
        return (f"Order {order} totals ${pay.get('grand_total')}, paid with {tenders}. Captured so far: "
                f"${pay.get('captured_total')}; refunded: ${pay.get('refunded_total')}."
                + (" A card dispute is open on this order, so our finance team is handling it."
                   if pay.get("chargeback_open") else ""))

    def _products(self, ctx, t):
        text = t.user_text.lower()
        args: dict[str, Any] = {}
        for color in ("red", "white", "rose", "orange"):
            if re.search(rf"\b{color}\b", text) or (color == "rose" and "rosé" in text):
                args["color"] = color
        if re.search(r"sparkling|champagne|prosecco|bubbl", text):
            args["wine_type"] = "sparkling"
        if "non-alcoholic" in text or "non alcoholic" in text or "alcohol-free" in text:
            args["is_non_alcoholic"] = True
        if "organic" in text:
            args["certification"] = "usda_organic"
        m = re.search(r"under \$?(\d{1,4})", text)
        args["location"] = ctx.entities.get("location") or ctx.entities.get("home_state") or "NJ"
        if m:
            args["price_max"] = m.group(1)
        for grape in ("cabernet", "pinot noir", "pinot grigio", "chardonnay", "sauvignon blanc", "malbec",
                      "riesling", "merlot", "syrah", "tempranillo"):
            if grape in text:
                args["grape"] = grape
        if not t.done("search_products"):
            return [("search_products", args)]
        page = t.get("search_products") or {}
        items = page.get("items", [])
        if not items:
            return ("I could not find a match at the moment. I can suggest something similar if you tell me which "
                    "style you usually enjoy.")
        lines = []
        for p in items[:4]:
            price = p.get("price") or {}
            avail = (p.get("availability") or {}).get("stock_status", "unknown").replace("_", " ")
            name = p["name"] if p["name"].startswith(p["brand"]) else f"{p['brand']} {p['name']}"
            lines.append(f"- {name} {p.get('vintage') or 'NV'} ({p['size_ml']} ml): "
                         f"${price.get('unit_price', '?')}, {avail}")
        intro = ("We sell wine from around the world (still, sparkling, dessert, organic and non-alcoholic), "
                 "as well as some spirits. A few selections" if not args.keys() - {"location"}
                 else "Here are a few options")
        return f"{intro} from our {args['location']} store:\n" + "\n".join(lines) + \
            "\nWould you like details on any of these, or a different style or budget?"

    def _human(self, ctx, t):
        if not t.done("create_support_ticket"):
            return [("create_support_ticket", {
                "category": "general", "priority": "P2", "reason_code": "customer_requested_human",
                "subject": "Customer asked to speak with a person",
                "summary": f"Customer: {ctx.customer_number}. Intent: human.request. Message: {t.user_text[:500]}. "
                           "Why escalated: the customer requested a person.",
            })]
        if "create_support_ticket" in t.errors:
            return self._tool_error(t.errors["create_support_ticket"])
        ticket = t.get("create_support_ticket") or {}
        return (f"Certainly. I have passed this to our support team (ticket {ticket.get('ticket_number')}). "
                f"A team member will contact you by {_date(ticket.get('sla_due_at'))}, and they will see our "
                "conversation.")

    def _kb_answer(self, t, category, query):
        if not t.done("search_kb"):
            return [("search_kb", {"query": (query or "general question")[:300],
                                   **({"category": category} if category else {})})]
        hits = (t.get("search_kb") or {}).get("results", [])
        if not hits:  # nothing relevant enough in the KB: unrelated, or a gap in our documents
            return (f"{OUT_OF_SCOPE_MESSAGE} If your question does concern our stores, I can open a ticket so that "
                    "our team can follow up.")
        top = next((h for h in hits if re.search(r"rule|polic|method|what|window", h["section"], re.I)), hits[0])
        text = re.sub(r"`[a-z_]+`", "", top["text"])  # drop tool names
        excerpt = re.sub(r"\s+", " ", re.sub(r"[#*|`>]", "", text)).strip()[:700]
        return f"Our policy states ({top['title']}, {top['section']}):\n{excerpt}"

    # --- composition ------------------------------------------------------------------
    @staticmethod
    def _tool_error(err: dict) -> str:
        if err.get("error_code") in ("ORDER_NOT_FOUND", "NOT_FOUND"):
            return "I could not find that order on your account. Could you check the order number?"
        return ("I could not confirm that at the moment, and I do not want to guess. Would you like me to try "
                "again or open a ticket for our team?")

    @staticmethod
    def _compose_status(detail: dict, tracking: dict | None) -> str:
        text = (f"Your order {detail['order_id']} is **{detail['status'].replace('_', ' ')}**: "
                f"{detail.get('status_description', '')}")
        if detail.get("eta_window_start") and detail["status"] in ("out_for_delivery", "redelivery_scheduled"):
            text += (f" It is expected between {detail['eta_window_start'][11:16]} and "
                     f"{detail['eta_window_end'][11:16]} UTC.")
        for s in (tracking or {}).get("shipments", []):
            last = (s.get("events") or [{}])[-1]
            bit = f"\n- Shipment {s['shipment_number']} ({s['carrier'] or s['method']}): {s['status'].replace('_', ' ')}"
            if last.get("description"):
                bit += f"; latest update: {last['description']}"
            if s.get("tracking_url"):
                bit += f" (tracking: {s['tracking_url']})"
            if s.get("weather_hold"):
                bit += " (held for weather to protect the wine)"
            text += bit
        return text + "\nAn adult aged 21 or older with ID must receive it."

    @staticmethod
    def _compose_eligibility(order, elig: dict, reason, gated, noun: str = "refund") -> str:
        reasons = [r["message"] for r in elig.get("reasons", [])]
        if gated and gated.get("status") == "confirmation_required":
            amount = elig.get("max_refundable_amount")
            extra = (" A team member will need to approve it before it is paid."
                     if elig.get("requires_human_approval") else "")
            return (f"Order {order} is eligible. {reasons[0] if reasons else ''} I can {gated['summary']}"
                    f"{' (up to $' + amount + ')' if amount and noun == 'refund' else ''}.{extra} "
                    "Shall I go ahead? Please reply \"yes\" to confirm.")
        decision = elig.get("decision")
        if decision == "cancel_instead":
            return (f"Order {order} has not been delivered yet, so it can be cancelled instead of refunded. Would "
                    "you like me to check that?")
        if not elig.get("eligible"):
            body = " ".join(reasons) or f"This order is not eligible for a {noun}."
            steps = elig.get("next_steps") or []
            hint = (" If something else went wrong (a damaged, faulty or wrong item), please let me know."
                    if reason == "change_of_mind" else "")
            return f"I checked order {order}. {body}{hint}" + (
                f" {steps[0]}" if steps and "escalate" in steps[0].lower() else "")
        if reason is None:
            options = [o["reason_code"].replace("_", " ") for o in elig.get("reason_options", []) if o["eligible"]]
            return (f"I can assist with order {order}. The refund options depend on what happened. These are still "
                    f"open: {', '.join(options)}. What went wrong with the order?")
        amount = elig.get("max_refundable_amount")
        msg = f"Order {order} is eligible for a {noun} for the {REASON_LABEL.get(reason, reason)}"
        msg += f", up to ${amount}." if amount else "."
        if elig.get("requires_human_approval"):
            why = {"refund_over_limit": "it exceeds our limit for immediate refunds",
                   "evidence_required": "we need photos of the issue first",
                   "claim_review": "it is a second claim within 60 days",
                   "collectible_dispute": "it is a collectible vintage"}
            msg += " A team member will need to approve it because " + " and ".join(
                why.get(a, a) for a in elig.get("approval_reasons", [])) + "."
        if elig.get("restocking_fee_bps"):
            msg += (" You may choose the full value as store credit, or a refund to your card less a 15% "
                    "restocking fee.")
        return msg + f" Would you like me to start the {noun}?"

    @staticmethod
    def _after_action(action: dict) -> str:
        result, tool, ok = action.get("result") or {}, action.get("tool"), action.get("ok")
        if not ok:
            msg = result.get("message", "it could not be completed")
            return (f"I was not able to complete that: {msg} Nothing was changed. Would you like me to open a ticket "
                    "for our team?")
        if tool == "submit_claim":
            route = result.get("route")
            if route == "refused":
                return (f"A card dispute is open on this order, so I could not file the claim. Our finance team will "
                        f"follow up (ticket {result.get('ticket_number')}).")
            if route == "refund":
                refund = (result.get("refund") or {}).get("refund") or {}
                if (result.get("refund") or {}).get("requires_human_approval"):
                    return (f"I have submitted refund {refund.get('refund_id')} for ${refund.get('amount')}. It "
                            f"requires approval by a team member (ticket {result.get('ticket_number')}); you will "
                            "hear from us within 4 business hours.")
                return (f"Refund {refund.get('refund_id')} for ${refund.get('amount')} has been issued. "
                        f"{refund.get('expected_posting', '')}")
            created = result.get("rma") or {}
            rma = (created.get("rma") or {}).get("rma_number") or (result.get("evidence_upload") or {}).get(
                "rma_number")
            text = f"Your claim {rma} is open."
            # The API's next_steps are written for staff; state the facts in our own words.
            method = (created.get("rma") or {}).get("return_method")
            if method == "courier_pickup":
                text += " We will collect the item from you at no cost; our team will contact you to arrange it."
            elif method == "in_store_dropoff":
                text += f" Please bring the unopened bottles to the store with reference {rma}."
            if any("reviews this claim" in s for s in created.get("next_steps", [])):
                text += " A team member will review the claim within 4 business hours."
            elif not upload_needed(result):
                text += " The claim is approved, and our team will contact you about the refund or replacement."
            upload = result.get("evidence_upload")
            if upload:
                text += (f" Please upload photos of the bottle, label and packaging here: {upload['upload_link']} "
                         f"(the link expires on {_date(upload.get('expires_at'))}).")
            return text
        if tool == "cancel_order":
            refund = result.get("refund_amount", "0.00")
            tail = (f"A refund of ${refund} is on its way ({result.get('expected_posting')})." if refund != "0.00"
                    else result.get("expected_posting", ""))
            return f"Order {result.get('order_id')} is cancelled. {tail}"
        return "The action is complete."

    @staticmethod
    def _account(a: dict) -> str:
        loyalty = a.get("loyalty", {})
        rewards = loyalty.get("available_rewards", [])
        text = (f"You have {loyalty.get('points', 0)} Rewards points ({loyalty.get('tier') or 'not enrolled'} tier) "
                f"and ${a.get('store_credit_balance')} in store credit.")
        if rewards:
            text += " Available rewards: " + ", ".join(f"${r['value']} (expires {_date(r['expires_at'])})"
                                                        for r in rewards) + "."
        return text

    @staticmethod
    def _delivery(d: dict) -> str:
        if not d.get("serviceable"):
            return d.get("reason") or "We can only deliver within New Jersey and New York."
        parts = []
        for o in d.get("options", []):
            fee = "free" if o.get("fee") in ("0.00", None) else f"${o['fee']}"
            parts.append(f"- {o['type'].replace('_', ' ').title()}: {fee}; {o['estimate']}")
        return (f"Yes. {d['postal_code']} is served by our {d['fulfilling_store']} store:\n" + "\n".join(parts)
                + "\nAn adult aged 21 or older with ID must receive alcohol deliveries.")

    @staticmethod
    def _stores(data) -> str:
        stores = data if isinstance(data, list) else [data]
        out = []
        for s in stores:
            hours = "; ".join(f"{h['day'][:3]} {h['opens_at']}-{h['closes_at']}" for h in s.get("hours", []))
            exc = "; ".join(f"{x['date']}: {'closed' if x['is_closed'] else x['opens_at'] + '-' + x['closes_at']}"
                            f" ({x['note']})" for x in s.get("upcoming_exceptions", [])[:3])
            out.append(f"**{s['name']}**, {s['address']}. Hours: {hours}." + (f" Upcoming: {exc}." if exc else ""))
        return "\n".join(out)
