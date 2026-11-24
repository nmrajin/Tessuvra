import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

async function signIn(page: Page) {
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
  return page.url();
}

test("WCAG audit of login and working screens", async ({ page }, testInfo) => {
  test.setTimeout(120_000);
  const findings: {
    route: string;
    id: string;
    impact: string | null;
    description: string;
    targets: string[];
  }[] = [];
  async function scan(route: string) {
    const result = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"])
      .analyze();
    for (const violation of result.violations)
      findings.push({
        route,
        id: violation.id,
        impact: violation.impact ?? null,
        description: violation.help,
        targets: violation.nodes.map((node) => node.target.join(" ")),
      });
  }
  await page.goto("/login");
  await expect(
    page.getByRole("heading", {
      name: "Sign in to your workspace",
      exact: true,
    }),
  ).toBeVisible();
  await scan("login");
  const root = await signIn(page);
  for (const suffix of [
    "",
    "/items",
    "/units",
    "/partners",
    "/settings",
    "/access",
  ]) {
    await page.goto(root + suffix);
    await expect(page.locator("main h1")).toBeVisible();
    await scan(suffix || "overview");
    if (["/units", "/items", "/partners"].includes(suffix)) {
      await page
        .getByRole("button", {
          name:
            suffix === "/units"
              ? "New unit"
              : suffix === "/items"
                ? "New item"
                : "New partner",
          exact: true,
        })
        .click();
      await scan(suffix + "/form");
    }
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(root + "/items");
  await expect(
    page.getByRole("button", { name: "Download filtered CSV", exact: true }),
  ).toBeVisible();
  await scan("items/mobile");
  await page.getByRole("button", { name: "Import CSV", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Import items from CSV", exact: true }),
  ).toBeVisible();
  await scan("items/csv-import/mobile");
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390);
  await page.goto("/security");
  await expect(
    page.getByRole("heading", { name: "Change password", exact: true }),
  ).toBeVisible();
  await scan("security/mobile");
  expect(
    await page.evaluate(() => document.documentElement.scrollWidth),
  ).toBeLessThanOrEqual(390);
  await testInfo.attach("accessibility-findings", {
    body: JSON.stringify(findings, null, 2),
    contentType: "application/json",
  });
  expect(findings).toEqual([]);
});

test("production shell enforces CSP while same-origin application works", async ({
  page,
}) => {
  test.skip(
    process.env.ERP_TEST_BUILD !== "1",
    "Production bundle policy is verified by the production browser run.",
  );
  const response = await page.goto("/login");
  const headers = response!.headers();
  expect(headers["content-security-policy"]).toContain(
    "script-src 'self' 'sha256-",
  );
  expect(headers["content-security-policy"]).not.toContain(
    "script-src 'self' 'unsafe-inline'",
  );
  expect(headers["cache-control"]).toBe("no-store");
  expect(headers["x-content-type-options"]).toBe("nosniff");
  expect(headers["x-frame-options"]).toBe("DENY");
  await expect(
    page.getByRole("button", { name: "Continue", exact: true }),
  ).toBeVisible();
  await page.evaluate(() => {
    const script = document.createElement("script");
    script.textContent = "window.__injectedAudit = true";
    document.head.append(script);
  });
  expect(
    await page.evaluate(
      () => (window as Window & { __injectedAudit?: boolean }).__injectedAudit,
    ),
  ).toBeUndefined();
  await signIn(page);
  await expect(
    page.getByRole("heading", { name: "Omilique Demo", exact: true }),
  ).toBeVisible();
});

test("mobile drawer traps focus and closes with Escape", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/login");
  await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
  await page
    .getByLabel("Password", { exact: true })
    .fill("local-e2e-password-123!");
  await page.getByRole("button", { name: "Continue", exact: true }).click();
  await expect(page).toHaveURL(/\/tenants\/[^/]+\/companies\/[^/]+$/);
  const toggle = page.getByRole("button", {
    name: "Toggle navigation",
    exact: true,
  });
  await toggle.click();
  await expect(
    page.getByRole("dialog", { name: "Workspace navigation", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Close navigation", exact: true }),
  ).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  expect(
    await page.evaluate(() =>
      document
        .querySelector("#workspace-navigation")!
        .contains(document.activeElement),
    ),
  ).toBe(true);
  await page.keyboard.press("Escape");
  await expect(toggle).toBeFocused();
  await expect(page.getByRole("dialog")).toHaveCount(0);
});

test("logout clears an already-open second workspace tab", async ({
  page,
  context,
}) => {
  const root = await signIn(page);
  const second = await context.newPage();
  await second.goto(root);
  await expect(second.locator("main h1")).toBeVisible();
  await page
    .getByRole("button", { name: /Demo.*Company administrator/ })
    .click();
  await expect(second).toHaveURL(/\/login$/);
  await expect(
    second.getByRole("heading", {
      name: "Sign in to your workspace",
      exact: true,
    }),
  ).toBeVisible();
});

test("production app has no unexpected CSP violations", async ({
  page,
}, testInfo) => {
  test.skip(process.env.ERP_TEST_BUILD !== "1", "Production CSP only.");
  const cdp = await page.context().newCDPSession(page);
  const issues: unknown[] = [];
  await cdp.send("Audits.enable");
  cdp.on("Audits.issueAdded", (event) => issues.push(event.issue));
  await signIn(page);
  await page.getByRole("link", { name: "Items", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "Items", exact: true }),
  ).toBeVisible();
  await testInfo.attach("browser-issues", {
    body: JSON.stringify(issues, null, 2),
    contentType: "application/json",
  });
  expect(issues).toEqual([]);
});

test("same-tab sign-in preserves the document while other tabs synchronize", async ({
  page,
}) => {
  await page.addInitScript(() =>
    sessionStorage.setItem(
      "audit-document-count",
      String(Number(sessionStorage.getItem("audit-document-count") ?? "0") + 1),
    ),
  );
  await signIn(page);
  await expect(
    page.getByRole("heading", { name: "Omilique Demo", exact: true }),
  ).toBeVisible();
  expect(
    await page.evaluate(() => sessionStorage.getItem("audit-document-count")),
  ).toBe("1");
  await page
    .getByRole("button", { name: /Demo.*Company administrator/ })
    .click();
  await expect(page).toHaveURL(/\/login$/);
  await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
  await page
    .getByLabel("Password", { exact: true })
    .fill("local-e2e-password-123!");
  await page.getByRole("button", { name: "Continue", exact: true }).click();
  await expect(page).toHaveURL(/\/tenants\/[^/]+\/companies\/[^/]+$/);
  expect(
    await page.evaluate(() => sessionStorage.getItem("audit-document-count")),
  ).toBe("1");
});
