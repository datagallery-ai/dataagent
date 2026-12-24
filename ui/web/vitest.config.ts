import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    // Let Vite handle the CSS imported by the CopilotKit v2 entry point.
    server: { deps: { inline: ["@copilotkit/react-core"] } },
  },
});
