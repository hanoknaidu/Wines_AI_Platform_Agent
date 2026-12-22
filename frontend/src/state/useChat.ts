import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import { agentClient } from "../api/agentClient";
import { conversationStore as store } from "../api/conversationStore";
import { ApiError, describeError } from "../api/http";
import { config } from "../config";
import { buildAgentContext } from "../lib/context";
import { newConversationId, newMessageId, newTurnId } from "../lib/ids";
import { progressLabel } from "../lib/progress";
import { classifyReply, openActionTurn, REOPEN_PREFIX } from "../lib/status";
import { clearState, loadState, saveState } from "../lib/storage";
import { titleFromMessage } from "../lib/title";
import { applyUiState, clearUiState, forgetConversation, loadActiveId, saveUiState } from "../lib/uiState";
import { seedConversations } from "../mock/seedConversations";
import type { ActionDecision, ContextMessage, Conversation, Turn } from "../types";
import { chatReducer, type ChatState } from "./conversations";

export type HistoryStatus = "loading" | "ready" | "error";

function initialState(): ChatState {
  if (store.local) return loadState() ?? { conversations: seedConversations(), activeId: null };
  // Backend mode: the list arrives from the API; reopen the conversation that was open.
  return { conversations: [], activeId: loadActiveId() };
}

export interface ChatOptions {
  /** The model to answer with (read at send time); null = the server's default. */
  model?: string | null;
  /** The server refused that model (no longer offered). */
  onModelRejected?: () => void;
}

