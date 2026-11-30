import { fileURLToPath } from "node:url";
import { defineConfig } from "vitest/config";

export default defineConfig({
  // The tsconfig uses jsx "preserve" for Next.js; tests need the automatic JSX runtime.
  oxc: {
    jsx: { runtime: "automatic" },
  },
  resolve: {
    alias: [
      { find: /^@\//, replacement: `${fileURLToPath(new URL("./src", import.meta.url))}/` },
      // `server-only` throws outside the React Server runtime; tests exercise server modules directly.
      {
        find: /^server-only$/,
        replacement: fileURLToPath(new URL("./tests/support/server-only-stub.ts", import.meta.url)),
      },
    ],
  },
  test: {
    include: ["tests/**/*.test.ts", "tests/**/*.test.tsx"],
    environment: "node",
    restoreMocks: true,
    clearMocks: true,
  },
});
