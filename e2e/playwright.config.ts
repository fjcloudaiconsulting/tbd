import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: ".",
  // Zero on purpose: a retry turns a flake into a green. A spec that fails twice for no reason gets deleted, not retried.
  retries: 0,
  forbidOnly: !!process.env.CI,
  timeout: 90_000,
  expect: { timeout: 15_000 },
  reporter: "list",
  use: { baseURL: "http://localhost", locale: "en-US" },
});
