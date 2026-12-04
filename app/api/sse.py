"""Server-Sent Events for POST /agent/chat/stream.

The stream carries one chat turn:

    event: run_started   {"session_id", "run_id"}          the run exists and is "running"
    event: progress      {"step", "name"}                  a tool call / KB lookup finished (names only)
    event: delta         {"text"}                          the next piece of the answer
    event: done          ChatResponse                      same body as POST /agent/chat
    event: error         {"error": {code, message, ...}}   the same envelope as every API error

Comment lines (": keep-alive") are sent while the agent works so proxies keep
the connection open. The agent produces its answer whole today, so `delta`
events are that answer cut into word chunks; a token-streaming agent can emit
them as it generates without changing the protocol.

The run is a background task: if the client disconnects (the customer presses
Stop), the run still finishes and is saved, so a confirmed refund or
cancellation is never cut off halfway."""
from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Iterator
from typing import Any

import structlog

from app.agent.service import AgentService
from app.core.config import Settings
from app.core.errors import AppError, error_body
from app.core.security import Principal
from app.schemas.agent import ChatRequest, ChatResponse

log = structlog.get_logger(__name__)

SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",  # nginx: don't buffer the stream
    "Connection": "keep-alive",
}

# Keeps background runs referenced until they finish (asyncio holds only weak refs).
_RUNS: set[asyncio.Task] = set()


def sse(event: str, data: Any) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'), ensure_ascii=False)}\n\n".encode()


def chunk_words(text: str, words_per_chunk: int) -> Iterator[str]:
    """Splits text into chunks of N words, keeping every space and newline, so
    the chunks join back to exactly the original text."""
    tokens = re.findall(r"\S+\s*|\s+", text)
    step = max(1, words_per_chunk)
    for i in range(0, len(tokens), step):
        yield "".join(tokens[i:i + step])


async def stream_chat(agent: AgentService, settings: Settings, principal: Principal,
                      req: ChatRequest) -> AsyncIterator[bytes]:
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()

    def observe(event: str, data: dict) -> None:
        queue.put_nowait((event, data))

    async def run() -> None:
        try:
            queue.put_nowait(("_result", await agent.chat(principal, req, observer=observe)))
        except AppError as exc:
            queue.put_nowait(("_error", error_body(exc.code, exc.message, exc.retryable, exc.details)))
        except Exception:
            log.exception("chat_stream_failed", session_id=req.session_id)
            queue.put_nowait(("_error", error_body("INTERNAL_ERROR", "An unexpected error occurred", True)))

    task = asyncio.create_task(run())
    _RUNS.add(task)
    task.add_done_callback(_RUNS.discard)

    yield b"retry: 3000\n\n"
    while True:
        try:
            event, data = await asyncio.wait_for(queue.get(), timeout=settings.chat_stream_heartbeat_s)
        except TimeoutError:
            yield b": keep-alive\n\n"
            continue
        if event == "_error":
            yield sse("error", data)
            return
        if event == "_result":
            response: ChatResponse = data
            delay = settings.chat_stream_chunk_delay_ms / 1000
            for piece in chunk_words(response.message, settings.chat_stream_chunk_words):
                yield sse("delta", {"text": piece})
                if delay:
                    await asyncio.sleep(delay)
            yield sse("done", response.model_dump(mode="json"))
            return
        yield sse(event, data)
