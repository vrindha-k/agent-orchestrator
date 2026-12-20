import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "tests",
  timeout: 60_000,
  use: {
    baseURL: process.env.CONDUCTOR_UI_URL || "http://127.0.0.1:8090",
    channel: process.env.CONDUCTOR_CHROME ? "chrome" : undefined,
    viewport: { width: 1440, height: 960 },
  },
});
