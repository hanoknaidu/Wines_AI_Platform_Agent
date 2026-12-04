import { config } from "../config";
import { mockChat } from "../mock/mockAgent";
import type { ChatRequest, ChatResponse, ContextMessage, ErrorEnvelope } from "../types";
import { ApiError, apiFetch } from "./http";
import { readSse } from "./sse";

/** Live updates while an answer is being produced. */
export interface StreamHandlers {
  /** The backend opened a run for this question. */
  onStart?: (runId: string) => void;
  /** A tool call or KB lookup finished (tool name only). */
  onProgress?: (step: string, name: string | null) => void;
  /** The next piece of the answer text. */
  onDelta?: (text: string) => void;
}

/**
 * The one seam between the UI and the agent.
 *
 * `chat` resolves with the full ChatResponse once the answer is done, calling
 * the handlers as it streams. `context` (earlier turns, oldest first) is used by
 * the mock only: the backend rebuilds context from the session's stored
 * messages, and its ChatRequest forbids extra fields.
 */
export interface AgentClient {
  chat(request: ChatRequest, context: ContextMessage[], handlers?: StreamHandlers, signal?: AbortSignal): Promise<ChatResponse>;
}

/** POST /api/v1/agent/chat/stream (Server-Sent Events). */
export const httpAgentClient: AgentClient = {
  async chat(request, _context, handlers = {}, signal) {
    const response = await apiFetch("/agent/chat/stream", {
      method: "POST",
      headers: { Accept: "text/event-stream" },
      body: JSON.stringify(request),
      signal,
    });
    if (!response.body) throw new ApiError(0, "NO_STREAM", "SipGuide couldn't read the answer.", true);

    for await (const { event, data } of readSse(response.body)) {
      const payload = JSON.parse(data);
      switch (event) {
        case "run_started":
          handlers.onStart?.(payload.run_id);
          break;
        case "progress":
          handlers.onProgress?.(payload.step, payload.name ?? null);
          break;
        case "delta":
          handlers.onDelta?.(payload.text);
          break;
        case "done":
          return payload as ChatResponse;
        case "error":
          throw ApiError.fromEnvelope(500, payload as ErrorEnvelope);
      }
    }
    throw new ApiError(0, "STREAM_CUT", "The answer was cut off before it finished.", true);
  },
};

/** Phase 1 mock, streamed word by word so the UI behaves the same offline. */
export const mockAgentClient: AgentClient = {
  async chat(request, context, handlers = {}, signal) {
    const response = await mockChat(request, context, signal);
    handlers.onStart?.(response.run_id);
    for (const piece of response.message.match(/\S+\s*|\s+/g) ?? []) {
      handlers.onDelta?.(piece);
      await new Promise((resolve) => setTimeout(resolve, 12));
      if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
    }
    return response;
  },
};

export const agentClient: AgentClient = config.useMockAgent ? mockAgentClient : httpAgentClient;
