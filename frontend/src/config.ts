/** App-wide settings. Change the brand here; nothing else hard-codes it. */
const env = import.meta.env;

export const config = {
  appName: "SipGuide AI",
  /**
   * true = answer from the local mock agent and keep history in localStorage (Phase 1).
   * Default false: talk to the FastAPI backend. Set VITE_USE_MOCK=true to work offline.
   */
  useMockAgent: env.VITE_USE_MOCK === "true",
  /** Backend origin. Empty = same origin; `npm run dev` proxies /api to the backend (vite.config.ts). */
  apiBaseUrl: (env.VITE_API_BASE_URL ?? "").replace(/\/$/, ""),
  apiPrefix: "/api/v1",
  /**
   * Fictional seed customer (C-100005, Aisha) until sign-in lands. In dev the
   * frontend gets this customer's token from POST /auth/dev-token.
   */
  customerId: "C-100005",
  customerFirstName: "Aisha",
  channel: "web_chat" as const,
  /** Mirrors ChatRequest.message max_length in app/schemas/agent.py. */
  maxMessageLength: 4000,
  /**
   * Human support hours, from the KB business profile (9:00 am – 9:00 pm ET, 7 days).
   * Phase 2: read them (and holiday exceptions) from get_store_info instead.
   */
  supportHours: { open: 9, close: 21, timeZone: "America/New_York" },
  /** Number of earlier turns sent to the agent as context. */
  contextTurnLimit: 10,
  /** Shows conversation / turn / message IDs under each turn. On in dev builds only. */
  showDebugDetails: import.meta.env.DEV,
  storageKey: "sipguide.conversations.v1",
  /** Backend mode: only UI choices (offer answered, reopen asked) and the open conversation. */
  uiStateKey: "sipguide.ui.v1",
  /** The model chosen in the prompt bar (backend mode only). */
  modelKey: "sipguide.model.v1",
  /** Most conversations the history list loads. */
  historyLimit: 200,
};
