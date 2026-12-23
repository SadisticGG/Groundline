import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// The operator console, served by the API under /console/.
export default defineConfig({
  base: "/console/",
  plugins: [react()],
  build: { outDir: "dist/console", emptyOutDir: true, assetsInlineLimit: 0 },
  server: { port: 3200, proxy: { "/v1": "http://127.0.0.1:8090" } },
});
