/// <reference types="vitest" />
import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

// In development the console calls the backend through this proxy, as nginx does in the image:
// the browser only ever talks to its own origin, so the backend's session cookie just works.
// The backend's address comes from .env only (see .env.example); there is no default to fall back on.
export default defineConfig(({ mode, command }) => {
  const env = loadEnv(mode, ".", "");
  const backend = env.AEGIS_BACKEND_URL;
  if (command === "serve" && mode !== "test" && !backend) throw new Error("Set AEGIS_BACKEND_URL in .env (see .env.example) for npm run dev");
  return {
    plugins: [react()],
    server: {
      port: 5173,
      proxy: backend ? { "/api": { target: backend, changeOrigin: false } } : undefined,
    },
    build: { sourcemap: false, outDir: "dist" },
    test: { environment: "jsdom", globals: true, include: ["src/**/*.test.{ts,tsx}"] },
  };
});
