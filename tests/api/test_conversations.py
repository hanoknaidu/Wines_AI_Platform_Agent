"""Conversation APIs for the chat frontend: sessions (list, create, read,
delete), message history with turn metadata, and the SSE chat stream."""
from __future__ import annotations

import asyncio
import json

import pytest

from app.api import sse
from app.models import AgentRun, AgentSession
from app.schemas.agent import ChatRequest

API = "/api/v1"


def parse_sse(body: str) -> list[tuple[str, dict]]:
    """Every `event:`/`data:` frame in an SSE body (comments and retry lines skipped)."""
    events = []
    for frame in body.split("\n\n"):
        name, data = None, []
        for line in frame.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        if name:
            events.append((name, json.loads("\n".join(data))))
    return events


async def chat(client, auth, customer, session, message, **extra):
    r = await client.post(f"{API}/agent/chat", headers=auth(customer),
                          json={"customer_id": customer, "session_id": session, "message": message, **extra})
    assert r.status_code == 200, r.text
    return r.json()


async def stream(client, auth, customer, session, message, **extra):
    r = await client.post(f"{API}/agent/chat/stream", headers=auth(customer),
                          json={"customer_id": customer, "session_id": session, "message": message, **extra})
    return r


class TestSessions:
    async def test_create_is_idempotent_for_the_owner(self, client, auth):
        body = {"session_id": "conv_abc12345", "title": "Where is my order"}
        first = await client.post(f"{API}/agent/sessions", headers=auth("C-100005"), json=body)
        assert first.status_code == 201, first.text
        out = first.json()
        assert out["session_id"] == "conv_abc12345" and out["customer_id"] == "C-100005"
        assert out["title"] == "Where is my order" and out["message_count"] == 0 and out["pending_action"] is None

        replay = await client.post(f"{API}/agent/sessions", headers=auth("C-100005"), json=body)
        assert replay.status_code == 200 and replay.json()["created_at"] == out["created_at"]

        # Someone else's session ID is "not found", never "exists".
        other = await client.post(f"{API}/agent/sessions", headers=auth("C-100004"), json=body)
        assert other.status_code == 404 and other.json()["error"]["code"] == "SESSION_NOT_FOUND"

    async def test_server_generates_an_id_and_redacts_the_title(self, client, auth):
        r = await client.post(f"{API}/agent/sessions", headers=auth("C-100005"),
                              json={"title": "Email me at aisha.khan@example.com"})
        assert r.status_code == 201
        out = r.json()
        assert out["session_id"].startswith("conv_") and "aisha.khan@" not in out["title"]

    async def test_customer_cannot_create_for_someone_else(self, client, auth):
        r = await client.post(f"{API}/agent/sessions", headers=auth("C-100005"), json={"customer_id": "C-100004"})
        assert r.status_code == 403 and r.json()["error"]["code"] == "CUSTOMER_MISMATCH"

    async def test_staff_must_name_the_customer(self, client, auth):
        r = await client.get(f"{API}/agent/sessions", headers=auth(staff="S-1001"))
        assert r.status_code == 422 and r.json()["error"]["code"] == "CUSTOMER_ID_REQUIRED"
        await chat(client, auth, "C-100005", "conv_staffview", "Where is my latest order?")
        r = await client.get(f"{API}/agent/sessions", headers=auth(staff="S-1001"), params={"customer_id": "C-100005"})
        assert [s["session_id"] for s in r.json()["items"]] == ["conv_staffview"]

    async def test_agent_tokens_cannot_manage_sessions(self, client, auth):
        r = await client.get(f"{API}/agent/sessions", headers=auth(agent="C-100005"))
        assert r.status_code == 403

    async def test_list_is_newest_first_own_only_and_summarised(self, client, auth, container):
        await chat(client, auth, "C-100005", "conv_first", "Hi! Where is my latest order?")
        await chat(client, auth, "C-100005", "conv_second", "I received the wrong item in WA-100114.")
        await chat(client, auth, "C-100004", "conv_someone_else", "Where is my latest order?")
        # The second chat finished last, but the frozen test clock gives every run the same time:
        # make the order explicit.
        async with container.session_factory() as db:
            s = (await db.execute(AgentSession.__table__.select()
                                  .where(AgentSession.session_key == "conv_first"))).first()
            await db.execute(AgentSession.__table__.update().where(AgentSession.id == s.id)
                             .values(last_activity_at=s.last_activity_at.replace(year=2026, month=11, day=1)))
            await db.commit()

        r = await client.get(f"{API}/agent/sessions", headers=auth("C-100005"))
        assert r.status_code == 200
        page = r.json()
        assert page["total"] == 2 and page["has_more"] is False
        second, first = page["items"]
        assert [second["session_id"], first["session_id"]] == ["conv_second", "conv_first"]
        assert first["title"] == "Where is my latest order"  # greeting and "?" dropped
        assert first["message_count"] == 2 and first["run_count"] == 1
        assert second["last_ticket_number"].startswith("TKT-")

    async def test_pending_action_shows_in_the_list(self, client, auth):
        out = await chat(client, auth, "C-100009", "conv_cancel", "Please cancel my order WA-100109")
        listed = (await client.get(f"{API}/agent/sessions", headers=auth("C-100009"))).json()["items"][0]
        assert listed["pending_action"]["action_id"] == out["pending_action"]["action_id"]

    async def test_delete_one_hides_it_everywhere(self, client, auth):
        out = await chat(client, auth, "C-100009", "conv_gone", "Please cancel my order WA-100109")
        await chat(client, auth, "C-100009", "conv_kept", "Where is my latest order?")

        r = await client.delete(f"{API}/agent/sessions/conv_gone", headers=auth("C-100009"))
        assert r.status_code == 204 and r.content == b""
        for path in ("conv_gone", "conv_gone/messages"):
            assert (await client.get(f"{API}/agent/sessions/{path}", headers=auth("C-100009"))).status_code == 404
        listed = (await client.get(f"{API}/agent/sessions", headers=auth("C-100009"))).json()
        assert [s["session_id"] for s in listed["items"]] == ["conv_kept"]

        # A deleted conversation can't be chatted into, or used to confirm its old offer.
        body = {"customer_id": "C-100009", "session_id": "conv_gone", "message": "yes",
                "confirm_action_id": out["pending_action"]["action_id"]}
        for path in ("chat", "chat/stream"):
            r = await client.post(f"{API}/agent/{path}", headers=auth("C-100009"), json=body)
            assert r.status_code == 404 and r.json()["error"]["code"] == "SESSION_NOT_FOUND"
        status = (await client.get(f"{API}/orders/WA-100109/status", headers=auth("C-100009"))).json()
        assert status["status"] != "cancelled"
        # ...and its ID can't be re-created.
        r = await client.post(f"{API}/agent/sessions", headers=auth("C-100009"), json={"session_id": "conv_gone"})
        assert r.status_code == 404

    async def test_delete_someone_elses_session_is_not_found(self, client, auth):
        await chat(client, auth, "C-100005", "conv_mine", "Where is my latest order?")
        r = await client.delete(f"{API}/agent/sessions/conv_mine", headers=auth("C-100004"))
        assert r.status_code == 404
        assert (await client.get(f"{API}/agent/sessions/conv_mine", headers=auth("C-100005"))).status_code == 200

    async def test_delete_all(self, client, auth, container):
        await chat(client, auth, "C-100005", "conv_one", "Where is my latest order?")
        await chat(client, auth, "C-100005", "conv_two", "Where is my latest order?")
        await chat(client, auth, "C-100004", "conv_three", "Where is my latest order?")
        r = await client.delete(f"{API}/agent/sessions", headers=auth("C-100005"))
        assert r.status_code == 200 and r.json() == {"deleted": 2}
        assert (await client.get(f"{API}/agent/sessions", headers=auth("C-100005"))).json()["total"] == 0
        assert (await client.get(f"{API}/agent/sessions", headers=auth("C-100004"))).json()["total"] == 1
        # Soft delete: run traces stay for audit.
        async with container.session_factory() as db:
            assert len((await db.execute(AgentRun.__table__.select())).all()) == 3


