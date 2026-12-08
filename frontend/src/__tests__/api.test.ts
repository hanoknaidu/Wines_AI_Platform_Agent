import { afterEach, describe, expect, it, vi } from "vitest";
import { httpAgentClient } from "../api/agentClient";
import { messagesToTurns, sessionToConversation } from "../api/conversationStore";
import { ApiError, describeError } from "../api/http";
import { SseParser } from "../api/sse";
import { conversationStatus } from "../lib/status";
import { chatReducer, type ChatState } from "../state/conversations";
import type { AgentMeta, ChatRequest, Conversation, MessageOut, SessionOut, Turn } from "../types";

const meta = (over: Partial<AgentMeta> = {}): AgentMeta => ({
  run_id: "run_1",
  status: "completed",
  intent: { name: "order.status", confidence: 0.9 },
  tools_used: [],
  kb_sources: [],
  pending_action: null,
  requires_confirmation: false,
  executed_action: null,
  escalation: null,
  llm_provider: "rule_based",
  duration_ms: 5,
  ...over,
});

const msg = (over: Partial<MessageOut>): MessageOut => ({
  message_id: "msg_1",
  role: "user",
  content: "hi",
  run_id: "run_1",
  created_at: "2026-11-19T18:00:00Z",
  confirm_action_id: null,
  meta: null,
  ...over,
});

describe("SseParser", () => {
  it("parses events split across reads, with CRLF, comments and multi-line data", () => {
    const p = new SseParser();
    const stream = 'retry: 3000\r\n\r\n: keep-alive\n\nevent: delta\ndata: {"text":"Hel\n\nevent: delta\ndata: {"text":"lo"}\n\nevent: done\ndata: line1\ndata: line2\n\n';
    const events = [];
    // Feed one character at a time: the worst possible network split.
    for (const ch of stream.replace('"Hel\n\n', '"Hel"}\n\n')) events.push(...p.feed(ch));
    expect(events).toEqual([
      { event: "delta", data: '{"text":"Hel"}' },
      { event: "delta", data: '{"text":"lo"}' },
      { event: "done", data: "line1\nline2" },
    ]);
  });

  it("defaults the event name to message", () => {
    expect(new SseParser().feed("data: x\n\n")).toEqual([{ event: "message", data: "x" }]);
  });
});

describe("messagesToTurns", () => {
  it("pairs questions with answers by run and restores offers, confirmations and failures", () => {
    const offer = { action_id: "act_1", tool: "cancel_order", summary: "Cancel WA-1", expires_at: "2099-01-01T00:00:00Z" };
    const turns = messagesToTurns([
      msg({ message_id: "m1", content: "cancel", run_id: "run_1" }),
      msg({ message_id: "m2", role: "assistant", content: "Sure?", run_id: "run_1", meta: meta({ pending_action: offer }) }),
      msg({ message_id: "m3", content: "yes", run_id: "run_2", confirm_action_id: "act_1" }),
      msg({ message_id: "m4", role: "assistant", content: "Done", run_id: "run_2", meta: meta({ run_id: "run_2" }) }),
      msg({ message_id: "m5", content: "again", run_id: "run_3" }),
      msg({ message_id: "m6", role: "assistant", content: "Sorry, it broke", run_id: "run_3", meta: meta({ status: "failed" }) }),
      msg({ message_id: "m7", content: "never answered", run_id: "run_4" }),
      msg({ message_id: "m8", content: "stop me", run_id: "run_5" }),
      msg({ message_id: "m9", role: "assistant", content: "This request was stopped", run_id: "run_5", meta: meta({ status: "cancelled" }) }),
    ]);
    expect(turns.map((t) => [t.id, t.status])).toEqual([
      ["run_1", "complete"],
      ["run_2", "complete"],
      ["run_3", "error"],
      ["run_4", "error"],
      ["run_5", "error"],
    ]);
    expect(turns[0].actionDecision).toBe("confirmed");
    expect(turns[0].ai?.meta?.pending_action).toEqual(offer);
    expect(turns[1].confirmActionId).toBe("act_1");
    expect(turns[2].error).toBe("Sorry, it broke");
    expect(turns[4].stopped).toBe(true);
    expect(turns[4].ai).toBeNull();
  });
});

