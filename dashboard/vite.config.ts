import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// In development, /api is proxied to a port-forwarded control API.
export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/api": "http://127.0.0.1:18080" } },
});
