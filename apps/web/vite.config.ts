import { existsSync, readFileSync } from "node:fs";
import { reactRouter } from "@react-router/dev/vite";
import { defineConfig } from "vite";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig({
  plugins: [tailwindcss(), reactRouter()],
  preview: {
    headers: existsSync("build/security-headers.json")
      ? JSON.parse(readFileSync("build/security-headers.json", "utf8"))
      : {},
  },
  server: {
    port: 5173,
    strictPort: true,
    proxy: Object.fromEntries(
      ["/api", "/admin", "/static", "/health", "/ready"].map((path) => [
        path,
        { target: "http://127.0.0.1:8000", changeOrigin: false },
      ]),
    ),
  },
});