describe("history summaries", () => {
  const session: SessionOut = {
    session_id: "conv_1",
    customer_id: "C-100005",
    title: null,
    channel: "web_chat",
    status: "active",
    message_count: 2,
    run_count: 1,
    pending_action: { action_id: "act_1", tool: "cancel_order", summary: "x", expires_at: "2099-01-01T00:00:00Z" },
    last_ticket_number: "TKT-100001",
    created_at: "2026-11-19T18:00:00Z",
    last_activity_at: "2026-11-19T18:05:00Z",
  };

  it("marks unopened conversations from the summary", () => {
    const c = sessionToConversation(session);
    expect(c.loaded).toBe(false);
    expect(c.title).toBe("New conversation");
    expect(conversationStatus(c)).toEqual({ needsYou: true, ticket: "TKT-100001" });
  });

  it("hydrate keeps loaded turns and unsent local conversations, drops ones deleted elsewhere", () => {
    const turn: Turn = { id: "t1", human: { id: "h", role: "human", content: "q", createdAt: "" }, ai: null, status: "pending" };
    const state: ChatState = {
      activeId: "gone",
      conversations: [
        { id: "conv_1", title: "Mine", createdAt: "", updatedAt: "2026-11-19T18:05:00Z", turns: [turn], remote: true },
        { id: "new", title: "New", createdAt: "", updatedAt: "2026-11-20T00:00:00Z", turns: [turn], remote: false },
        { id: "gone", title: "Gone", createdAt: "", updatedAt: "", turns: [], remote: true },
      ],
    };
    const next = chatReducer(state, { type: "hydrate", conversations: [sessionToConversation(session)] });
    expect(next.conversations.map((c) => c.id)).toEqual(["new", "conv_1"]);
    expect(next.conversations[1].turns).toEqual([turn]);
    expect(next.activeId).toBeNull();
  });
});

describe("hydrate with a stale list", () => {
  const turn = (status: Turn["status"]): Turn => ({ id: "t", human: { id: "h", role: "human", content: "q", createdAt: "" }, ai: null, status });
  const conv = (id: string, status: Turn["status"], createdAt = "2026-12-01T00:00:00Z"): Conversation => ({
    id, title: id, createdAt, updatedAt: createdAt, turns: [turn(status)], remote: true,
  });

  it("keeps a conversation that is still answering or newer than the list request", () => {
    const state: ChatState = {
      activeId: "streaming",
      conversations: [conv("streaming", "pending"), conv("fresh", "complete", "2026-12-04T10:00:01Z"), conv("old", "complete")],
    };
    const next = chatReducer(state, { type: "hydrate", conversations: [], requestedAt: "2026-12-04T10:00:00Z" });
    expect(next.conversations.map((c) => c.id).sort()).toEqual(["fresh", "streaming"]);
    expect(next.activeId).toBe("streaming");
  });
});

