import { createHmac } from "node:crypto";
import { expect, test, type Page } from "@playwright/test";

const password = "new-invited-pass-871!";

function otp(secret: string, shift = 0) {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  let bits = "";
  for (const char of secret)
    bits += alphabet.indexOf(char).toString(2).padStart(5, "0");
  const bytes = Buffer.from(
    (bits.match(/.{8}/g) ?? []).map((value) => parseInt(value, 2)),
  );
  const counter = Buffer.alloc(8);
  counter.writeBigUInt64BE(BigInt(Math.floor(Date.now() / 30_000) + shift));
  const digest = createHmac("sha1", bytes).update(counter).digest();
  const offset = digest[19] & 15;
  return ((digest.readUInt32BE(offset) & 0x7fffffff) % 1_000_000)
    .toString()
    .padStart(6, "0");
}

async function owner(page: Page) {
  await page.goto("/login");
  await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
  await page
    .getByLabel("Password", { exact: true })
    .fill("local-e2e-password-123!");
  await page.getByRole("button", { name: "Continue", exact: true }).click();
  await expect(page).toHaveURL(/\/tenants\/[^/]+\/companies\/[^/]+$/);
  await page
    .getByLabel("Customer account", { exact: true })
    .selectOption({ label: "Omilique Demo Account" });
  await page
    .getByLabel("Company", { exact: true })
    .selectOption({ label: "Omilique Demo" });
  await page.getByRole("link", { name: "Team & access", exact: true }).click();
}

async function invitation(page: Page, email: string, role = "member") {
  await page.getByLabel("Teammate email").fill(email);
  await page.getByLabel("Invitation role").selectOption(role);
  await page
    .getByRole("button", { name: "Create invitation link", exact: true })
    .click();
  await expect(
    page.getByLabel("Invitation link", { exact: true }),
  ).toBeVisible();
  return page.getByLabel("Invitation link", { exact: true }).inputValue();
}

