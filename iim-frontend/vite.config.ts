import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The API runs on :8000 (make api); the dev server proxies /api so the browser talks to one origin.
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: { "/api": { target: "http://localhost:8000", changeOrigin: true } },
  },
});
