import AxeBuilder from "@axe-core/playwright";
import { test, expect, type Page } from "@playwright/test";
async function api(page: Page, path: string, body?: unknown) {
  return page.evaluate(
    async ({ path, body }) => {
      const csrf = document.cookie
        .split("; ")
        .find((row) => row.startsWith("csrftoken="))
        ?.split("=")[1];
      const response = await fetch(path, {
        method: body ? "POST" : "GET",
        headers: {
          "Content-Type": "application/json",
          ...(csrf ? { "X-CSRFToken": decodeURIComponent(csrf) } : {}),
        },
        ...(body ? { body: JSON.stringify(body) } : {}),
      });
      return { status: response.status, data: await response.json() };
    },
    { path, body },
  );
}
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
async function scan(page: Page) {
  expect(
    (
      await new AxeBuilder({ page })
        .withTags(["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"])
        .analyze()
    ).violations,
  ).toEqual([]);
}
test("approved request to purchase order, partial stock receipt and reversal", async ({
  page,
  browser,
}) => {
  test.setTimeout(150_000);
  await login(page);
  await page
    .getByLabel("Customer account", { exact: true })
    .selectOption({ label: "Omilique Demo Account" });
  await page
    .getByLabel("Company", { exact: true })
    .selectOption({ label: "Omilique Demo" });
  const root = page.url(),
    prefix = root.replace("/tenants/", "/api/v1/tenants/"),
    nonce = Date.now();
  const bootstrap = (await api(page, prefix + "/bootstrap/")).data;
  const config = structuredClone(bootstrap.configuration.payload);
  config.modules = [...new Set([...config.modules, "purchasing", "inventory"])];
  const revision = await api(page, prefix + "/configuration/", {
    base_version: bootstrap.configuration.version,
    payload: config,
  });
  expect(revision.status).toBe(201);
  expect(
    (
      await api(
        page,
        prefix + `/configuration/${revision.data.id}/publish/`,
        {},
      )
    ).status,
  ).toBe(200);
  const unit = await api(page, prefix + "/units/", {
    code: `FU${nonce}`,
    name: "Each",
    decimal_places: 0,
  });
  expect(unit.status).toBe(201);
  const item = await api(page, prefix + "/items/", {
    code: `FI${nonce}`,
    name: "Receiving test item",
    base_unit_id: unit.data.id,
  });
  expect(item.status).toBe(201);
  const supplier = await api(page, prefix + "/partners/", {
    code: `FS${nonce}`,
    name: "Receipt supplier",
    is_supplier: true,
  });
  expect(supplier.status).toBe(201);
  const role = await api(page, prefix + "/roles/", {
    name: `Receiving requester ${nonce}`,
    permissions: ["purchasing.read", "purchasing.create", "catalog.read"],
  });
  expect(role.status).toBe(201);
  const email = `receiving-${nonce}@example.test`,
    password = "receiving-requester-123!";
  const invite = await api(page, prefix + "/invitations/", {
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
    expect(
      (
        await api(requester, "/api/v1/auth/invitations/accept/", {
          tenant_id,
          token,
          email,
          password,
        })
      ).status,
    ).toBe(200);
    await login(requester, email, password);
    // The owner configures the independent approver through the real UI.
    await page.goto(root + "/requisition-policy");
    await page.getByLabel("owner@example.test", { exact: true }).check();
    const policy = page.waitForResponse(
      (r) =>
        r.url().endsWith("/requisition-policy/") &&
        r.request().method() === "PUT",
    );
    await page
      .getByRole("button", { name: "Save approval policy", exact: true })
      .click();
    expect((await policy).status()).toBe(200);
    const req = await api(requester, prefix + "/requisitions/", {
      client_token: crypto.randomUUID(),
      title: `Receiving request ${nonce}`,
      lines: [{ item_id: item.data.id, quantity: "2" }],
    });
    expect(req.status).toBe(201);
    expect(
      (
        await api(requester, prefix + `/requisitions/${req.data.id}/submit/`, {
          version: 1,
        })
      ).status,
    ).toBe(200);
    expect(
      (
        await api(page, prefix + `/requisitions/${req.data.id}/decide/`, {
          version: 2,
          approved: true,
        })
      ).status,
    ).toBe(200);
    await page.goto(root + "/stock");
    await page
      .getByRole("button", { name: "New warehouse", exact: true })
      .click();
    await page.getByLabel("Warehouse code", { exact: true }).fill(`WH${nonce}`);
    await page
      .getByLabel("Warehouse name", { exact: true })
      .fill("Receiving warehouse");
    await page
      .getByRole("button", { name: "Save warehouse", exact: true })
      .click();
    await expect(
      page.getByRole("button", { name: `Edit WH${nonce}`, exact: true }),
    ).toBeVisible();
    await scan(page);
    await page.goto(root + `/requisitions/${req.data.id}`);
    await page
      .getByRole("link", { name: "Create purchase order", exact: true })
      .click();
    await page
      .getByLabel("Search order suppliers", { exact: true })
      .fill(`FS${nonce}`);
    await page
      .getByRole("button", { name: `Select FS${nonce}`, exact: true })
      .click();
    await page.getByLabel("Unit price 1", { exact: true }).fill("12.3456");
    await scan(page);
    await page
      .getByRole("button", { name: "Issue purchase order", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: /^PO-\d{4}-\d{6}$/ }),
    ).toBeVisible();
    const orderUrl = page.url();
    await expect(page.getByText("24.6912 BDT", { exact: true })).toBeVisible();
    await page
      .getByRole("button", { name: "Record receipt", exact: true })
      .click();
    await page.getByLabel("Received quantity 1", { exact: true }).fill("1");
    await page
      .getByLabel("Search receiving warehouses", { exact: true })
      .fill(`WH${nonce}`);
    await page
      .getByRole("button", { name: `Select WH${nonce}`, exact: true })
      .click();
    await scan(page);
    await page
      .getByRole("button", { name: "Post receipt", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: /^GR-\d{4}-\d{6} · Posted$/ }),
    ).toBeVisible();
    await page.goto(root + "/stock");
    await page
      .getByLabel("Search stock records", { exact: true })
      .fill(`FI${nonce}`);
    await expect(
      page.getByRole("cell", { name: "1.000000", exact: true }),
    ).toBeVisible();
    await scan(page);
    await page.setViewportSize({ width: 390, height: 844 });
    expect(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    ).toBe(true);
    await page.setViewportSize({ width: 1280, height: 720 });
    await page.goto(orderUrl);
    await page.getByRole("button", { name: /^Reverse GR-/ }).click();
    await page
      .getByLabel("Correction reason", { exact: true })
      .fill("Delivery was recorded against the wrong order");
    await page
      .getByRole("button", { name: "Confirm receipt reversal", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: /^GR-\d{4}-\d{6} · Reversed$/ }),
    ).toBeVisible();
    await page.goto(root + "/stock");
    await page
      .getByLabel("Search stock records", { exact: true })
      .fill(`FI${nonce}`);
    await expect(
      page.getByRole("cell", { name: "0.000000", exact: true }),
    ).toBeVisible();
    await page
      .getByRole("button", { name: "Movement history", exact: true })
      .click();
    await page
      .getByLabel("Search stock records", { exact: true })
      .fill(`FI${nonce}`);
    await expect(
      page.getByRole("cell", { name: "-1.000000", exact: true }),
    ).toBeVisible();
    await expect(
      page.getByRole("cell", { name: "1.000000", exact: true }),
    ).toBeVisible();
    await requester.goto(root + "/stock");
    await expect(
      requester.getByRole("heading", {
        name: "Inventory read access required",
        exact: true,
      }),
    ).toBeVisible();
    expect((await api(requester, prefix + "/stock-balances/")).status).toBe(
      403,
    );
  } finally {
    await context.close();
  }
});