async function accept(page: Page, link: string, email: string) {
  await page.goto(link);
  await page.getByLabel("Invited email").fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page
    .getByRole("button", { name: "Create account and accept", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Invitation accepted", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("link", { name: "Continue to sign in", exact: true })
    .click();
  await page.getByLabel("Email", { exact: true }).fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Continue", exact: true }).click();
  await expect(page).toHaveURL(/\/tenants\/[^/]+\/companies\/[^/]+$/);
}

test("custom role, invitation acceptance and live membership revocation", async ({
  page,
  browser,
}) => {
  await owner(page);
  if (process.env.ERP_VISUAL_DIR)
    await page.screenshot({
      path: `${process.env.ERP_VISUAL_DIR}/access-desktop.png`,
      fullPage: true,
      animations: "disabled",
    });
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  if (process.env.ERP_VISUAL_DIR)
    await page.screenshot({
      path: `${process.env.ERP_VISUAL_DIR}/access-mobile.png`,
      fullPage: true,
      animations: "disabled",
    });
  await page.setViewportSize({ width: 1280, height: 720 });
  const roleName = `Work coordinator ${Date.now()}`;
  await page.getByLabel("Role name").fill(roleName);
  await page.getByLabel("Read work references", { exact: true }).check();
  await page.getByLabel("Create work references", { exact: true }).check();
  await page.getByRole("button", { name: "Create role", exact: true }).click();
  await expect(
    page
      .getByLabel("Invitation role")
      .getByRole("option", { name: roleName, exact: true }),
  ).toHaveCount(1);
  const role = await page
    .getByLabel("Invitation role")
    .getByRole("option", { name: roleName, exact: true })
    .getAttribute("value");
  const email = `coordinator-${Date.now()}@example.test`;
  const link = await invitation(page, email, role!);
  const invitedContext = await browser.newContext();
  const invited = await invitedContext.newPage();
  await accept(invited, link, email);
  await expect(
    invited.getByRole("link", { name: "Company settings", exact: true }),
  ).toHaveCount(0);
  await expect(
    invited.getByRole("link", { name: "Team & access", exact: true }),
  ).toHaveCount(0);
  await invited
    .getByRole("navigation")
    .getByRole("link", { name: "Work packages", exact: true })
    .click();
  await invited
    .getByRole("button", { name: "New work package", exact: true })
    .click();
  const code = `ROLE-${Date.now()}`;
  await invited.getByLabel("Code", { exact: true }).fill(code);
  await invited
    .getByLabel("Title", { exact: true })
    .fill("Created through a delegated role");
  await invited
    .getByRole("button", { name: "Save reference", exact: true })
    .click();
  await expect(invited.getByText(code, { exact: true })).toBeVisible();
  await page
    .getByRole("button", { name: "Refresh access", exact: true })
    .click();
  const member = page.locator("form.access-row").filter({ hasText: email });
  await expect(member).toBeVisible();
  await member.getByLabel("Active", { exact: true }).uncheck();
  const saved = page.waitForResponse(
    (r) =>
      r.url().includes("/members/") &&
      r.request().method() === "PUT" &&
      r.status() === 200,
  );
  await member
    .getByRole("button", { name: "Save member", exact: true })
    .click();
  await saved;
  await invited.reload();
  await expect(
    invited.getByRole("heading", {
      name: "Workspace unavailable",
      exact: true,
    }),
  ).toBeVisible();
  await invitedContext.close();
});

test("authenticator setup, recovery sign-in and Django admin MFA boundary", async ({
  page,
  browser,
}) => {
  await owner(page);
  const email = `mfa-${Date.now()}@example.test`;
  const link = await invitation(page, email);
  const context = await browser.newContext();
  const user = await context.newPage();
  await accept(user, link, email);
  await user
    .getByRole("link", { name: "Account security", exact: true })
    .click();
  await expect(
    user.getByRole("button", { name: "Set up authenticator", exact: true }),
  ).toBeVisible();
  if (process.env.ERP_VISUAL_DIR)
    await user.screenshot({
      path: `${process.env.ERP_VISUAL_DIR}/security-desktop.png`,
      fullPage: true,
      animations: "disabled",
    });
  await user.setViewportSize({ width: 390, height: 844 });
  expect(
    await user.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  if (process.env.ERP_VISUAL_DIR)
    await user.screenshot({
      path: `${process.env.ERP_VISUAL_DIR}/security-mobile.png`,
      fullPage: true,
      animations: "disabled",
    });
  await user.setViewportSize({ width: 1280, height: 720 });
  await user.getByLabel("Current password", { exact: true }).fill(password);
  await user
    .getByRole("button", { name: "Set up authenticator", exact: true })
    .click();
  const secret = await user.getByTestId("mfa-secret").innerText();
  await user.getByLabel("Verification code", { exact: true }).fill(otp(secret));
  await user.getByRole("button", { name: "Confirm MFA", exact: true }).click();
  await expect(
    user.getByRole("heading", {
      name: "Save your recovery codes now",
      exact: true,
    }),
  ).toBeVisible();
  const recovery = await user
    .locator(".recovery-panel code")
    .first()
    .innerText();
  await user.getByRole("button", { name: "Sign out", exact: true }).click();
  await user.getByLabel("Email", { exact: true }).fill(email);
  await user.getByLabel("Password", { exact: true }).fill(password);
  await user.getByRole("button", { name: "Continue", exact: true }).click();
  await expect(
    user.getByRole("heading", {
      name: "Enter your verification code",
      exact: true,
    }),
  ).toBeVisible();
  expect((await context.request.get("/api/v1/session/")).ok()).toBeTruthy();
  const anonymousSession = await (
    await context.request.get("/api/v1/session/")
  ).json();
  expect(anonymousSession.authenticated).toBe(false);
  await user.goto("/admin/");
  await expect(user).toHaveURL(/\/login$/);
  // Admin's password-only form routes through the same MFA-aware sign-in screen.
  await user.getByLabel("Email", { exact: true }).fill(email);
  await user.getByLabel("Password", { exact: true }).fill(password);
  await user.getByRole("button", { name: "Continue", exact: true }).click();
  await user.getByLabel("Verification code", { exact: true }).fill(recovery);
  await user
    .getByRole("button", { name: "Verify and sign in", exact: true })
    .click();
  await expect(user).toHaveURL(/\/tenants\/[^/]+\/companies\/[^/]+$/);
  await user
    .getByRole("link", { name: "Account security", exact: true })
    .click();
  await expect(
    user.getByText("9 recovery codes remaining.", { exact: false }),
  ).toBeVisible();
  await user.getByLabel("Current password", { exact: true }).fill(password);
  await user
    .getByLabel("Verification code", { exact: true })
    .fill(otp(secret, 1));
  await user
    .getByRole("button", { name: "Replace recovery codes", exact: true })
    .click();
  await expect(user.locator(".recovery-panel code")).toHaveCount(10);
  expect(
    await user.locator(".recovery-panel code").allTextContents(),
  ).not.toContain(recovery);
  await user
    .getByRole("button", { name: "I saved my codes", exact: true })
    .click();
  await expect(user.locator(".recovery-panel code")).toHaveCount(0);
  await context.close();
});

test("account password change keeps the active workspace session", async ({
  page,
  browser,
}) => {
  await owner(page);
  const email = `password-${Date.now()}@example.test`;
  const replacement = "changed-invited-pass-381!";
  const link = await invitation(page, email);
  const context = await browser.newContext();
  const user = await context.newPage();
  await accept(user, link, email);
  await user
    .getByRole("link", { name: "Account security", exact: true })
    .click();
  await user.getByLabel("Current password for this change").fill(password);
  await user.getByLabel("New password", { exact: true }).fill(replacement);
  await user
    .getByLabel("Confirm new password", { exact: true })
    .fill(replacement);
  await user
    .getByRole("button", { name: "Change password", exact: true })
    .click();
  await expect(
    user.getByText("Password changed.", { exact: true }),
  ).toBeVisible();
  await user.getByRole("link", { name: "Workspace" }).click();
  await expect(user).toHaveURL(/\/tenants\/[^/]+\/companies\/[^/]+$/);
  await user.goto("/security");
  await user.getByRole("button", { name: "Sign out", exact: true }).click();
  await user.getByLabel("Email", { exact: true }).fill(email);
  await user.getByLabel("Password", { exact: true }).fill(replacement);
  await user.getByRole("button", { name: "Continue", exact: true }).click();
  await expect(user).toHaveURL(/\/tenants\/[^/]+\/companies\/[^/]+$/);
  await context.close();
});
