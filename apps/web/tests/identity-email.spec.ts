import { execFile } from "node:child_process";
import { readdir, readFile } from "node:fs/promises";
import { resolve } from "node:path";
import { promisify } from "node:util";
import { expect, test } from "@playwright/test";
import { login, scan } from "./helpers/erp";

const run = promisify(execFile);

async function emailLink(email: string, path: string) {
  const directory = process.env.ERP_TEST_MAIL_DIR!;
  for (const name of await readdir(directory)) {
    const message = await readFile(resolve(directory, name), "utf8");
    if (message.includes(`To: ${email}\n`)) {
      const link = message
        .split(/\s+/)
        .find((line) => line.startsWith(`http://127.0.0.1:5173/${path}#`));
      if (link) return link;
    }
  }
  return undefined;
}

test("an emailed invitation and password reset work through the real backend", async ({
  page,
  browser,
}) => {
  test.setTimeout(75_000);
  const email = `identity-${Date.now()}@example.test`;
  const oldPassword = "Temporary-forest-3248!";
  const newPassword = "Sapphire-river-9287!";

  await login(page);
  await page.goto(new URL(page.url()).pathname + "/access");
  await page.getByLabel("Teammate email").fill(email);
  await page.getByRole("button", { name: "Create invitation link" }).click();
  await page.getByRole("button", { name: "Email invitation" }).click();
  await expect(
    page.getByText("Invitation sent to the teammate’s email."),
  ).toBeVisible();
  const invitation = await emailLink(email, "invite");
  expect(invitation).toBeTruthy();

  const invitedBrowser = await browser.newContext();
  try {
    const invited = await invitedBrowser.newPage();
    await invited.goto(invitation!);
    await invited.getByLabel("Invited email").fill(email);
    await invited.getByLabel("Password", { exact: true }).fill(oldPassword);
    await invited
      .getByRole("button", { name: "Create account and accept" })
      .click();
    await expect(
      invited.getByRole("heading", { name: "Invitation accepted" }),
    ).toBeVisible();
    await login(invited, email, oldPassword);

    const recoveryBrowser = await browser.newContext();
    try {
      const recovery = await recoveryBrowser.newPage();
      await recovery.goto("/login");
      await recovery
        .getByRole("link", { name: "Forgot your password?" })
        .click();
      await scan(recovery);
      await recovery.getByLabel("Account email").fill(email);
      await recovery
        .getByRole("button", { name: "Send password reset link" })
        .click();
      await expect(recovery.getByRole("status")).toHaveText(
        "If an eligible account uses that email, password reset instructions will arrive shortly.",
      );
      await run(
        "uv",
        ["run", "python", "manage.py", "deliver_password_resets"],
        {
          cwd: resolve("../api"),
          env: {
            ...process.env,
            DJANGO_SETTINGS_MODULE: "erp.browser_test_settings",
            DJANGO_DEBUG: "1",
            ERP_ALLOW_SQLITE: "1",
            ERP_SQLITE_PATH: ".e2e.sqlite3",
            ERP_DEPLOYMENT_MODE: "saas",
          },
        },
      );
      const reset = await emailLink(email, "reset-password");
      expect(reset).toBeTruthy();
      await recovery.goto(reset!);
      await expect(
        recovery.getByLabel("New password", { exact: true }),
      ).toBeVisible();
      await expect(recovery).toHaveURL(/\/reset-password$/);
      await scan(recovery);
      await recovery
        .getByLabel("New password", { exact: true })
        .fill(newPassword);
      await recovery.getByLabel("Confirm new password").fill(oldPassword);
      await recovery.getByRole("button", { name: "Update password" }).click();
      await expect(recovery.getByRole("alert")).toHaveText(
        "The passwords must match.",
      );
      await recovery.getByLabel("Confirm new password").fill(newPassword);
      await recovery.getByRole("button", { name: "Update password" }).click();
      await expect(recovery.getByRole("status")).toHaveText(
        "Password updated. Sign in with your new password.",
      );
      await invited.reload();
      await expect(invited).toHaveURL(/\/login$/);
      await login(recovery, email, newPassword);
    } finally {
      await recoveryBrowser.close();
    }
  } finally {
    await invitedBrowser.close();
  }
});
