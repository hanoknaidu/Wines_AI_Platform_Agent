/**
 * The customer's model choice: which of the offered models to send with each
 * question. Kept in its own localStorage key so it survives reloads; checked
 * against the server's list every time, so a model that is no longer offered
 * (a key removed, a model taken off the approved list) falls back to the default.
 */
import { config } from "../config";
import type { ModelOut, ModelsOut } from "../types";

/** The stored choice if it is still offered, else the server's default, else the first model, else null. */
export function pickModel(offered: ModelsOut, stored: string | null): string | null {
  const ids = offered.models.map((m) => m.id);
  if (stored && ids.includes(stored)) return stored;
  if (offered.default_model && ids.includes(offered.default_model)) return offered.default_model;
  return ids[0] ?? null;
}

const PROVIDER_NAMES: Record<string, string> = {
  anthropic: "Anthropic",
  openai: "OpenAI",
  ollama: "Local (Ollama)",
  rule_based: "Offline",
};

export const providerName = (provider: string) => PROVIDER_NAMES[provider] ?? provider;

/** Models grouped by provider, in the server's order. */
export function groupByProvider(models: ModelOut[]): { provider: string; models: ModelOut[] }[] {
  const groups = new Map<string, ModelOut[]>();
  for (const m of models) groups.set(m.provider, [...(groups.get(m.provider) ?? []), m]);
  return [...groups].map(([provider, list]) => ({ provider, models: list }));
}

export function loadStoredModel(): string | null {
  try {
    return localStorage.getItem(config.modelKey);
  } catch {
    return null;
  }
}

export function storeModel(id: string): void {
  try {
    localStorage.setItem(config.modelKey, id);
  } catch {
    /* storage blocked: the choice lasts for this visit only */
  }
}
