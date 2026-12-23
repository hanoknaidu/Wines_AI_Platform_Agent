/**
 * Fetch wrapper for the FastAPI backend: base URL, bearer token (refreshed once
 * on a 401), and the backend's error envelope turned into an ApiError.
 */
import { config } from "../config";
import type { ErrorEnvelope } from "../types";
import { clearToken, getToken } from "./auth";

export class ApiError extends Error {
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly retryable: boolean,
    /** Seconds, from Retry-After on a 429. */
    readonly retryAfter: number | null = null,
  ) {
    super(message);
    this.name = "ApiError";
  }

  static fromEnvelope(status: number, body: unknown, retryAfter: number | null = null): ApiError {
    const e = (body as Partial<ErrorEnvelope> | null)?.error;
    if (e && typeof e.code === "string") return new ApiError(status, e.code, e.message, e.retryable, retryAfter);
    return new ApiError(status, status === 0 ? "NETWORK_ERROR" : "HTTP_ERROR", `Request failed (${status}).`, status >= 500, retryAfter);
  }
}

export const apiUrl = (path: string) => `${config.apiBaseUrl}${config.apiPrefix}${path}`;

/** Sends a request; resolves with the Response when it is 2xx, throws ApiError otherwise. */
export async function apiFetch(path: string, init: RequestInit = {}, retried = false): Promise<Response> {
  const token = await getToken(init.signal ?? undefined);
  const headers = new Headers(init.headers);
  headers.set("Authorization", `Bearer ${token}`);
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");

  let response: Response;
  try {
    response = await fetch(apiUrl(path), { ...init, headers });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(0, "NETWORK_ERROR", "SipGuide couldn't reach the support service.", true);
  }
  if (response.ok) return response;
  if (response.status === 401 && !retried) {
    clearToken(); // expired or issued by a restarted backend: get a fresh one, once
    return apiFetch(path, init, true);
  }
  const retryAfter = Number(response.headers.get("Retry-After")) || null;
  const body = await response.json().catch(() => null);
  throw ApiError.fromEnvelope(response.status, body, retryAfter);
}

export async function apiJson<T>(path: string, init: RequestInit = {}): Promise<T> {
  const response = await apiFetch(path, init);
  return (response.status === 204 ? undefined : await response.json()) as T;
}

/** Words for the customer, for a failed turn. */
export function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 429) {
      return error.retryAfter
        ? `You're sending messages faster than we can answer. Try again in ${error.retryAfter} seconds.`
        : "You're sending messages faster than we can answer. Try again in a moment.";
    }
    if (error.code === "SESSION_NOT_FOUND") return "This conversation is no longer available. Start a new one.";
    if (error.code === "MODEL_NOT_SUPPORTED") return "That model isn't available right now. We've switched to the default; please try again.";
    if (error.code === "SESSION_CLOSED") return "This conversation is closed. Start a new one to keep going.";
    if (error.status === 0 || error.status >= 500) return "SipGuide couldn't reach the support service.";
    return error.message;
  }
  return error instanceof Error ? error.message : "Something went wrong.";
}
