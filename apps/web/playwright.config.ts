import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { defineConfig, devices } from "@playwright/test";

// Test email stays in a per-run local outbox. No external SMTP is used.
process.env.ERP_TEST_MAIL_DIR ??= mkdtempSync(join(tmpdir(), "tessuvra-mail-"));

export default defineConfig({
  testDir: "./tests",
  fullyParallel: false,
  workers: 1,
  timeout: 30_000,
  use: {
    baseURL: "http://127.0.0.1:5173",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"] } }],
  webServer: [
    {
      command: "bash ../../scripts/e2e-api.sh",
      cwd: "../api",
      url: "http://127.0.0.1:8000/health/",
      env: {
        DJANGO_DEBUG: "1",
        ERP_DEPLOYMENT_MODE: "saas",
        ERP_ALLOW_SQLITE: "1",
        ERP_SQLITE_PATH: ".e2e.sqlite3",
        DEMO_PASSWORD: "local-e2e-password-123!",
      },
      reuseExistingServer: false,
      timeout: 60_000,
    },
    {
      command:
        process.env.ERP_TEST_BUILD === "1" ? "npm run preview" : "npm run dev",
      url: "http://127.0.0.1:5173",
      reuseExistingServer: false,
      timeout: 60_000,
    },
  ],
});
