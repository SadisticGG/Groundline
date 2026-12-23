import { defineConfig } from "vite";

// One file without dependencies that a website loads with a script tag.
export default defineConfig({
  publicDir: false,
  build: {
    outDir: "dist",
    emptyOutDir: false,
    lib: { entry: "src/widget/main.ts", formats: ["iife"], name: "Groundline", fileName: () => "widget.js" },
  },
});