export function useChat(options: ChatOptions = {}) {
  /** Read when each request starts, so a model picked mid-conversation applies to the next question. */
  const modelOptions = useRef(options);
  modelOptions.current = options;
  const [state, dispatch] = useReducer(chatReducer, undefined, initialState);
  const [historyStatus, setHistoryStatus] = useState<HistoryStatus>(store.local ? "ready" : "loading");
  const stateRef = useRef(state);
  stateRef.current = state;
  /** In-flight requests by turn ID, so deleting a conversation can cancel them. */
  const inFlight = useRef(new Map<string, AbortController>());
  /** Conversations whose turns are being fetched. */
  const loading = useRef(new Set<string>());
  /** send() and decideAction() call each other; the ref breaks the cycle. */
  const decideRef = useRef<(conversationId: string, turn: Turn, decision: ActionDecision, typed?: string) => void>(() => {});

  useEffect(() => {
    if (store.local) saveState(state.conversations, state.activeId);
    else saveUiState(state.conversations, state.activeId);
  }, [state]);

  useEffect(() => {
    const controllers = inFlight.current;
    return () => controllers.forEach((c) => c.abort());
  }, []);

  /** Backend mode: (re)loads the history list. */
  const refreshHistory = useCallback(async () => {
    if (store.local) return;
    setHistoryStatus("loading");
    try {
      const requestedAt = new Date().toISOString();
      dispatch({ type: "hydrate", conversations: await store.list(), requestedAt });
      setHistoryStatus("ready");
    } catch {
      setHistoryStatus("error");
    }
  }, []);

  useEffect(() => {
    void refreshHistory();
  }, [refreshHistory]);

  /** Fetches a listed conversation's turns the first time it is opened. */
  const loadConversation = useCallback(async (conversationId: string) => {
    if (store.local || loading.current.has(conversationId)) return;
    loading.current.add(conversationId);
    try {
      const turns = await store.load(conversationId);
      dispatch({ type: "loaded", conversationId, turns: applyUiState(conversationId, turns) });
    } catch (error) {
      dispatch({ type: "loadFailed", conversationId, error: describeError(error) });
    } finally {
      loading.current.delete(conversationId);
    }
  }, []);

  const active = useMemo(
    () => state.conversations.find((c) => c.id === state.activeId) ?? null,
    [state.conversations, state.activeId],
  );

  useEffect(() => {
    if (active && active.loaded === false && !active.loadError) void loadConversation(active.id);
  }, [active, loadConversation]);

  const run = useCallback(async (conversationId: string, turn: Turn, context: ContextMessage[]) => {
    const controller = new AbortController();
    inFlight.current.set(turn.id, controller);
    try {
      // The backend needs the conversation before its first question.
      const conversation = stateRef.current.conversations.find((c) => c.id === conversationId);
      if (!store.local && conversation?.remote !== true) {
        await store.create(conversationId, conversation?.title ?? titleFromMessage(turn.human.content));
        dispatch({ type: "markRemote", conversationId });
      }
      const response = await agentClient.chat(
        {
          customer_id: config.customerId,
          session_id: conversationId,
          message: turn.human.content,
          confirm_action_id: turn.confirmActionId ?? null,
          channel: config.channel,
          model: modelOptions.current.model ?? null,
        },
        context,
        {
          onStart: (runId) => dispatch({ type: "runStarted", conversationId, turnId: turn.id, runId }),
          onProgress: (step, name) =>
            dispatch({ type: "progress", conversationId, turnId: turn.id, label: progressLabel(step, name) }),
          onDelta: (text) => dispatch({ type: "delta", conversationId, turnId: turn.id, text }),
        },
        controller.signal,
      );
      if (controller.signal.aborted) return;
      if (response.status === "failed") {
        dispatch({ type: "fail", conversationId, turnId: turn.id, error: response.message || "SipGuide couldn't finish that answer." });
        return;
      }
      const { message, session_id: _session, ...meta } = response;
      const now = new Date().toISOString();
      dispatch({
        type: "resolve",
        conversationId,
        turnId: turn.id,
        now,
        ai: { id: newMessageId(), role: "ai", content: message, createdAt: now, meta },
      });
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      if (error instanceof ApiError && error.code === "MODEL_NOT_SUPPORTED") modelOptions.current.onModelRejected?.();
      dispatch({ type: "fail", conversationId, turnId: turn.id, error: describeError(error) });
    } finally {
      inFlight.current.delete(turn.id);
    }
  }, []);

  /** Stops any answer still pending in a conversation. */
  const stop = useCallback((conversationId: string) => {
    const conversation = stateRef.current.conversations.find((c) => c.id === conversationId);
    conversation?.turns
      .filter((t) => t.status === "pending")
      .forEach((t) => {
        inFlight.current.get(t.id)?.abort();
        dispatch({ type: "stop", conversationId, turnId: t.id });
      });
  }, []);

  /**
   * Sends a message into a conversation, creating it when `conversationId` is new.
   * While an offer is open, a typed unambiguous "yes" or "no" answers it (the
   * backend accepts the same); any other message moves on and closes it. A
   * casual yes ("ok, …") to an irreversible offer is held back: returns "held".
   * `interrupt` stops a pending answer first instead of refusing to send.
   */
  const send = useCallback(
    (
      text: string,
      options: { conversationId?: string | null; confirmActionId?: string; fromDecision?: boolean; interrupt?: boolean } = {},
    ): "sent" | "held" | "ignored" => {
      const content = text.trim().slice(0, config.maxMessageLength);
      if (!content) return "ignored";
      const current = stateRef.current;
      // The restored active ID only counts once its conversation is on screen; before the
      // history list arrives the customer sees (and means) a new conversation.
      const shownId = current.conversations.some((c) => c.id === current.activeId) ? current.activeId : null;
      const conversationId = options.conversationId ?? shownId ?? newConversationId();
      const conversation = current.conversations.find((c) => c.id === conversationId);
      // Its earlier turns are still loading: an answer now would miss them (and any open offer).
      if (conversation?.loaded === false) return "ignored";
      if (conversation?.turns.some((t) => t.status === "pending")) {
        if (!options.interrupt) return "ignored";
        stop(conversationId);
      }

      if (!options.fromDecision && !options.confirmActionId && conversation) {
        const offer = openActionTurn(conversation);
        if (offer) {
          const reply = classifyReply(content);
          if (reply === "hold") return "held";
          if (reply !== "other") {
            decideRef.current(conversationId, offer, reply === "confirm" ? "confirmed" : "declined", content);
            return "sent";
          }
        }
      }

      const now = new Date().toISOString();
      const turn: Turn = {
        id: newTurnId(),
        human: { id: newMessageId(), role: "human", content, createdAt: now },
        ai: null,
        status: "pending",
        confirmActionId: options.confirmActionId ?? null,
      };
      const context = conversation ? buildAgentContext(conversation, config.contextTurnLimit) : [];
      dispatch({ type: "send", conversationId, turn, now });
      void run(conversationId, turn, context);
      return "sent";
    },
    [run, stop],
  );

  const retry = useCallback(
    (conversationId: string, turnId: string) => {
      const conversation = stateRef.current.conversations.find((c) => c.id === conversationId);
      const index = conversation?.turns.findIndex((t) => t.id === turnId) ?? -1;
      if (!conversation || index < 0) return;
      const earlier: Conversation = { ...conversation, turns: conversation.turns.slice(0, index) };
      dispatch({ type: "retry", conversationId, turnId });
      void run(conversationId, conversation.turns[index], buildAgentContext(earlier, config.contextTurnLimit));
    },
    [run],
  );

  /** Answers a proposed action, with the button's words or the customer's own typed reply. */
  const decideAction = useCallback(
    (conversationId: string, turn: Turn, decision: ActionDecision, typed?: string) => {
      const action = turn.ai?.meta?.pending_action;
      if (!action || turn.actionDecision) return;
      dispatch({ type: "decideAction", conversationId, turnId: turn.id, decision });
      if (decision === "confirmed") {
        const text = typed ?? `Yes, go ahead: ${action.summary.charAt(0).toLowerCase()}${action.summary.slice(1)}.`;
        send(text, { conversationId, confirmActionId: action.action_id, fromDecision: true });
      } else {
        send(typed ?? "Not now, thanks.", { conversationId, fromDecision: true });
      }
    },
    [send],
  );
  decideRef.current = decideAction;

  /**
   * A closed or expired offer can't simply be reopened: the request goes to the
   * team as a ticket, and nothing happens until they approve it.
   */
  const requestReopen = useCallback(
    (conversationId: string, turn: Turn) => {
      const action = turn.ai?.meta?.pending_action;
      if (!action || turn.reopenRequested) return;
      dispatch({ type: "requestReopen", conversationId, turnId: turn.id });
      send(`${REOPEN_PREFIX} ${action.summary}.`, { conversationId, fromDecision: true, interrupt: true });
    },
    [send],
  );

  const select = useCallback((conversationId: string | null) => dispatch({ type: "select", conversationId }), []);

  /** Tries a failed conversation load again. */
  const reload = useCallback(
    (conversationId: string) => {
      dispatch({ type: "loadFailed", conversationId, error: "" });
      void loadConversation(conversationId);
    },
    [loadConversation],
  );

  const remove = useCallback(
    (conversationId: string) => {
      const conversation = stateRef.current.conversations.find((c) => c.id === conversationId);
      conversation?.turns.forEach((t) => inFlight.current.get(t.id)?.abort());
      dispatch({ type: "delete", conversationId });
      if (store.local) return;
      forgetConversation(conversationId);
      // Not on the server yet (its first question never got through): nothing to delete there.
      if (conversation?.remote === false) return;
      // On failure, show the server's list again rather than pretend it's gone.
      store.remove(conversationId).catch(() => void refreshHistory());
    },
    [refreshHistory],
  );

  const clearAll = useCallback(() => {
    inFlight.current.forEach((c) => c.abort());
    dispatch({ type: "clearAll" });
    if (store.local) {
      clearState();
      return;
    }
    clearUiState();
    store.clear().catch(() => void refreshHistory());
  }, [refreshHistory]);

  return {
    conversations: state.conversations,
    active,
    historyStatus,
    refreshHistory,
    reload,
    send,
    stop,
    retry,
    decideAction,
    requestReopen,
    select,
    remove,
    clearAll,
  };
}
