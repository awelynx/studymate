/// <reference types="vitest" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The service listens on 127.0.0.1; override with STUDYMATE_SERVICE when using --port.
const target = process.env.STUDYMATE_SERVICE ?? "http://127.0.0.1:8710";
const apiPaths = [
  "/events", "/sessions", "/feedback", "/probes", "/state", "/decisions", "/health", "/chat",
  "/profile", "/records", "/dashboard", "/voice", "/interaction-mode", "/decision-model", "/openapi.json",
];

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: Object.fromEntries(apiPaths.map((path) => [path, { target, changeOrigin: false }])),
  },
  build: { outDir: "dist", emptyOutDir: true },
  // The record view's layout test reads its stylesheet as text.
  test: { environment: "node", include: ["src/**/*.test.ts", "src/**/*.test.tsx"], css: { include: [/record\.css/] } },
});