class TestMessages:
    async def test_history_carries_turn_metadata_through_a_gated_action(self, client, auth):
        first = await chat(client, auth, "C-100009", "conv_meta", "Please cancel my order WA-100109")
        action_id = first["pending_action"]["action_id"]
        done = await chat(client, auth, "C-100009", "conv_meta", "Yes, go ahead", confirm_action_id=action_id)
        assert done["executed_action"]["ok"] is True

        r = await client.get(f"{API}/agent/sessions/conv_meta/messages", headers=auth("C-100009"))
        assert r.status_code == 200
        msgs = r.json()["items"]
        assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"]
        assert len({m["message_id"] for m in msgs}) == 4
        assert msgs[0]["run_id"] == msgs[1]["run_id"] == first["run_id"]
        assert msgs[0]["meta"] is None and msgs[0]["confirm_action_id"] is None

        offer = msgs[1]["meta"]
        assert offer["pending_action"] == first["pending_action"] and offer["requires_confirmation"] is True
        assert offer["intent"] == first["intent"] and offer["tools_used"] == first["tools_used"]
        assert msgs[1]["content"] == first["message"]

        assert msgs[2]["confirm_action_id"] == action_id
        receipt = msgs[3]["meta"]
        assert receipt["executed_action"] == done["executed_action"] and receipt["status"] == "completed"

    async def test_old_rows_without_stored_response_still_render(self, client, auth, container):
        out = await chat(client, auth, "C-100005", "conv_legacy", "Where is my latest order?")
        async with container.session_factory() as db:
            from sqlalchemy import update

            from app.models import AgentMessage
            await db.execute(update(AgentMessage).where(AgentMessage.role == "assistant")
                             .values(metadata_={"intent": "order.status", "tools": ["get_order"]}))
            await db.commit()
        msgs = (await client.get(f"{API}/agent/sessions/conv_legacy/messages", headers=auth("C-100005"))).json()
        meta = msgs["items"][1]["meta"]
        assert meta["run_id"] == out["run_id"] and meta["tools_used"] == ["get_order"]
        assert meta["pending_action"] is None and meta["kb_sources"] == []


