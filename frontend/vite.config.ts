import { defineConfig } from "vite";
import reactTailwind from "@tailwindcss/vite";

export default defineConfig({
  plugins: [reactTailwind()],
  server: {
    host: "127.0.0.1",
    proxy: {
      "/api": process.env.CONDUCTOR_API_PROXY || "http://127.0.0.1:8020",
      "/health": process.env.CONDUCTOR_API_PROXY || "http://127.0.0.1:8020",
    },
  },
});