describe("streaming reducer", () => {
  const base = (): ChatState => ({
    activeId: "c",
    conversations: [
      {
        id: "c",
        title: "t",
        createdAt: "",
        updatedAt: "",
        turns: [{ id: "t1", human: { id: "h", role: "human", content: "q", createdAt: "" }, ai: null, status: "pending" }],
      } satisfies Conversation,
    ],
  });

  it("accumulates deltas and progress, then clears them on resolve", () => {
    let s = chatReducer(base(), { type: "runStarted", conversationId: "c", turnId: "t1", runId: "run_9" });
    s = chatReducer(s, { type: "progress", conversationId: "c", turnId: "t1", label: "Looking up your order" });
    s = chatReducer(s, { type: "delta", conversationId: "c", turnId: "t1", text: "Hello " });
    s = chatReducer(s, { type: "delta", conversationId: "c", turnId: "t1", text: "there" });
    let t = s.conversations[0].turns[0];
    expect([t.runId, t.progress, t.draft]).toEqual(["run_9", "Looking up your order", "Hello there"]);
    s = chatReducer(s, { type: "resolve", conversationId: "c", turnId: "t1", now: "", ai: { id: "a", role: "ai", content: "Hello there", createdAt: "" } });
    t = s.conversations[0].turns[0];
    expect([t.status, t.draft, t.progress]).toEqual(["complete", undefined, undefined]);
  });

  it("ignores late deltas after a stop", () => {
    let s = chatReducer(base(), { type: "stop", conversationId: "c", turnId: "t1" });
    s = chatReducer(s, { type: "delta", conversationId: "c", turnId: "t1", text: "late" });
    expect(s.conversations[0].turns[0].draft).toBeUndefined();
  });
});

describe("httpAgentClient", () => {
  afterEach(() => vi.unstubAllGlobals());

  const request: ChatRequest = { customer_id: "C-100005", session_id: "conv_x", message: "hi", confirm_action_id: null, channel: "web_chat" };

  function stubFetch(streamBody: string, status = 200, contentType = "text/event-stream") {
    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith("/auth/dev-token")) return new Response(JSON.stringify({ access_token: "tok", expires_in: 3600 }));
      return new Response(streamBody, { status, headers: { "Content-Type": contentType } });
    });
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  }

  it("streams events into handlers and resolves with the done body", async () => {
    const done = { session_id: "conv_x", run_id: "run_1", status: "completed", message: "Hi there" };
    const fetchMock = stubFetch(
      `retry: 3000\n\nevent: run_started\ndata: {"session_id":"conv_x","run_id":"run_1"}\n\n` +
        `event: progress\ndata: {"step":"tool_call","name":"get_order"}\n\n` +
        `event: delta\ndata: {"text":"Hi "}\n\nevent: delta\ndata: {"text":"there"}\n\nevent: done\ndata: ${JSON.stringify(done)}\n\n`,
    );
    const seen: string[] = [];
    const out = await httpAgentClient.chat(request, [], {
      onStart: (id) => seen.push(`start:${id}`),
      onProgress: (_s, n) => seen.push(`progress:${n}`),
      onDelta: (t) => seen.push(`delta:${t}`),
    });
    expect(out).toEqual(done);
    expect(seen).toEqual(["start:run_1", "progress:get_order", "delta:Hi ", "delta:there"]);
    const [url, init] = fetchMock.mock.calls.at(-1)! as unknown as [string, RequestInit];
    expect(url).toBe("/api/v1/agent/chat/stream");
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer tok");
    expect(JSON.parse(init.body as string)).toEqual(request); // no `context` field: the backend forbids extras
  });

  it("raises the error event as an ApiError", async () => {
    stubFetch(`event: error\ndata: {"error":{"code":"INTERNAL_ERROR","message":"boom","retryable":true}}\n\n`);
    await expect(httpAgentClient.chat(request, [])).rejects.toMatchObject({ code: "INTERNAL_ERROR", retryable: true });
  });

  it("raises a cut-off stream", async () => {
    stubFetch(`event: delta\ndata: {"text":"Hi"}\n\n`);
    await expect(httpAgentClient.chat(request, [])).rejects.toMatchObject({ code: "STREAM_CUT" });
  });

  it("turns a JSON error before the stream into an ApiError", async () => {
    stubFetch(JSON.stringify({ error: { code: "SESSION_NOT_FOUND", message: "Session not found", retryable: false } }), 404, "application/json");
    const error = await httpAgentClient.chat(request, []).catch((e) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(describeError(error)).toBe("This conversation is no longer available. Start a new one.");
  });
});