class TestChatStream:
    async def test_stream_events_match_the_json_chat(self, client, auth):
        r = await stream(client, auth, "C-100004", "conv_stream", "Where is my latest order?")
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["cache-control"].startswith("no-cache") and r.headers["x-accel-buffering"] == "no"

        events = parse_sse(r.text)
        names = [e for e, _ in events]
        assert names[0] == "run_started" and names[-1] == "done"
        assert "progress" in names and "delta" in names and "error" not in names
        started = events[0][1]
        done = events[-1][1]
        assert started == {"session_id": "conv_stream", "run_id": done["run_id"]}
        assert "".join(d["text"] for e, d in events if e == "delta") == done["message"]
        assert {d["name"] for e, d in events if e == "progress"} >= {"list_customer_orders", "get_order"}
        # Progress carries names only: no arguments, payloads or IDs.
        assert all(set(d) == {"step", "name"} for e, d in events if e == "progress")

        # `done` has exactly the POST /agent/chat body.
        plain = await chat(client, auth, "C-100004", "conv_plain", "Where is my latest order?")
        assert set(done) == set(plain)
        assert done["status"] == "completed" and done["intent"] == plain["intent"]

        # The streamed turn is saved like any other.
        msgs = (await client.get(f"{API}/agent/sessions/conv_stream/messages", headers=auth("C-100004"))).json()
        assert msgs["items"][1]["content"] == done["message"]

    async def test_stream_confirms_a_pending_action(self, client, auth):
        offer = await chat(client, auth, "C-100009", "conv_sc", "Please cancel my order WA-100109")
        r = await stream(client, auth, "C-100009", "conv_sc", "Yes, go ahead",
                         confirm_action_id=offer["pending_action"]["action_id"])
        done = parse_sse(r.text)[-1]
        assert done[0] == "done" and done[1]["executed_action"]["ok"] is True

    async def test_rejections_are_json_before_the_stream(self, client, auth):
        body = {"customer_id": "C-100005", "session_id": "conv_x1", "message": "hi"}
        r = await client.post(f"{API}/agent/chat/stream", json=body)
        assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHENTICATED"
        r = await client.post(f"{API}/agent/chat/stream", headers=auth("C-100004"), json=body)
        assert r.status_code == 403 and r.json()["error"]["code"] == "CUSTOMER_MISMATCH"
        r = await client.post(f"{API}/agent/chat/stream", headers=auth("C-100005"), json={**body, "message": ""})
        assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
        # Someone else's session
        await chat(client, auth, "C-100004", "conv_theirs", "Where is my latest order?")
        r = await client.post(f"{API}/agent/chat/stream", headers=auth("C-100005"),
                              json={**body, "session_id": "conv_theirs"})
        assert r.status_code == 404

    @pytest.mark.settings(rate_limit_chat_per_minute=1)
    async def test_stream_is_rate_limited_like_chat(self, client, auth):
        assert (await stream(client, auth, "C-100004", "conv_rl", "Where is my latest order?")).status_code == 200
        r = await stream(client, auth, "C-100004", "conv_rl", "Where is my latest order?")
        assert r.status_code == 429 and "retry-after" in r.headers

    async def test_failed_run_ends_with_an_error_event(self, client, auth, container, monkeypatch):
        async def boom(*args, **kwargs):
            raise RuntimeError("database went away")

        monkeypatch.setattr(container.agent, "chat", boom)
        r = await stream(client, auth, "C-100004", "conv_boom", "Where is my latest order?")
        assert r.status_code == 200
        (name, data), = parse_sse(r.text)
        assert name == "error" and data["error"]["code"] == "INTERNAL_ERROR" and data["error"]["retryable"] is True
        assert "database" not in r.text  # internals never reach the client

    async def test_disconnect_before_the_answer_records_a_cancelled_run(self, container, auth):
        principal = container.tokens.verify(auth("C-100009")["Authorization"].split()[1])
        req = ChatRequest(customer_id="C-100009", session_id="conv_bye", message="Please cancel my order WA-100109")
        gen = sse.stream_chat(container.agent, container.settings, principal, req)
        assert await gen.__anext__() == b"retry: 3000\n\n"
        await gen.aclose()  # the customer pressed Stop
        await asyncio.gather(*sse._RUNS)
        async with container.session_factory() as db:
            run = (await db.execute(AgentRun.__table__.select())).first()
            assert run.status == "cancelled" and run.completed_at is not None
            session = (await db.execute(AgentSession.__table__.select()
                                        .where(AgentSession.session_key == "conv_bye"))).first()
            # F-1: the proposal was never shown to the customer, so it is discarded
            assert session.pending_action is None and session.message_count == 2

    async def test_disconnect_never_cuts_off_a_confirmed_action(self, client, container, auth):
        h = auth("C-100009")
        body = {"customer_id": "C-100009", "session_id": "conv_yes"}
        first = (await client.post("/api/v1/agent/chat", headers=h,
                                   json={**body, "message": "Please cancel my order WA-100109"})).json()
        assert first["pending_action"]["tool"] == "cancel_order"
        principal = container.tokens.verify(h["Authorization"].split()[1])
        gen = sse.stream_chat(container.agent, container.settings, principal, ChatRequest(**body, message="yes"))
        await gen.__anext__()
        await gen.aclose()
        await asyncio.gather(*sse._RUNS)
        status = (await client.get("/api/v1/orders/WA-100109/status", headers=h)).json()
        assert status["status"] == "cancelled"  # the confirmed write completed


class TestChunking:
    @pytest.mark.parametrize("text", ["", "one", "Two words", "Line one.\n\n- **bold** item\n- next  item  ", " lead"])
    def test_chunks_rejoin_exactly(self, text):
        assert "".join(sse.chunk_words(text, 3)) == text

    def test_chunk_size(self):
        assert list(sse.chunk_words("a b c d e", 2)) == ["a b ", "c d ", "e"]
