# SipGuide AI — chat frontend

The customer-support chat UI for the store. React 19 + Vite + TypeScript. It runs against the FastAPI backend in the repo root: conversations live on the server, and answers stream in over Server-Sent Events.

## Run

```bash
# 1. the backend (repo root), on :8000 — see the root README
uvicorn app.main:app --reload

# 2. the UI
cd frontend
npm install
npm run dev        # http://localhost:5173, proxies /api → http://localhost:8000
npm test           # unit tests (Vitest)
npm run build      # typecheck + production build into dist/
```

| Variable | Default | Use |
|---|---|---|
| `VITE_API_PROXY_TARGET` | `http://localhost:8000` | Where `npm run dev` / `npm run preview` proxy `/api` |
| `VITE_API_BASE_URL` | empty (same origin) | Backend origin for a build served elsewhere (add it to the backend's `CORS_ORIGINS`) |
| `VITE_USE_MOCK` | `false` | `true` = Phase 1 mode: local mock agent, history in localStorage, no backend |

**Sign-in.** There is none yet. The app asks the backend's dev-only `POST /api/v1/auth/dev-token` for seed customer **C-100005** (`config.customerId`), keeps the token in memory and fetches a new one on a 401. `src/api/auth.ts` is the one place to swap in a real identity provider.

## Backend integration

| UI | API |
|---|---|
| History list (on load, newest first) | `GET /agent/sessions` (paged) |
| Open a conversation | `GET /agent/sessions/{id}/messages` (paged; loaded the first time it's opened) |
| First message of a new conversation | `POST /agent/sessions` with the client's `conv_…` ID and title, then the stream |
| Send / confirm / retry | `POST /agent/chat/stream`: `run_started` → `progress` (the pending line says what it's checking) → `delta` (the answer appears as it arrives) → `done` |
| Delete one / Clear history | `DELETE /agent/sessions/{id}` / `DELETE /agent/sessions` |

- **Source of truth.** The server holds conversations, turns and their metadata (offers, receipts, tickets, failures). The browser keeps only what the server can't know (`src/lib/uiState.ts`): which offers were declined or sent for a reopen review, and which conversation was open.
- **Context.** The backend rebuilds context from the session's stored messages, so the HTTP client doesn't send `context` (`ChatRequest` forbids extra fields). The mock still uses it.
- **Stop.** Stop closes the stream, but the run finishes on the server and is saved (a confirmed cancellation is never cut off). After a reload, a stopped turn shows the answer the server saved.
- **Redaction.** The backend stores messages PII-redacted. After a reload, an email or phone number you typed comes back masked.
- **Errors.** API errors keep the backend's envelope (`{error: {code, message, retryable}}`); `src/api/http.ts` turns rate limits, missing sessions and network failures into plain words on the failed turn.

## What it does

- **Sidebar** with conversation history, grouped Today / Yesterday / Previous 7 days / Older. Delete one conversation (with an inline confirmation) or clear everything.
- **Chat window** with multi-turn conversations. Under each AI answer, a status byline shows a verdict when one applies (**Needs you**, **Resolved**, **With our team**), the topic, the time and the KB guides it used.
- **Proposed actions** (cancel, return, refund) get a card with verb buttons ("Cancel order" / "Keep order"), when the offer expires, and a clear state once answered, closed or expired. Typing an unambiguous "yes" or "no" answers the offer, as the backend allows; any other message closes it. Only an explicit "yes", "yes please" or "go ahead" confirms any action: a casual "ok" or "sure" is held in the prompt bar with a hint instead of being sent. A closed or expired offer can't be reopened directly: **Ask our team to reopen** sends it to the team as a review ticket, and nothing changes until they approve it.
- **Outcomes**: finished actions get a receipt (return/order/ticket numbers). Tickets live in one place: a panel under the header lists each one (a request for a person, or a review to reopen an offer) with its status, how the team will reply and whether they're online now (support hours are in `src/config.ts`). History items are marked when they wait on the customer or have a ticket.
- **Returns** are offered only after SipGuide has the order number, the bottle and its condition, and has checked them against the Returns Policy (not collected yet, opened, or unknown orders are explained instead).
- **Talk to a person** is always available under the prompt bar and on error messages, even while an answer is pending (it stops that answer first). A **Stop** button replaces Send while SipGuide is answering. Once a ticket is open, the link becomes **Add a note to TKT-…**, which sends the next message to that ticket; asking for a person again also adds to it instead of opening a new one. Old failed messages offer **Ask again**.
- **Prompt bar**: Enter sends, Shift+Enter adds a new line, 4,000-character limit (the same as the backend).
- Pending (with a "taking longer" note after 5 s, also announced), stopped, error (with **Try again** on the latest message only, and whether anything changed), empty and mobile drawer states.
- Accessibility: one polite screen-reader announcement per reply, focus kept on a sensible element after every decision, starter, delete and retry, action cards named in every state, the page behind the mobile drawer made inert, a skip link to the message box, and 44px touch targets on touch screens.
- No file uploads, by scope decision.

## Data model (`src/types.ts`)

```
Conversation  id = conv_<32 hex>   ← Conversation ID, sent to the backend as session_id
  title                            ← generated from the first question (src/lib/title.ts)
  turns[]                          ← ordered
    Turn       id = turn_<32 hex>
      human    Message id = msg_<32 hex>
      ai       Message id = msg_<32 hex> | null while pending
               meta = run_id, intent, tools_used, kb_sources, pending_action, escalation …
      status   pending | complete | error
```

A conversation is only created when its first message is sent, so empty conversations never reach the history. `buildAgentContext()` (`src/lib/context.ts`) turns the earlier completed turns into the ordered `{message_id, role, content}` list the mock agent reads (the backend rebuilds context from the stored messages instead). It keeps the last 10 turns, set by `contextTurnLimit` in `src/config.ts`.

A turn loaded from the server uses its `run_id` as its ID. In dev builds a **Developer IDs** disclosure under each turn shows the conversation, turn, message and run IDs.

## Mock agent (`src/mock/mockAgent.ts`, `VITE_USE_MOCK=true`)

Keyword rules return the exact `ChatResponse` shape of `POST /api/v1/agent/chat`, using fictional seed customer **C-100005** (Aisha) and orders **WA-100105** / **WA-100114** from `_DB/`. Things to try:

| Ask | You get |
|---|---|
| "Where is my latest order?" | Order status and pickup details |
| "I'd like to return a bottle", then "WA-100114", then "the rosé, unopened" | Details are collected, the policy is checked, then a return is offered (try "WA-100105" for a not-eligible order) |
| "Cancel my order", then "yes" | A proposed cancellation, then the typed yes confirms it |
| "Something arrived broken" | A damaged-item claim reply |
| "Suggest a red wine for a steak dinner" | Three catalog picks |
| "Do you deliver to Philadelphia?" | NJ/NY-only answer |
| "I want to talk to a human" | Escalation with a ticket number |
| "simulate error" / "simulate slow" | The error + retry state / a 6-second pending state |

## Open points for the agent phase

1. **Typed confirmations.** `AFFIRM_RE` in `app/agent/intent.py` confirms any pending action when a message merely *starts* with yes/ok/sure/… (up to 120 characters). The UI holds casual replies to a cancellation, but a client that sends them would still cancel. Align the agent: require an explicit yes (or `confirm_action_id`) for `cancel_order`.
2. **Token streaming.** The agent returns its answer whole, so `delta` events are that answer in word chunks. When the agent streams tokens, the UI needs no change.
3. `executed_action` is read as `{action_id, tool, ok, references}` (`_executed_out` in `app/agent/service.py`); the receipt shows `references.order_id`, `rma_number` and the refund `amount`, and an `ok: false` result as a failure.

Change the brand name in `src/config.ts` (`appName`).
