import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

// `npm run dev` forwards /api to the FastAPI backend, so the browser sees one
// origin (no CORS) and the SSE stream passes straight through.
// Point it elsewhere with VITE_API_PROXY_TARGET (env var or .env.local).
export default defineConfig(({ mode }) => {
  const backend = loadEnv(mode, ".", "").VITE_API_PROXY_TARGET || "http://localhost:8000";
  const proxy = { "/api": { target: backend, changeOrigin: true } };
  return {
    plugins: [react()],
    server: { port: 5173, proxy },
    preview: { proxy },
    test: { environment: "node" },
  };
});
