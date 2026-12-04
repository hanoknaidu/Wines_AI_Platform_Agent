/**
 * Backend mode keeps only the customer's UI choices in the browser, keyed by
 * conversation and run so they survive a reload: whether an offer was answered
 * ("declined" can't be read back from the server) or sent for a reopen review,
 * and which conversation was open.
 */
import { config } from "../config";
import type { ActionDecision, Conversation, Turn } from "../types";

interface TurnFlags {
  decision?: ActionDecision;
  reopen?: boolean;
}

interface UiState {
  version: 1;
  activeId: string | null;
  turns: Record<string, TurnFlags>;
}

const key = (conversationId: string, turn: Turn) => `${conversationId}:${turn.runId ?? turn.id}`;

function read(): UiState {
  try {
    const parsed = JSON.parse(localStorage.getItem(config.uiStateKey) ?? "null") as UiState | null;
    if (parsed?.version === 1 && parsed.turns) return parsed;
  } catch {
    /* fall through */
  }
  return { version: 1, activeId: null, turns: {} };
}

export function loadActiveId(): string | null {
  return read().activeId;
}

/** Saves the flags of every loaded conversation (merged with flags saved earlier). */
export function saveUiState(conversations: Conversation[], activeId: string | null): void {
  const turns: Record<string, TurnFlags> = { ...read().turns };
  for (const c of conversations) {
    for (const t of c.turns) {
      const flags: TurnFlags = {};
      if (t.actionDecision) flags.decision = t.actionDecision;
      if (t.reopenRequested) flags.reopen = true;
      if (flags.decision || flags.reopen) turns[key(c.id, t)] = flags;
    }
  }
  write({ version: 1, activeId, turns });
}

/** Drops a deleted conversation's flags. */
export function forgetConversation(conversationId: string): void {
  const state = read();
  const prefix = `${conversationId}:`;
  const turns = Object.fromEntries(Object.entries(state.turns).filter(([k]) => !k.startsWith(prefix)));
  write({ ...state, activeId: state.activeId === conversationId ? null : state.activeId, turns });
}

function write(state: UiState): void {
  try {
    localStorage.setItem(config.uiStateKey, JSON.stringify(state));
  } catch {
    /* storage full or blocked: choices last for this visit only */
  }
}

/** Puts saved choices back on turns loaded from the server. */
export function applyUiState(conversationId: string, turns: Turn[]): Turn[] {
  const saved = read().turns;
  return turns.map((t) => {
    const flags = saved[key(conversationId, t)];
    if (!flags) return t;
    return { ...t, actionDecision: t.actionDecision ?? flags.decision, reopenRequested: t.reopenRequested || flags.reopen };
  });
}

export function clearUiState(): void {
  try {
    localStorage.removeItem(config.uiStateKey);
  } catch {
    /* ignore */
  }
}
