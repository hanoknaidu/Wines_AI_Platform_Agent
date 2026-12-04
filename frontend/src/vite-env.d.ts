/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** "true" = local mock agent + localStorage history (no backend). */
  readonly VITE_USE_MOCK?: string;
  /** Backend origin, e.g. https://api.example.com. Empty = same origin (dev proxy). */
  readonly VITE_API_BASE_URL?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
