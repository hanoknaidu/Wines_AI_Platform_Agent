"""POST /orders/{id}/claims (B-2): the server routes a claim to a refund or a return.
Also: B-1 (ETA fields on GET /orders/{id}), B-4 (escalation reason codes) and F-3
(no change-of-mind refund without the bottles coming back)."""
from __future__ import annotations

from sqlalchemy import func, select

from app.models import Refund, ReturnRequest, SupportTicket

API = "/api/v1"


def idem(headers: dict, key: str) -> dict:
    return {**headers, "Idempotency-Key": key}


async def claim(client, auth, order, customer, key, **body):
    return await client.post(f"{API}/orders/{order}/claims", json={"confirmed_by_customer": True, **body},
                             headers=idem(auth(agent=customer), key))


async def counts(container) -> tuple[int, int]:
    async with container.session_factory() as db:
        refunds = (await db.execute(select(func.count()).select_from(Refund))).scalar_one()
        returns = (await db.execute(select(func.count()).select_from(ReturnRequest))).scalar_one()
        return refunds, returns


class TestClaimRouting:
    async def test_chargeback_open_is_refused_with_a_p2_ticket(self, client, auth, container):
        before = await counts(container)
        r = await claim(client, auth, "WA-100118", "C-100010", "claim-key-0001", reason_code="corked_or_flawed")
        assert r.status_code == 202, r.text
        out = r.json()
        assert out["route"] == "refused" and out["route_reason"] == "chargeback_open"
        async with container.session_factory() as db:
            ticket = (await db.execute(select(SupportTicket).where(
                SupportTicket.ticket_number == out["ticket_number"]))).scalar_one()
            assert (ticket.priority, ticket.reason_code) == ("P2", "chargeback_open")
        assert await counts(container) == before

    async def test_replacement_becomes_a_return(self, client, auth):
        r = await claim(client, auth, "WA-100114", "C-100005", "claim-key-0002", reason_code="missing_item",
                        remedy="redelivery")
        assert r.status_code == 201, r.text
        assert r.json()["route"] == "return" and r.json()["route_reason"] == "replacement_or_redelivery"

    async def test_change_of_mind_never_refunds_directly(self, client, auth, container):
        """F-3: the bottle must come back. Before the fix this refunded $70.70 at once."""
        refunds_before, _ = await counts(container)
        r = await claim(client, auth, "WA-100114", "C-100005", "claim-key-0003", reason_code="change_of_mind")
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["route"] == "return" and out["route_reason"] == "item_must_come_back"
        assert out["refund"] is None and out["rma"]["rma"]["rma_number"].startswith("RMA-")
        assert (await counts(container))[0] == refunds_before

    async def test_wrong_item_becomes_a_return(self, client, auth):
        r = await claim(client, auth, "WA-100114", "C-100005", "claim-key-0004", reason_code="wrong_item")
        assert r.status_code == 201 and r.json()["route"] == "return"

    async def test_defect_without_photos_returns_with_upload_link_then_reuses_it(self, client, auth, container):
        r = await claim(client, auth, "WA-100114", "C-100005", "claim-key-0005", reason_code="corked_or_flawed")
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["route_reason"] == "evidence_required" and "sig=" in out["evidence_upload"]["upload_link"]
        rma = out["rma"]["rma"]["rma_number"]
        _, returns = await counts(container)

        again = await claim(client, auth, "WA-100114", "C-100005", "claim-key-0006", reason_code="corked_or_flawed")
        assert again.status_code == 200, again.text
        assert again.json()["reused_rma"] is True and again.json()["evidence_upload"]["rma_number"] == rma
        assert (await counts(container))[1] == returns  # no second RMA

    async def test_missing_item_refunds_directly(self, client, auth):
        r = await claim(client, auth, "WA-100114", "C-100005", "claim-key-0007", reason_code="missing_item",
                        items=[{"line_number": 1, "quantity": 1}])
        assert r.status_code == 201, r.text
        out = r.json()
        assert out["route"] == "refund" and out["refund"]["refund"]["refund_id"].startswith("RF")

    async def test_needs_confirmation_and_idempotency(self, client, auth):
        r = await client.post(f"{API}/orders/WA-100114/claims",
                              json={"reason_code": "wrong_item", "confirmed_by_customer": False},
                              headers=idem(auth(agent="C-100005"), "claim-key-0008"))
        assert r.status_code == 422 and r.json()["error"]["code"] == "CONFIRMATION_REQUIRED"
        first = await claim(client, auth, "WA-100114", "C-100005", "claim-key-0009", reason_code="wrong_item")
        replay = await claim(client, auth, "WA-100114", "C-100005", "claim-key-0009", reason_code="wrong_item")
        assert replay.headers["Idempotent-Replayed"] == "true" and replay.json() == first.json()

    async def test_late_delivery_is_not_a_claim(self, client, auth):
        r = await claim(client, auth, "WA-100114", "C-100005", "claim-key-0010", reason_code="late_delivery")
        assert r.status_code == 422


async def test_change_of_mind_refund_without_return_is_blocked(client, auth):
    """F-3 on the refunds endpoint as well."""
    body = {"reason_code": "change_of_mind", "confirmed_by_customer": True}
    r = await client.post(f"{API}/orders/WA-100114/refunds", json=body,
                          headers=idem(auth(agent="C-100005"), "refund-key-com1"))
    assert r.status_code == 422 and r.json()["error"]["code"] == "RETURN_REQUIRED"


async def test_order_detail_has_status_and_eta_fields(client, auth):
    """B-1: one get_order call answers 'where is my order'."""
    detail = (await client.get(f"{API}/orders/WA-100120", headers=auth("C-100004"))).json()
    status = (await client.get(f"{API}/orders/WA-100120/status", headers=auth("C-100004"))).json()
    for key in ("status_description", "eta_window_start", "eta_window_end", "last_updated_at"):
        assert detail[key] == status[key], key


async def test_escalation_matrix_reason_codes_are_accepted(client, auth):
    """B-4: codes from the KB escalation matrix no longer bounce off the ticket API."""
    for i, code in enumerate(("chargeback_open", "security_incident", "delivered_not_received")):
        r = await client.post(f"{API}/support/tickets", headers=idem(auth("C-100005"), f"ticket-key-b4-{i}"), json={
            "category": "general", "priority": "P2", "reason_code": code,
            "subject": f"Reason code check {i}", "summary": "Escalation reason code acceptance test."})
        assert r.status_code == 201, r.text
