import { test, expect } from "@playwright/test";
import { api, login, scan } from "./helpers/erp";
test("procurement, stock transfers, issues, supplier returns and dependent reversals", async ({
  page,
  browser,
}) => {
  test.setTimeout(150_000);
  page.setDefaultTimeout(15_000);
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
    const second = await api(page, prefix + "/warehouses/", {
      code: `W2${nonce}`,
      name: "Packing warehouse",
    });
    expect(second.status).toBe(201);
    async function choose(label: string, code: string) {
      const group = page.getByRole("group", { name: label, exact: true });
      await group.getByRole("searchbox").fill(code);
      await group
        .getByRole("button", { name: `Select ${code}`, exact: true })
        .click();
    }
    async function stockOperation(kind: "transfer" | "issue", source: string) {
      await page.goto(root + "/stock-documents/new");
      await page
        .getByLabel("Stock operation", { exact: true })
        .selectOption(kind);
      await choose("Source warehouses", source);
      if (kind === "transfer")
        await choose("Destination warehouses", second.data.code);
      await choose("Stock items", item.data.code);
      await page.getByLabel("Stock quantity 1", { exact: true }).fill("1");
      await page
        .getByLabel("Movement reason", { exact: true })
        .fill(`Stock ${kind} for packing`);
      await page
        .getByLabel("Business reference", { exact: true })
        .fill(`PACK-${nonce}-${"R".repeat(120)}`);
      await scan(page);
      await page.setViewportSize({ width: 390, height: 844 });
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= innerWidth,
        ),
      ).toBe(true);
      await page.setViewportSize({ width: 1280, height: 720 });
      await page
        .getByRole("button", { name: "Post stock document", exact: true })
        .click();
      await expect(
        page.getByRole("heading", { name: /^S[TI]-\d{4}-\d{6}$/ }),
      ).toBeVisible();
      await scan(page);
      await page.setViewportSize({ width: 390, height: 844 });
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= innerWidth,
        ),
      ).toBe(true);
      await page.setViewportSize({ width: 1280, height: 720 });
      return page.url();
    }
    async function reverseStock(url: string) {
      await page.goto(url);
      await page
        .getByRole("button", { name: "Reverse stock document", exact: true })
        .click();
      await page
        .getByLabel("Stock reversal reason", { exact: true })
        .fill("Correct this stock entry");
      await page
        .getByRole("button", { name: "Confirm stock reversal", exact: true })
        .click();
    }
    const transferUrl = await stockOperation("transfer", `WH${nonce}`);
    const issueUrl = await stockOperation("issue", second.data.code);
    await reverseStock(transferUrl);
    await expect(page.getByText(/Insufficient stock/)).toBeVisible();
    await reverseStock(issueUrl);
    await expect(page.getByText(/^Stock issue · Reversed/)).toBeVisible();
    await reverseStock(transferUrl);
    await expect(
      page.getByText(/^Warehouse transfer · Reversed/),
    ).toBeVisible();
    await page.goto(orderUrl);
    await page
      .getByRole("link", { name: /^Return GR-.* to supplier$/ })
      .click();
    await page.getByLabel("Stock quantity 1", { exact: true }).fill("1");
    await page
      .getByLabel("Movement reason", { exact: true })
      .fill("Return damaged goods to supplier");
    await scan(page);
    await page
      .getByRole("button", { name: "Post stock document", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: /^SR-\d{4}-\d{6}$/ }),
    ).toBeVisible();
    const returnUrl = page.url();
    const doc = await api(
      page,
      returnUrl.replace("/tenants/", "/api/v1/tenants/") + "/",
    );
    const returnSource = await api(
      page,
      prefix + `/purchase-receipts/${doc.data.receipt_id}/return-source/`,
    );
    expect(returnSource.data.lines[0].returnable_quantity).toBe("0.000000");
    expect(
      (
        await api(
          page,
          prefix + `/purchase-receipts/${doc.data.receipt_id}/reverse/`,
          {
            version: returnSource.data.version,
            order_version: 2,
            note: "Original receipt correction is blocked",
          },
        )
      ).status,
    ).toBe(409);
    await reverseStock(returnUrl);
    await expect(page.getByText(/^Supplier return · Reversed/)).toBeVisible();
    await page.goto(root + "/stock-documents");
    await page
      .getByLabel("Search stock documents", { exact: true })
      .fill(`PACK-${nonce}`);
    await expect(page.getByRole("link", { name: /^ST-/ })).toBeVisible();
    await scan(page);
    await page.goto(root + "/stock");
    await page
      .getByLabel("Search stock records", { exact: true })
      .fill(`FI${nonce}`);
    await expect(
      page.getByRole("cell", { name: "1.000000", exact: true }).first(),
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
      page.getByRole("cell", { name: "0.000000", exact: true }).first(),
    ).toBeVisible();
    await page
      .getByRole("button", { name: "Movement history", exact: true })
      .click();
    await page
      .getByLabel("Search stock records", { exact: true })
      .fill(`FI${nonce}`);
    await expect(
      page.getByRole("cell", { name: "-1.000000", exact: true }).first(),
    ).toBeVisible();
    await expect(
      page.getByRole("cell", { name: "1.000000", exact: true }).first(),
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
    await requester.goto(root + "/stock-documents");
    await expect(
      requester.getByRole("heading", {
        name: "Inventory read access required",
        exact: true,
      }),
    ).toBeVisible();
    expect((await api(requester, prefix + "/stock-documents/")).status).toBe(
      403,
    );
  } finally {
    await context.close();
  }
});
