import { titleFromMessage } from "../lib/title";
import type { ActionDecision, Conversation, Message, Turn } from "../types";

export interface ChatState {
  conversations: Conversation[];
  /** null = the "new conversation" screen. A conversation is only created when its first message is sent. */
  activeId: string | null;
}

export type ChatAction =
  | { type: "send"; conversationId: string; turn: Turn; now: string }
  | { type: "resolve"; conversationId: string; turnId: string; ai: Message; now: string }
  | { type: "fail"; conversationId: string; turnId: string; error: string }
  | { type: "retry"; conversationId: string; turnId: string }
  | { type: "stop"; conversationId: string; turnId: string }
  | { type: "requestReopen"; conversationId: string; turnId: string }
  | { type: "decideAction"; conversationId: string; turnId: string; decision: ActionDecision }
  | { type: "runStarted"; conversationId: string; turnId: string; runId: string }
  | { type: "progress"; conversationId: string; turnId: string; label: string }
  | { type: "delta"; conversationId: string; turnId: string; text: string }
  | { type: "hydrate"; conversations: Conversation[]; requestedAt?: string }
  | { type: "loaded"; conversationId: string; turns: Turn[] }
  | { type: "loadFailed"; conversationId: string; error: string }
  | { type: "markRemote"; conversationId: string }
  | { type: "select"; conversationId: string | null }
  | { type: "delete"; conversationId: string }
  | { type: "clearAll" };

export const emptyState: ChatState = { conversations: [], activeId: null };

function updateConversation(state: ChatState, id: string, fn: (c: Conversation) => Conversation): ChatState {
  return { ...state, conversations: state.conversations.map((c) => (c.id === id ? fn(c) : c)) };
}

function updateTurn(c: Conversation, turnId: string, fn: (t: Turn) => Turn): Conversation {
  return { ...c, turns: c.turns.map((t) => (t.id === turnId ? fn(t) : t)) };
}

export function chatReducer(state: ChatState, action: ChatAction): ChatState {
  switch (action.type) {
    case "send": {
      const existing = state.conversations.find((c) => c.id === action.conversationId);
      if (!existing) {
        const created: Conversation = {
          id: action.conversationId,
          title: titleFromMessage(action.turn.human.content),
          createdAt: action.now,
          updatedAt: action.now,
          turns: [action.turn],
          remote: false,
        };
        return { conversations: [created, ...state.conversations], activeId: created.id };
      }
      return {
        ...updateConversation(state, existing.id, (c) => ({ ...c, turns: [...c.turns, action.turn], updatedAt: action.now })),
        activeId: existing.id,
      };
    }

    case "resolve":
      return updateConversation(state, action.conversationId, (c) => ({
        ...updateTurn(c, action.turnId, (t) => ({
          ...t,
          ai: action.ai,
          status: "complete",
          error: undefined,
          draft: undefined,
          progress: undefined,
        })),
        updatedAt: action.now,
      }));

    case "fail":
      return updateConversation(state, action.conversationId, (c) =>
        updateTurn(c, action.turnId, (t) => ({ ...t, status: "error", error: action.error, draft: undefined, progress: undefined })),
      );

    case "retry":
      return updateConversation(state, action.conversationId, (c) =>
        updateTurn(c, action.turnId, (t) => ({
          ...t,
          status: "pending",
          error: undefined,
          stopped: undefined,
          draft: undefined,
          progress: undefined,
        })),
      );

    case "stop":
      return updateConversation(state, action.conversationId, (c) =>
        updateTurn(c, action.turnId, (t) =>
          t.status === "pending"
            ? { ...t, status: "error", error: "You stopped this answer.", stopped: true, draft: undefined, progress: undefined }
            : t,
        ),
      );

    case "requestReopen":
      return updateConversation(state, action.conversationId, (c) =>
        updateTurn(c, action.turnId, (t) => ({ ...t, reopenRequested: true })),
      );

    case "decideAction":
      return updateConversation(state, action.conversationId, (c) =>
        updateTurn(c, action.turnId, (t) => ({ ...t, actionDecision: action.decision })),
      );

    case "runStarted":
      return updateConversation(state, action.conversationId, (c) =>
        updateTurn(c, action.turnId, (t) => (t.status === "pending" ? { ...t, runId: action.runId } : t)),
      );

    case "progress":
      return updateConversation(state, action.conversationId, (c) =>
        updateTurn(c, action.turnId, (t) => (t.status === "pending" ? { ...t, progress: action.label } : t)),
      );

    case "delta":
      return updateConversation(state, action.conversationId, (c) =>
        updateTurn(c, action.turnId, (t) => (t.status === "pending" ? { ...t, draft: (t.draft ?? "") + action.text } : t)),
      );

    case "hydrate":
      return hydrate(state, action.conversations, action.requestedAt);

    case "loaded":
      return updateConversation(state, action.conversationId, (c) => {
        // Turns already on screen win over their stored copies (a run still streaming
        // is stored without its answer); the stored history goes first.
        const onScreen = new Set(c.turns.map((t) => t.runId).filter(Boolean));
        const stored = action.turns.filter((t) => !t.runId || !onScreen.has(t.runId));
        return { ...c, turns: [...stored, ...c.turns], loaded: true, loadError: undefined };
      });

    case "loadFailed":
      return updateConversation(state, action.conversationId, (c) => ({ ...c, loadError: action.error }));

    case "markRemote":
      return updateConversation(state, action.conversationId, (c) => ({ ...c, remote: true }));

    case "select":
      return { ...state, activeId: action.conversationId };

    case "delete": {
      const conversations = state.conversations.filter((c) => c.id !== action.conversationId);
      return { conversations, activeId: state.activeId === action.conversationId ? null : state.activeId };
    }

    case "clearAll":
      return emptyState;
  }
}

/**
 * Merges the server's history list into local state. A conversation already
 * loaded here keeps its turns (they may be newer than the list). One missing
 * from the list stays if it hasn't reached the server yet, is still answering,
 * or was started after the list was requested (the list is just stale);
 * anything else the server no longer has (deleted elsewhere) goes.
 */
function hydrate(state: ChatState, fromServer: Conversation[], requestedAt?: string): ChatState {
  const byId = new Map(state.conversations.map((c) => [c.id, c]));
  const merged: Conversation[] = fromServer.map((s) => {
    const local = byId.get(s.id);
    if (!local || local.loaded === false) return s;
    return { ...local, remote: true, summary: s.summary, title: local.title || s.title };
  });
  const serverIds = new Set(fromServer.map((c) => c.id));
  const localOnly = state.conversations.filter(
    (c) =>
      !serverIds.has(c.id) &&
      (c.remote === false ||
        c.turns.some((t) => t.status === "pending") ||
        (requestedAt !== undefined && c.createdAt >= requestedAt)),
  );
  const conversations = [...localOnly, ...merged].sort((a, b) => b.updatedAt.localeCompare(a.updatedAt));
  const activeId = conversations.some((c) => c.id === state.activeId) ? state.activeId : null;
  return { conversations, activeId };
}
