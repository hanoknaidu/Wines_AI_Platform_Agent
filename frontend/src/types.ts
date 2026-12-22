/**
 * Domain model for the chat UI.
 *
 * Conversation ─┬─ id (Conversation ID, also sent to the backend as `session_id`)
 *               ├─ title (generated from the first human message)
 *               └─ turns[] (ordered)
 *                    ├─ human: Message (own Message ID)
 *                    └─ ai:    Message | null (own Message ID; null while the agent is working)
 */

// ---------------------------------------------------------------------------
// Backend contract: mirrors app/schemas/agent.py (snake_case JSON on the wire)
// ---------------------------------------------------------------------------

export interface IntentOut {
  name: string;
  confidence: number;
}

export interface KbSource {
  id: string;
  title: string;
  section: string;
}

export interface PendingActionOut {
  action_id: string;
  tool: string;
  summary: string;
  expires_at: string;
}

/** What a confirmed action did (app/agent/service.py _executed_out). */
export interface ExecutedActionOut {
  action_id: string;
  tool: string;
  ok: boolean;
  /** order_id, rma_number, refund_id, amount (decimal string), ticket_number, status */
  references: Record<string, string | number | null>;
}

export interface EscalationOut {
  ticket_number: string | null;
  priority: string | null;
  reason_code: string | null;
}

/** POST /api/v1/agent/chat request body. */
export interface ChatRequest {
  customer_id: string;
  session_id: string;
  message: string;
  confirm_action_id: string | null;
  channel: "web_chat" | "mobile_app" | "sms";
  /** A model ID from GET /agent/models; null = the server's default. */
  model?: string | null;
}

/** POST /api/v1/agent/chat response body. */
export interface ChatResponse {
  session_id: string;
  run_id: string;
  status: "completed" | "failed" | "cancelled";
  message: string;
  intent: IntentOut | null;
  tools_used: string[];
  kb_sources: KbSource[];
  pending_action: PendingActionOut | null;
  requires_confirmation: boolean;
  executed_action: ExecutedActionOut | null;
  escalation: EscalationOut | null;
  llm_provider: string;
  /** The model that answered (null for older runs). */
  model?: string | null;
  /** done | iteration_limit | model_error | refused | truncated | compliance | timeout | error */
  stop_reason?: string | null;
  duration_ms: number;
}

/** GET /api/v1/agent/models item: a model the customer may choose. */
export interface ModelOut {
  id: string;
  label: string;
  /** anthropic | openai | ollama | rule_based */
  provider: string;
  context_window: number;
  default: boolean;
}

/** GET /api/v1/agent/models: only models that are approved and whose provider key is set. */
export interface ModelsOut {
  default_model: string | null;
  models: ModelOut[];
}

/** GET/POST /api/v1/agent/sessions: one conversation as the backend stores it. */
export interface SessionOut {
  session_id: string;
  customer_id: string;
  title: string | null;
  channel: string;
  status: string;
  message_count: number;
  run_count: number;
  pending_action: PendingActionOut | null;
  last_ticket_number: string | null;
  created_at: string;
  last_activity_at: string;
}

/** GET /api/v1/agent/sessions/{id}/messages item. `meta` is set on assistant messages. */
export interface MessageOut {
  message_id: string;
  role: "user" | "assistant";
  content: string;
  run_id: string | null;
  created_at: string;
  confirm_action_id: string | null;
  meta: AgentMeta | null;
}

export interface Page<T> {
  items: T[];
  page: number;
  page_size: number;
  total: number;
  has_more: boolean;
}

/** The error envelope every API error uses (app/core/errors.py). */
export interface ErrorEnvelope {
  error: { code: string; message: string; retryable: boolean; request_id?: string | null; details?: Record<string, unknown> };
}

/** One prior message, in order, handed to the agent as conversation context. */
export interface ContextMessage {
  message_id: string;
  role: "user" | "assistant";
  content: string;
}

// ---------------------------------------------------------------------------
// Frontend state
// ---------------------------------------------------------------------------

/** Agent metadata kept on an AI message (everything in ChatResponse except the text). */
export type AgentMeta = Omit<ChatResponse, "message" | "session_id">;

export interface Message {
  id: string;
  role: "human" | "ai";
  content: string;
  createdAt: string;
  /** Only on AI messages. */
  meta?: AgentMeta;
}

export type TurnStatus = "pending" | "complete" | "error";

/** What the customer did with an action the agent proposed in this turn. */
export type ActionDecision = "confirmed" | "declined";

export interface Turn {
  /** turn_<hex> while new; the backend run_id once the conversation is loaded from the server. */
  id: string;
  /** The backend run that answered this turn (known once the stream starts). */
  runId?: string;
  /** The answer so far, while it streams in. */
  draft?: string;
  /** What the agent is doing right now ("Looking up your order"), while pending. */
  progress?: string;
  human: Message;
  ai: Message | null;
  status: TurnStatus;
  error?: string;
  /** The customer stopped this answer before it arrived. */
  stopped?: boolean;
  /** Set when this turn's human message confirms an action proposed in an earlier turn. */
  confirmActionId?: string | null;
  /** The customer asked the team to review reopening this turn's closed or expired offer. */
  reopenRequested?: boolean;
  /** Set on a turn whose AI message proposed an action, once the customer answers it. */
  actionDecision?: ActionDecision;
}

/** What the history list knows about a conversation before its messages are loaded. */
export interface ConversationSummary {
  pendingAction: PendingActionOut | null;
  ticket: string | null;
  messageCount: number;
}

export interface Conversation {
  id: string;
  title: string;
  createdAt: string;
  updatedAt: string;
  turns: Turn[];
  /** false = only the summary came from the server; the turns load when it is opened. Absent = loaded. */
  loaded?: boolean;
  /** Set while (or after) loading the turns failed. */
  loadError?: string;
  /** true once the backend has the conversation (created or listed). */
  remote?: boolean;
  summary?: ConversationSummary;
}
