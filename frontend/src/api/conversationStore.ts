/**
 * Where conversations live.
 *
 * Backend mode (default): the FastAPI agent sessions API is the source of
 * truth. The history list, each conversation's turns, create and delete all go
 * through it; the browser keeps only UI choices (see lib/uiState.ts).
 *
 * Mock mode (VITE_USE_MOCK=true): the Phase 1 behaviour, everything in
 * localStorage (lib/storage.ts).
 */
import { config } from "../config";
import { clearState, loadState } from "../lib/storage";
import { seedConversations } from "../mock/seedConversations";
import type { Conversation, MessageOut, Page, SessionOut, Turn } from "../types";
import { apiJson } from "./http";

export interface ConversationStore {
  /** true = the store saves full conversations in the browser itself. */
  readonly local: boolean;
  /** Newest first. Backend conversations come back unloaded (summary only). */
  list(signal?: AbortSignal): Promise<Conversation[]>;
  /** A conversation's turns, oldest first. */
  load(id: string, signal?: AbortSignal): Promise<Turn[]>;
  create(id: string, title: string): Promise<void>;
  remove(id: string): Promise<void>;
  clear(): Promise<void>;
}

const PAGE_SIZE = 100;

export function sessionToConversation(s: SessionOut): Conversation {
  return {
    id: s.session_id,
    title: s.title ?? "New conversation",
    createdAt: s.created_at,
    updatedAt: s.last_activity_at,
    turns: [],
    loaded: false,
    remote: true,
    summary: { pendingAction: s.pending_action, ticket: s.last_ticket_number, messageCount: s.message_count },
  };
}

/**
 * Stored messages → turns. A user message opens a turn; the assistant message
 * from the same run answers it. A run that failed comes back as an error turn,
 * and a question with no saved answer (the run never finished) as an error too.
 * A run cancelled because the customer pressed Stop comes back as a stopped turn.
 */
export function messagesToTurns(messages: MessageOut[]): Turn[] {
  const turns: Turn[] = [];
  for (const m of messages) {
    if (m.role === "user") {
      turns.push({
        id: m.run_id ?? m.message_id,
        runId: m.run_id ?? undefined,
        human: { id: m.message_id, role: "human", content: m.content, createdAt: m.created_at },
        ai: null,
        status: "error",
        error: "This answer didn't finish.",
        confirmActionId: m.confirm_action_id,
      });
      continue;
    }
    const turn = [...turns].reverse().find((t) => t.runId === m.run_id && t.ai === null);
    if (!turn) continue;
    if (m.meta?.status === "failed") {
      turn.error = m.content;
      continue;
    }
    if (m.meta?.status === "cancelled") {
      turn.status = "error";
      turn.error = "You stopped this answer.";
      turn.stopped = true;
      continue;
    }
    turn.ai = { id: m.message_id, role: "ai", content: m.content, createdAt: m.created_at, meta: m.meta ?? undefined };
    turn.status = "complete";
    turn.error = undefined;
  }
  // An offer counts as confirmed once a later message confirmed it by ID.
  for (const t of turns) {
    const actionId = t.ai?.meta?.pending_action?.action_id;
    if (actionId && turns.some((later) => later.confirmActionId === actionId)) t.actionDecision = "confirmed";
  }
  return turns;
}

async function allPages<T>(path: string, limit: number, signal?: AbortSignal): Promise<T[]> {
  const items: T[] = [];
  for (let page = 1; items.length < limit; page++) {
    const sep = path.includes("?") ? "&" : "?";
    const result = await apiJson<Page<T>>(`${path}${sep}page=${page}&page_size=${PAGE_SIZE}`, { signal });
    items.push(...result.items);
    if (!result.has_more) break;
  }
  return items.slice(0, limit);
}

export const apiConversationStore: ConversationStore = {
  local: false,
  async list(signal) {
    const sessions = await allPages<SessionOut>("/agent/sessions", config.historyLimit, signal);
    return sessions.map(sessionToConversation);
  },
  async load(id, signal) {
    const messages = await allPages<MessageOut>(`/agent/sessions/${encodeURIComponent(id)}/messages`, 10_000, signal);
    return messagesToTurns(messages);
  },
  async create(id, title) {
    await apiJson<SessionOut>("/agent/sessions", {
      method: "POST",
      body: JSON.stringify({ session_id: id, title, channel: config.channel }),
    });
  },
  async remove(id) {
    await apiJson<void>(`/agent/sessions/${encodeURIComponent(id)}`, { method: "DELETE" });
  },
  async clear() {
    await apiJson<{ deleted: number }>("/agent/sessions", { method: "DELETE" });
  },
};

export const localConversationStore: ConversationStore = {
  local: true,
  async list() {
    return loadState()?.conversations ?? seedConversations();
  },
  async load(id) {
    return loadState()?.conversations.find((c) => c.id === id)?.turns ?? [];
  },
  async create() {},
  async remove() {},
  async clear() {
    clearState();
  },
};

export const conversationStore: ConversationStore = config.useMockAgent ? localConversationStore : apiConversationStore;
