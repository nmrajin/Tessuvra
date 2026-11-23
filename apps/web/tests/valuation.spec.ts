import { test, expect, type Page } from "@playwright/test";
import { api, login, scan } from "./helpers/erp";
async function narrow(page: Page) {
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.setViewportSize({ width: 1280, height: 720 });
}
test("valuation activation, source journals and reconciled costs use the real backend", async ({
  page,
  browser,
}) => {
  test.setTimeout(150_000);
  page.setDefaultTimeout(15_000);
  await login(page);
  await page
    .getByLabel("Customer account", { exact: true })
    .selectOption({ label: "Horizon Demo Account" });
  const root = page.url(),
    prefix = root.replace("/tenants/", "/api/v1/tenants/"),
    nonce = Date.now();
  const boot = (await api(page, prefix + "/bootstrap/")).data,
    payload = structuredClone(boot.configuration.payload);
  payload.modules = [
    ...new Set([...payload.modules, "purchasing", "inventory", "finance"]),
  ];
  const revision = await api(page, prefix + "/configuration/", {
    base_version: boot.configuration.version,
    payload,
  });
  expect(
    (
      await api(
        page,
        prefix + `/configuration/${revision.data.id}/publish/`,
        {},
      )
    ).status,
  ).toBe(200);
  const ledger = (await api(page, prefix + "/ledger/")).data;
  if (!ledger.ledger)
    expect(
      (
        await api(
          page,
          prefix + "/ledger/",
          { version: 0, decimal_places: 2, independent_posting: true },
          "PUT",
        )
      ).status,
    ).toBe(200);
  const today = ledger.company_date,
    year = today.slice(0, 4);
  const periods = (
    await api(page, prefix + `/accounting-periods/?search=VAL${year}`)
  ).data.results;
  if (!periods.length)
    expect(
      (
        await api(page, prefix + "/accounting-periods/", {
          code: `VAL${year}`,
          name: "Stock posting period",
          starts_on: `${year}-01-01`,
          ends_on: `${year}-12-31`,
        })
      ).status,
    ).toBe(201);
  const config = (await api(page, prefix + "/stock-valuation/")).data;
  if (!config.setup) {
    const accounts = [
      ["VI", "Inventory asset", "asset"],
      ["VG", "Goods received, not invoiced", "liability"],
      ["VE", "Stock consumption expense", "expense"],
      ["VV", "Supplier return variance", "expense"],
    ];
    for (const [code, name, kind] of accounts)
      expect(
        (
          await api(page, prefix + "/accounts/", {
            code: `${code}${nonce}`,
            name,
            kind,
          })
        ).status,
      ).toBe(201);
    await page.goto(root + "/valuation");
    for (const [code, label] of accounts) {
      const group = page.getByRole("group", { name: label, exact: true });
      await group.getByRole("searchbox").fill(`${code}${nonce}`);
      await group
        .getByRole("button", { name: `Select ${code}${nonce}`, exact: true })
        .click();
    }
    await scan(page);
    await narrow(page);
    await page
      .getByLabel("I have reviewed these permanent account mappings.", {
        exact: true,
      })
      .check();
    await page
      .getByRole("button", { name: "Activate valuation", exact: true })
      .click();
    await expect(page.getByText(/Active since/)).toBeVisible();
  }
  const unit = (
    await api(page, prefix + "/units/", {
      code: `VU${nonce}`,
      name: "Each",
      decimal_places: 0,
    })
  ).data;
  const item = (
    await api(page, prefix + "/items/", {
      code: `VI${nonce}`,
      name: "Valued item",
      base_unit_id: unit.id,
    })
  ).data;
  const supplier = (
    await api(page, prefix + "/partners/", {
      code: `VS${nonce}`,
      name: "Valuation supplier",
      is_supplier: true,
    })
  ).data;
  const warehouse = (
    await api(page, prefix + "/warehouses/", {
      code: `VW${nonce}`,
      name: "Valued warehouse",
    })
  ).data;
  const role = (
    await api(page, prefix + "/roles/", {
      name: `Cost requester ${nonce}`,
      permissions: ["purchasing.read", "purchasing.create", "catalog.read"],
    })
  ).data;
  const email = `valuation-${nonce}@example.test`,
    password = "valuation-requester-123!";
  const invite = (
    await api(page, prefix + "/invitations/", {
      email,
      role: "member",
      custom_role_id: role.id,
    })
  ).data;
  const [tenant_id, token] = invite.accept_path.split("#")[1].split(":");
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
    const policy = (await api(page, prefix + "/requisition-policy/")).data;
    const owner = policy.eligible_approvers.find(
      (row: { email: string }) => row.email === "owner@example.test",
    );
    expect(
      (
        await api(
          page,
          prefix + "/requisition-policy/",
          {
            version: policy.policy?.version ?? 0,
            approver_ids: [owner.id],
            required_approvals: 1,
          },
          "PUT",
        )
      ).status,
    ).toBe(200);
    const req = (
      await api(requester, prefix + "/requisitions/", {
        client_token: crypto.randomUUID(),
        title: `Valued stock ${nonce}`,
        lines: [{ item_id: item.id, quantity: "2" }],
      })
    ).data;
    expect(
      (
        await api(requester, prefix + `/requisitions/${req.id}/submit/`, {
          version: 1,
        })
      ).status,
    ).toBe(200);
    const approved = (
      await api(page, prefix + `/requisitions/${req.id}/decide/`, {
        version: 2,
        approved: true,
      })
    ).data;
    const order = (
      await api(page, prefix + "/purchase-orders/", {
        requisition_id: req.id,
        version: approved.version,
        supplier_id: supplier.id,
        prices: [{ line_id: approved.lines[0].id, unit_price: "12.3456" }],
      })
    ).data;
    const receipt = await api(
      page,
      prefix + `/purchase-orders/${order.id}/receipts/`,
      {
        version: order.version,
        client_token: crypto.randomUUID(),
        warehouse_id: warehouse.id,
        lines: [{ line_id: order.lines[0].id, quantity: "2" }],
      },
    );
    expect(receipt.status).toBe(201);
    await page.goto(root + `/valuation?receipt_id=${receipt.data.id}`);
    await expect(
      page
        .getByRole("status")
        .filter({ hasText: "Inventory and ledger reconcile" }),
    ).toBeVisible();
    const posting = page
      .getByRole("row")
      .filter({ hasText: receipt.data.number });
    await expect(posting.getByText("24.69", { exact: true })).toBeVisible();
    await posting
      .getByRole("button", { name: receipt.data.number, exact: true })
      .click();
    await expect(
      page.getByRole("table", {
        name: `Valued movements for ${receipt.data.number}`,
      }),
    ).toBeVisible();
    await scan(page);
    await narrow(page);
    await posting.getByRole("link", { name: /JV-/ }).click();
    await expect(page.getByText(/Automatic stock journal/)).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Reverse journal", exact: true }),
    ).not.toBeVisible();
    await page
      .getByRole("link", { name: "Open stock accounting trail", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: "Stock valuation", exact: true }),
    ).toBeVisible();
    // Keep the SPA query cache alive while posting, then return within its 15-second TTL.
    await page
      .getByRole("link", { name: "Stock documents", exact: true })
      .click();
    await page
      .getByRole("link", { name: "New stock document", exact: true })
      .click();
    await page
      .getByLabel("Stock operation", { exact: true })
      .selectOption("issue");
    for (const [label, code] of [
      ["Source warehouses", warehouse.code],
      ["Stock items", item.code],
    ]) {
      const group = page.getByRole("group", { name: label, exact: true });
      await group.getByRole("searchbox").fill(code);
      await group
        .getByRole("button", { name: `Select ${code}`, exact: true })
        .click();
    }
    await page.getByLabel("Stock quantity 1", { exact: true }).fill("1");
    await page
      .getByLabel("Movement reason", { exact: true })
      .fill("Costed workshop issue");
    await page
      .getByRole("button", { name: "Post stock document", exact: true })
      .click();
    await expect(page).toHaveURL(/stock-documents\/[0-9a-f-]+$/);
    const doc = (
      await api(
        page,
        prefix + `/stock-documents/${page.url().split("/").pop()}/`,
      )
    ).data;
    await page
      .getByRole("link", { name: "Stock valuation", exact: true })
      .click();
    const bucket = page.getByRole("row").filter({ hasText: item.code });
    await expect(bucket.getByText("12.34", { exact: true })).toBeVisible();
    await page.goto(root + `/valuation?document_id=${doc.id}`);
    await expect(
      page
        .getByRole("status")
        .filter({ hasText: "Inventory and ledger reconcile" }),
    ).toBeVisible();
    await expect(
      page
        .getByRole("row")
        .filter({ hasText: doc.number })
        .getByText("-12.35", { exact: true }),
    ).toBeVisible();
    expect(
      (
        await api(page, prefix + `/stock-documents/${doc.id}/reverse/`, {
          version: doc.version,
          note: "Reverse test consumption",
        })
      ).status,
    ).toBe(200);
    // Match the stock receipt to an invoice, then settle it through the workspace.
    const apSetup = await api(page, prefix + "/payable-setup/");
    if (!apSetup.data.setup) {
      const mappings = [
        ["payable_account_id", "AP", "liability"],
        ["service_account_id", "SE", "expense"],
        ["variance_account_id", "VP", "expense"],
        ["bank_account_id", "BK", "asset"],
      ];
      const values: Record<string, string> = {};
      for (const [field, code, kind] of mappings) {
        const account = await api(page, prefix + "/accounts/", {
          code: `${code}${nonce}`,
          name: field,
          kind,
        });
        expect(account.status).toBe(201);
        values[field] = account.data.id;
      }
      expect((await api(page, prefix + "/payable-setup/", values)).status).toBe(
        201,
      );
    }
    await page.goto(root + `/payables?receipt=${receipt.data.id}`);
    await page
      .getByLabel("Supplier document reference", { exact: true })
      .fill(`INV-${nonce}`);
    await page.getByLabel("Amount", { exact: true }).fill("25.50");
    await page.getByLabel("Invoice due date", { exact: true }).fill(today);
    await page.getByRole("button", { name: "Post bill", exact: true }).click();
    await expect(
      page.getByRole("heading", { name: `Bill INV-${nonce}`, exact: true }),
    ).toBeVisible();
    const billUrl = page.url();
    await expect(
      page.getByText("25.50 BDT", { exact: true }).first(),
    ).toBeVisible();
    await page
      .getByRole("link", { name: "Supplier aging report", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: "Supplier aging", exact: true }),
    ).toBeVisible();
    const balanceRow = page.getByRole("row").filter({ hasText: supplier.code });
    await expect(
      balanceRow.getByRole("cell", { name: "25.50", exact: true }).first(),
    ).toBeVisible();
    await scan(page);
    await narrow(page);
    await page.goto(billUrl);
    await scan(page);
    await narrow(page);
    await page
      .getByRole("button", { name: "Record payment", exact: true })
      .click();
    await page
      .getByLabel("Payment reference", { exact: true })
      .fill(`BANK-${nonce}`);
    await page.getByLabel("Amount", { exact: true }).fill("25.50");
    await page
      .getByRole("button", { name: "Post payment", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: `Payment BANK-${nonce}`, exact: true }),
    ).toBeVisible();
    await page
      .getByRole("button", { name: "Reverse transaction", exact: true })
      .click();
    await page
      .getByLabel("Reversal reason", { exact: true })
      .fill("Void the test payment");
    await page
      .getByRole("button", { name: "Confirm reversal", exact: true })
      .click();
    await expect(
      page.getByRole("heading", {
        name: `Payment BANK-${nonce} reversal`,
        exact: true,
      }),
    ).toBeVisible();
    await page.goto(billUrl);
    await page
      .getByRole("button", { name: "Reverse transaction", exact: true })
      .click();
    await page
      .getByLabel("Reversal reason", { exact: true })
      .fill("Void the test bill");
    await page
      .getByRole("button", { name: "Confirm reversal", exact: true })
      .click();
    await expect(
      page.getByRole("heading", {
        name: `Bill INV-${nonce} reversal`,
        exact: true,
      }),
    ).toBeVisible();
    await expect(
      page.getByText("Supplier balances reconcile", { exact: true }),
    ).toBeVisible();
    const latestOrder = (
      await api(page, prefix + `/purchase-orders/${order.id}/`)
    ).data;
    expect(
      (
        await api(
          page,
          prefix + `/purchase-receipts/${receipt.data.id}/reverse/`,
          {
            version: receipt.data.version,
            order_version: latestOrder.version,
            note: "Reverse test receipt",
          },
        )
      ).status,
    ).toBe(200);
    await page.goto(root + "/valuation");
    await expect(
      page
        .getByRole("status")
        .filter({ hasText: "Inventory and ledger reconcile" }),
    ).toBeVisible();
    await scan(page);
    await narrow(page);
    await requester.goto(root + "/valuation");
    await expect(
      requester.getByRole("heading", {
        name: "Finance and inventory read access required",
      }),
    ).toBeVisible();
    expect((await api(requester, prefix + "/stock-valuation/")).status).toBe(
      403,
    );
  } finally {
    await context.close();
  }
});
