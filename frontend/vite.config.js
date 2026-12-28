import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";
import { securityHeadersPlugin } from "./securityHeaders.js";

// Dev server proxies /api to the FastAPI backend so the app runs with no
// CORS fuss and no hardcoded URLs in client code.
export default defineConfig(({ mode }) => ({
  plugins: [
    react(),
    securityHeadersPlugin(
      loadEnv(mode, ".", "VITE_").VITE_HOSTED_API_BASE_URL,
    ),
  ],
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: process.env.VITE_API_BASE || "http://localhost:8000",
        changeOrigin: true,
      },
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: "./src/__tests__/setup.js",
  },
}));
