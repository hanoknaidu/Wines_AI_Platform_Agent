"""Category 2: Agentic APIs. The frontend talks only to these endpoints.

Conversations are agent sessions: the chat UI lists, creates, reads and deletes
them here, sends each question to /chat (JSON) or /chat/stream (SSE), and loads a
conversation's turns from /sessions/{id}/messages."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Response, status
from fastapi.responses import StreamingResponse

from app.api.deps import chat_rate_limit, get_container, require_roles
from app.api.sse import SSE_HEADERS, stream_chat
from app.container import Container
from app.core.security import Principal
from app.schemas.agent import (
    ChatRequest,
    ChatResponse,
    HealthOut,
    MessageOut,
    ModelsOut,
    RunEventOut,
    RunOut,
    RunTrace,
    SessionCreate,
    SessionOut,
    SessionsDeleted,
    ToolCallOut,
)
from app.schemas.common import ERROR_RESPONSES, Page, PageParams

router = APIRouter(prefix="/agent", tags=["Agentic APIs"], responses=ERROR_RESPONSES)
SessionId = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{4,100}$")]
RunId = Annotated[str, Path(pattern=r"^run_[0-9a-f]{32}$")]
CustomerId = Annotated[str | None, Query(pattern=r"^C-\d{6}$", description="Staff only: whose sessions")]
customer_or_staff = require_roles("customer", "staff")

STREAM_DESCRIPTION = """Same request as `POST /agent/chat`, answered as Server-Sent Events (`text/event-stream`):

* `run_started` `{session_id, run_id}`: the run has started
* `progress` `{step, name}`: a tool call or KB lookup finished (names only, no arguments)
* `delta` `{text}`: the next piece of the answer (append them in order)
* `done`: the full `ChatResponse`, exactly as `POST /agent/chat` returns it
* `error` `{"error": {code, message, retryable, request_id}}`: the run could not finish

Authentication, rate-limit, ownership and closed or deleted session errors are returned
*before* the stream starts, as ordinary JSON errors with their usual status codes.
If the client disconnects before the answer, the run stops at its next safe point and is saved as
`cancelled` (any proposed action is discarded; a write the customer already confirmed still completes)."""


@router.get("/models", response_model=ModelsOut, summary="Models the customer may choose for the agent")
async def list_models(principal: Principal = Depends(customer_or_staff),
                      container: Container = Depends(get_container)):
    return container.agent.list_models()


@router.post("/chat", response_model=ChatResponse, dependencies=[Depends(chat_rate_limit)],
             summary="Ask the customer-support agent a question")
async def chat(body: ChatRequest, principal: Principal = Depends(customer_or_staff),
               container: Container = Depends(get_container)):
    return await container.agent.chat(principal, body)


@router.post("/chat/stream", dependencies=[Depends(chat_rate_limit)],
             summary="Ask the agent, streaming the answer (SSE)", description=STREAM_DESCRIPTION,
             response_class=StreamingResponse,
             responses={200: {"content": {"text/event-stream": {}}, "description": "SSE stream of one chat turn"}})
async def chat_stream(body: ChatRequest, principal: Principal = Depends(customer_or_staff),
                      container: Container = Depends(get_container)):
    await container.agent.preflight(principal, body)
    return StreamingResponse(stream_chat(container.agent, container.settings, principal, body),
                             media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/sessions", response_model=Page[SessionOut], summary="List conversations, most recent first")
async def list_sessions(
    customer_id: CustomerId = None,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 50,
    principal: Principal = Depends(customer_or_staff),
    container: Container = Depends(get_container),
):
    return await container.agent.list_sessions(principal, customer_id, PageParams(page=page, page_size=page_size))


@router.post("/sessions", response_model=SessionOut, status_code=status.HTTP_201_CREATED,
             summary="Start a conversation (200 when the caller already owns that session_id)")
async def create_session(body: SessionCreate, response: Response, principal: Principal = Depends(customer_or_staff),
                         container: Container = Depends(get_container)):
    session, created = await container.agent.create_session(principal, body)
    if not created:
        response.status_code = status.HTTP_200_OK
    return session


@router.delete("/sessions", response_model=SessionsDeleted, summary="Delete all of a customer's conversations")
async def delete_sessions(customer_id: CustomerId = None, principal: Principal = Depends(customer_or_staff),
                          container: Container = Depends(get_container)):
    return SessionsDeleted(deleted=await container.agent.delete_all_sessions(principal, customer_id))


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT, response_class=Response,
               summary="Delete a conversation")
async def delete_session(session_id: SessionId, principal: Principal = Depends(customer_or_staff),
                         container: Container = Depends(get_container)):
    await container.agent.delete_session(principal, session_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/sessions/{session_id}", response_model=SessionOut)
async def get_session(session_id: SessionId, principal: Principal = Depends(customer_or_staff),
                      container: Container = Depends(get_container)):
    return await container.agent.get_session(principal, session_id)


@router.get("/sessions/{session_id}/messages", response_model=Page[MessageOut])
async def get_messages(
    session_id: SessionId,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 50,
    principal: Principal = Depends(customer_or_staff),
    container: Container = Depends(get_container),
):
    return await container.agent.list_messages(principal, session_id, PageParams(page=page, page_size=page_size))


@router.get("/sessions/{session_id}/traces", response_model=Page[RunTrace],
            summary="Execution traces (structured events, no chain of thought) for every run in a session")
async def get_traces(
    session_id: SessionId,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
    principal: Principal = Depends(customer_or_staff),
    container: Container = Depends(get_container),
):
    return await container.agent.list_traces(principal, session_id, PageParams(page=page, page_size=page_size))


@router.get("/runs/{run_id}", response_model=RunOut)
async def get_run(run_id: RunId, principal: Principal = Depends(customer_or_staff),
                  container: Container = Depends(get_container)):
    return await container.agent.get_run(principal, run_id)


@router.get("/runs/{run_id}/steps", response_model=list[RunEventOut])
async def get_run_steps(run_id: RunId, principal: Principal = Depends(customer_or_staff),
                        container: Container = Depends(get_container)):
    return await container.agent.run_steps(principal, run_id)


@router.get("/runs/{run_id}/tools", response_model=list[ToolCallOut])
async def get_run_tools(run_id: RunId, principal: Principal = Depends(customer_or_staff),
                        container: Container = Depends(get_container)):
    return await container.agent.run_tools(principal, run_id)


@router.get("/health", response_model=HealthOut, summary="Agent and dependency health (no auth)")
async def health(container: Container = Depends(get_container)):
    return await container.agent.health()

