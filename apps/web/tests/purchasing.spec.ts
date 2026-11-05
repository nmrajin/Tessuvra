import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
async function login(
  page: Page,
  email = "owner@example.test",
  password = "local-e2e-password-123!",
) {
  await page.goto("/login");
  await page.getByLabel("Email", { exact: true }).fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Continue", exact: true }).click();
  await expect(page).toHaveURL(/\/tenants\/[^/]+\/companies\/[^/]+$/);
}
async function post(page: Page, path: string, body: unknown, method = "POST") {
  return page.evaluate(
    async ({ path, body, method }) => {
      const csrf = document.cookie
        .split("; ")
        .find((r) => r.startsWith("csrftoken="))!
        .split("=")[1];
      const response = await fetch(path, {
        method,
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": decodeURIComponent(csrf),
        },
        body: JSON.stringify(body),
      });
      return { status: response.status, data: await response.json() };
    },
    { path, body, method },
  );
}
async function scan(page: Page) {
  expect(
    (
      await new AxeBuilder({ page })
        .withTags(["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"])
        .analyze()
    ).violations,
  ).toEqual([]);
}
async function publish(page: Page, root: string, enabled: boolean) {
  await page.goto(root + "/settings");
  await page
    .getByLabel("Purchase requisitions", { exact: true })
    .setChecked(enabled);
  await page.getByRole("button", { name: "Save draft", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "Publish draft", exact: true }),
  ).toBeEnabled();
  const response = page.waitForResponse(
    (r) => r.url().includes("/publish/") && r.request().method() === "POST",
  );
  await page
    .getByRole("button", { name: "Publish draft", exact: true })
    .click();
  expect((await response).status()).toBe(200);
}
test("requester submits and independent approver decides a persisted requisition", async ({
  page,
  browser,
}) => {
  test.setTimeout(120_000);
  await login(page);
  await page
    .getByLabel("Customer account", { exact: true })
    .selectOption({ label: "Omilique Demo Account" });
  await page
    .getByLabel("Company", { exact: true })
    .selectOption({ label: "Omilique Demo" });
  const root = page.url(),
    api = root.replace("/tenants/", "/api/v1/tenants/");
  await publish(page, root, true);
  await page.goto(root + "/requisition-policy");
  await page.getByLabel("owner@example.test", { exact: true }).check();
  const policyResponse = page.waitForResponse(
    (r) =>
      r.url().endsWith("/requisition-policy/") &&
      r.request().method() === "PUT",
  );
  await page
    .getByRole("button", { name: "Save approval policy", exact: true })
    .click();
  expect((await policyResponse).status()).toBe(200);
  await scan(page);
  const nonce = Date.now(),
    unit = await post(page, api + "/units/", {
      code: `E${nonce}`,
      name: "Each",
      decimal_places: 0,
    });
  expect(unit.status).toBe(201);
  const item = await post(page, api + "/items/", {
    code: `P${nonce}`,
    name: "Office paper",
    base_unit_id: unit.data.id,
  });
  expect(item.status).toBe(201);
  const role = await post(page, api + "/roles/", {
    name: `Requester ${nonce}`,
    permissions: ["purchasing.read", "purchasing.create", "catalog.read"],
  });
  expect(role.status).toBe(201);
  const email = `requester-${nonce}@example.test`,
    password = "independent-requester-123!";
  const invite = await post(page, api + "/invitations/", {
    email,
    role: "member",
    custom_role_id: role.data.id,
  });
  expect(invite.status).toBe(201);
  const [tenant_id, token] = invite.data.accept_path.split("#")[1].split(":");
  const context = await browser.newContext(),
    requester = await context.newPage();
  try {
    await requester.goto("/login");
    await expect(requester.getByLabel("Email", { exact: true })).toBeVisible();
    const accepted = await post(requester, "/api/v1/auth/invitations/accept/", {
      tenant_id,
      token,
      email,
      password,
    });
    expect(accepted.status).toBe(200);
    await login(requester, email, password);
    await requester.goto(root + "/requisitions");
    await requester
      .getByRole("button", { name: "New requisition", exact: true })
      .click();
    await requester
      .getByLabel("Requisition title", { exact: true })
      .fill(`Supplies ${nonce}`);
    await requester
      .getByRole("button", { name: "Add item", exact: true })
      .click();
    await requester
      .getByLabel("Search items", { exact: true })
      .fill(`P${nonce}`);
    await requester
      .getByRole("button", { name: `Select P${nonce}`, exact: true })
      .click();
    await requester.getByLabel("Quantity 1", { exact: true }).fill("3");
    await scan(requester);
    await requester
      .getByRole("button", { name: "Save requisition draft", exact: true })
      .click();
    await expect(
      requester.getByRole("heading", {
        name: "Draft requisition",
        exact: true,
      }),
    ).toBeVisible();
    const draftId = requester.url().split("/").pop();
    await requester
      .getByRole("button", { name: "Edit draft", exact: true })
      .click();
    await requester
      .getByLabel("Purpose", { exact: true })
      .fill("Unsaved local explanation");
    const concurrent = await post(
      requester,
      api + `/requisitions/${draftId}/`,
      {
        title: `Supplies ${nonce}`,
        purpose: "Changed on another device",
        version: 1,
        lines: [{ item_id: item.data.id, quantity: "3" }],
      },
      "PUT",
    );
    expect(concurrent.status).toBe(200);
    await requester
      .getByRole("button", { name: "Refresh document", exact: true })
      .click();
    await expect(
      requester.getByText(
        "This document changed. Your unsaved draft edits are retained below.",
        { exact: true },
      ),
    ).toBeVisible();
    await expect(requester.getByLabel("Purpose", { exact: true })).toHaveValue(
      "Unsaved local explanation",
    );
    await requester
      .getByRole("button", { name: "Save requisition draft", exact: true })
      .click();
    await expect(
      requester.getByText(
        "This document changed. Reload it before continuing.",
        { exact: true },
      ),
    ).toBeVisible();
    await requester
      .getByRole("button", {
        name: "Discard edits and load current draft",
        exact: true,
      })
      .click();
    await expect(requester.getByLabel("Purpose", { exact: true })).toHaveValue(
      "Changed on another device",
    );
    await requester
      .getByLabel("Purpose", { exact: true })
      .fill("Request clarified");
    await requester
      .getByRole("button", { name: "Save requisition draft", exact: true })
      .click();
    await expect(
      requester.getByRole("button", { name: "Edit draft", exact: true }),
    ).toBeVisible();
    await requester
      .getByRole("button", { name: "Submit for approval", exact: true })
      .click();
    await expect(
      requester.getByRole("heading", { name: /^PR-\d{4}-\d{6}$/ }),
    ).toBeVisible();
    const documentUrl = requester.url();
    await expect(
      requester.getByRole("button", {
        name: "Approve requisition",
        exact: true,
      }),
    ).toHaveCount(0);
    await page.goto(documentUrl);
    await expect(
      page.getByRole("button", { name: "Approve requisition", exact: true }),
    ).toBeVisible();
    await page
      .getByLabel("Decision or cancellation reason", { exact: true })
      .fill("Approved for office operations");
    await page
      .getByRole("button", { name: "Approve requisition", exact: true })
      .click();
    await expect(
      page.locator(".pill").filter({ hasText: /Approved · v5/ }),
    ).toBeVisible();
    await scan(page);
    await requester.reload();
    await expect(
      requester.getByText("Approved for office operations", { exact: true }),
    ).toBeVisible();
    await publish(page, root, false);
    await requester.goto(root + "/requisitions");
    await expect(
      requester.getByText(/New requisitions are disabled/),
    ).toBeVisible();
    await expect(
      requester.getByRole("link", { name: new RegExp(`Supplies ${nonce}`) }),
    ).toBeVisible();
  } finally {
    await context.close();
  }
});
