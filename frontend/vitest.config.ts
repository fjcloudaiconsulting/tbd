import path from "node:path";
import { defineConfig } from "vitest/config";

export default defineConfig({
  oxc: {
    jsx: { runtime: "automatic" },
  },
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "."),
    },
  },
  test: {
    environment: "jsdom",
    globals: true,
    include: ["tests/**/*.test.ts", "tests/**/*.test.tsx"],
    setupFiles: ["./vitest.setup.ts"],
    coverage: {
      provider: "v8",
      reporter: ["text-summary"],
      reportsDirectory: "./coverage",
      // Vitest 4 dropped coverage.all: without include, files no test imports go uncounted.
      include: ["**/*.{ts,tsx,js,jsx,mjs}"],
      exclude: ["node_modules/**", "tests/**", ".next/**", "out-apex/**", "**/*.config.*", "**/*.d.ts"],
    },
  },
});
