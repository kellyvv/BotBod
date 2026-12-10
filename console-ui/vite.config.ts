import path from "node:path";
import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

export default defineConfig({
  base: "./",
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8080",
        changeOrigin: true,
        ws: true,
      },
      "/healthz": "http://127.0.0.1:8080",
      "/mcp": "http://127.0.0.1:8080",
      "/flasher": "http://127.0.0.1:8080",
      "/index.html": "http://127.0.0.1:8080",
      "/favicon.svg": "http://127.0.0.1:8080",
    },
  },
  build: {
    outDir: path.resolve(__dirname, "../console-dist"),
    emptyOutDir: true,
    assetsDir: "console-assets",
    sourcemap: false,
    chunkSizeWarningLimit: 1200,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes("node_modules/react/") || id.includes("node_modules/react-dom/")) {
            return "react";
          }
          if (id.includes("node_modules/three/")) {
            return "three";
          }
          return undefined;
        },
      },
    },
  },
});
