/**
 * The customer's access token.
 *
 * There is no sign-in yet: the app asks the backend's LOCAL/DEV-ONLY
 * POST /auth/dev-token for the configured seed customer, and keeps the token in
 * memory until it expires. Replace getToken() with the identity provider's
 * token when sign-in lands; nothing else in the app reads tokens.
 */
import { config } from "../config";

interface TokenResponse {
  access_token: string;
  expires_in: number;
}

let cached: { token: string; expiresAt: number } | null = null;
let inFlight: Promise<string> | null = null;

/** Renew a minute early so a token never expires mid-request. */
const EARLY_MS = 60_000;

export async function getToken(signal?: AbortSignal): Promise<string> {
  if (cached && Date.now() < cached.expiresAt - EARLY_MS) return cached.token;
  inFlight ??= requestDevToken(signal).finally(() => {
    inFlight = null;
  });
  return inFlight;
}

export function clearToken(): void {
  cached = null;
}

async function requestDevToken(signal?: AbortSignal): Promise<string> {
  let response: Response;
  try {
    response = await fetch(`${config.apiBaseUrl}${config.apiPrefix}/auth/dev-token`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ role: "customer", subject: config.customerId }),
      signal,
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new Error("SipGuide couldn't reach the support service.");
  }
  if (!response.ok) throw new Error("SipGuide couldn't sign you in to the support service.");
  const body = (await response.json()) as TokenResponse;
  cached = { token: body.access_token, expiresAt: Date.now() + body.expires_in * 1000 };
  return body.access_token;
}
