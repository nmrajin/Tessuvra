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
    ...new Set([
      ...payload.modules,
      "purchasing",
      "inventory",
      "finance",
      "sales",
    ]),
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
        lines: [{ item_id: item.id, quantity: "3" }],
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
    await page.goto(root + "/payables");
    await page.getByRole("button", { name: "Match invoice lines" }).click();
    await page
      .getByRole("button", {
        name: `Select ${receipt.data.number}`,
        exact: true,
      })
      .click();
    const matchQuantity = page.getByRole("textbox", {
      name: `Quantity for Valued item on ${receipt.data.number}`,
    });
    const postMatched = page.getByRole("button", { name: "Post matched bill" });
    await expect(postMatched).toBeDisabled();
    await matchQuantity.fill("3");
    await expect(postMatched).toBeDisabled();
    await matchQuantity.fill("1");
    await page
      .getByLabel("Supplier document reference", { exact: true })
      .fill(`PART-${nonce}`);
    await page.getByLabel("Amount", { exact: true }).fill("12.35");
    await page.getByLabel("Invoice due date", { exact: true }).fill(today);
    await scan(page);
    await postMatched.click();
    await expect(
      page.getByRole("heading", { name: `Bill PART-${nonce}`, exact: true }),
    ).toBeVisible();
    const matched = page.getByRole("table", { name: "Matched receipt lines" });
    await expect(
      matched.getByRole("cell", { name: receipt.data.number, exact: true }),
    ).toBeVisible();
    await expect(
      matched.getByRole("cell", { name: "12.35 BDT", exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Reverse transaction" }).click();
    await page
      .getByLabel("Reversal reason")
      .fill("Replace partial bill with full invoice");
    await page.getByRole("button", { name: "Confirm reversal" }).click();
    await expect(
      page.getByRole("heading", {
        name: `Bill PART-${nonce} reversal`,
        exact: true,
      }),
    ).toBeVisible();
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
    const paymentUrl = page.url();
    const outstandingOrder = (
      await api(page, prefix + `/purchase-orders/${order.id}/`)
    ).data;
    const secondary = await api(
      page,
      prefix + `/purchase-orders/${order.id}/receipts/`,
      {
        version: outstandingOrder.version,
        client_token: crypto.randomUUID(),
        warehouse_id: warehouse.id,
        lines: [{ line_id: order.lines[0].id, quantity: "1" }],
      },
    );
    expect(secondary.status).toBe(201);
    const destination = await api(page, prefix + "/payables/", {
      kind: "bill",
      source_id: secondary.data.id,
      client_token: crypto.randomUUID(),
      reference: `DEST-${nonce}`,
      amount: "12.35",
      due_date: today,
    });
    expect(destination.status).toBe(201);
    const returned = await api(page, prefix + "/stock-documents/", {
      kind: "supplier_return",
      client_token: crypto.randomUUID(),
      receipt_id: receipt.data.id,
      receipt_version: receipt.data.version,
      lines: [{ receipt_line_id: receipt.data.lines[0].id, quantity: "1" }],
      reason: "Return from the paid bill",
    });
    expect(returned.status).toBe(201);
    const credit = await api(page, prefix + "/payables/", {
      kind: "credit",
      source_id: returned.data.id,
      client_token: crypto.randomUUID(),
      reference: `RETURN-${nonce}`,
      amount: "12.35",
    });
    expect(credit.status).toBe(201);
    await page.goto(billUrl);
    await page
      .getByRole("button", { name: "Apply credit to another bill" })
      .click();
    await page.getByLabel("Search destination bills").fill(`DEST-${nonce}`);
    await page
      .getByRole("combobox", { name: "Destination bill", exact: true })
      .selectOption(destination.data.id);
    await page.getByLabel("Credit to apply").fill("5");
    await scan(page);
    await page.getByRole("button", { name: "Post credit application" }).click();
    await expect(
      page.getByRole("heading", { name: /^Credit application SA-/ }),
    ).toBeVisible();
    const applicationId = new URL(page.url()).searchParams.get("entry");
    await page.getByRole("button", { name: "Open destination bill" }).click();
    await expect(
      page.getByText("7.35 BDT", { exact: true }).first(),
    ).toBeVisible();
    await page.goto(billUrl);
    await page.getByRole("button", { name: "Record supplier refund" }).click();
    await page.getByLabel("Supplier refund reference").fill(`REFUND-${nonce}`);
    await page.getByLabel("Amount", { exact: true }).fill("7.35");
    await page.getByRole("button", { name: "Post supplier refund" }).click();
    await expect(
      page.getByRole("heading", { name: `Supplier refund REFUND-${nonce}` }),
    ).toBeVisible();
    const refundId = new URL(page.url()).searchParams.get("entry");
    for (const id of [
      refundId,
      applicationId,
      credit.data.id,
      destination.data.id,
    ]) {
      expect(
        (
          await api(page, prefix + `/payables/${id}/reverse/`, {
            client_token: crypto.randomUUID(),
            note: "Correct the supplier settlement",
          })
        ).status,
      ).toBe(201);
    }
    expect(
      (
        await api(
          page,
          prefix + `/stock-documents/${returned.data.id}/reverse/`,
          {
            version: returned.data.version,
            note: "Correct the linked return",
          },
        )
      ).status,
    ).toBe(200);
    const orderAfterSettlement = (
      await api(page, prefix + `/purchase-orders/${order.id}/`)
    ).data;
    expect(
      (
        await api(
          page,
          prefix + `/purchase-receipts/${secondary.data.id}/reverse/`,
          {
            version: secondary.data.version,
            order_version: orderAfterSettlement.version,
            note: "Correct the destination receipt",
          },
        )
      ).status,
    ).toBe(200);
    await page.goto(paymentUrl);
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
    await verifyCustomerReturn(page, {
      prefix,
      root,
      today,
      nonce,
      itemId: item.id,
      itemCode: item.code,
      warehouseId: warehouse.id,
      warehouseCode: warehouse.code,
    });
    const latestOrder = (
      await api(page, prefix + `/purchase-orders/${order.id}/`)
    ).data;
    const latestReceipt = (
      await api(
        page,
        prefix + `/purchase-receipts/${receipt.data.id}/return-source/`,
      )
    ).data;
    expect(
      (
        await api(
          page,
          prefix + `/purchase-receipts/${receipt.data.id}/reverse/`,
          {
            version: latestReceipt.version,
            order_version: latestOrder.version,
            note: "Reverse test receipt",
          },
        )
      ).status,
    ).toBe(200);
    await verifyOpeningAndCount(page, {
      prefix,
      root,
      nonce,
      unitId: unit.id,
      warehouseCode: warehouse.code,
    });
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

async function verifyOpeningAndCount(
  page: Page,
  {
    prefix,
    root,
    nonce,
    unitId,
    warehouseCode,
  }: {
    prefix: string;
    root: string;
    nonce: number;
    unitId: string;
    warehouseCode: string;
  },
) {
  const item = await api(page, prefix + "/items/", {
    code: `OPEN${nonce}`,
    name: "Opening sample",
    kind: "stock",
    base_unit_id: unitId,
  });
  const equity = await api(page, prefix + "/accounts/", {
    code: `EQ${nonce}`,
    name: "Opening equity",
    kind: "equity",
  });
  expect(item.status).toBe(201);
  expect(equity.status).toBe(201);
  async function begin(kind: string) {
    await page.goto(root + "/stock-documents/new");
    await page
      .getByRole("combobox", { name: "Stock operation" })
      .selectOption(kind);
    for (const [label, code] of [
      ["Correction warehouses", warehouseCode],
      ["Correction stock items", item.data.code],
    ]) {
      const chooser = page.getByRole("group", { name: label, exact: true });
      await chooser.getByRole("searchbox").fill(code);
      await chooser
        .getByRole("button", { name: `Select ${code}`, exact: true })
        .click();
    }
  }
  await begin("opening");
  await page.getByLabel("Units on hand at opening").fill("3");
  await page.getByLabel("Total value of added units (BDT)").fill("10");
  const accounts = page.getByRole("group", { name: "Opening equity accounts" });
  await accounts.getByRole("searchbox").fill(equity.data.code);
  await accounts
    .getByRole("button", { name: `Select ${equity.data.code}`, exact: true })
    .click();
  await page.getByLabel("Correction reason").fill("Opening stock verified");
  await scan(page);
  await narrow(page);
  await page.getByRole("button", { name: "Post opening stock" }).click();
  await expect(page.getByRole("heading", { name: /^OB-/ })).toBeVisible();
  const openingId = page.url().split("/").pop();

  await begin("count");
  await expect(page.getByText(/On hand at lookup · 3\.000000/)).toBeVisible();
  await page.getByLabel("Counted units on hand").fill("2");
  await page.getByLabel("Correction reason").fill("Physical count verified");
  await page.getByRole("button", { name: "Post count adjustment" }).click();
  await expect(page.getByRole("heading", { name: /^SC-/ })).toBeVisible();
  const countId = page.url().split("/").pop();
  await expect(
    page.getByRole("columnheader", { name: "On hand before" }),
  ).toBeVisible();
  await expect(
    page.getByRole("cell", { name: "2.000000", exact: true }),
  ).toBeVisible();

  await page.goto(root + "/valuation");
  await expect(
    page
      .getByRole("row")
      .filter({ hasText: item.data.code })
      .getByText("6.67", { exact: true }),
  ).toBeVisible();
  for (const id of [countId, openingId]) {
    expect(
      (
        await api(page, prefix + `/stock-documents/${id}/reverse/`, {
          version: 1,
          note: "Undo test correction",
        })
      ).status,
    ).toBe(200);
  }
}

async function verifyCustomerReturn(
  page: Page,
  {
    prefix,
    root,
    today,
    nonce,
    itemId,
    itemCode,
    warehouseId,
    warehouseCode,
  }: {
    prefix: string;
    root: string;
    today: string;
    nonce: number;
    itemId: string;
    itemCode: string;
    warehouseId: string;
    warehouseCode: string;
  },
) {
  if (!(await api(page, prefix + "/receivable-setup/")).data.setup) {
    const values: Record<string, string> = {};
    for (const [field, code, kind] of [
      ["receivable_account_id", "AR", "asset"],
      ["revenue_account_id", "REV", "income"],
      ["bank_account_id", "CASH", "asset"],
    ]) {
      const account = await api(page, prefix + "/accounts/", {
        code: `${code}${nonce}`,
        name: field,
        kind,
      });
      expect(account.status).toBe(201);
      values[field] = account.data.id;
    }
    expect(
      (await api(page, prefix + "/receivable-setup/", values)).status,
    ).toBe(201);
  }
  const customer = await api(page, prefix + "/partners/", {
    code: `BUY${nonce}`,
    name: "Valuation customer",
    is_customer: true,
  });
  expect(customer.status).toBe(201);
  const order = await api(page, prefix + "/sales-orders/", {
    customer_id: customer.data.id,
    client_token: crypto.randomUUID(),
    lines: [{ item_id: itemId, quantity: "2", unit_price: "12.3456" }],
  });
  expect(order.status).toBe(201);
  const orderUrl = root + `/sales-orders?order=${order.data.id}`;
  await page.goto(orderUrl);
  const reservations = page.getByRole("region", { name: "Stock reservations" });
  await reservations
    .getByRole("button", { name: "Reserve stock", exact: true })
    .click();
  const lookup = reservations.getByRole("group", {
    name: "Reservation warehouses",
  });
  await lookup.getByRole("searchbox").fill(warehouseCode);
  await lookup
    .getByRole("button", { name: `Select ${warehouseCode}`, exact: true })
    .click();
  await reservations.getByLabel("Quantity to reserve").fill("2");
  await reservations.getByRole("button", { name: "Save reservation" }).click();
  await expect(reservations.getByText(/2\.000000 .*held/)).toBeVisible();
  await scan(page);
  await narrow(page);
  await page.goto(root + "/stock");
  const bucket = page.getByRole("row").filter({ hasText: itemCode });
  await expect(
    bucket.getByRole("cell", { name: "0.000000", exact: true }),
  ).toBeVisible();
  const fulfillment = await api(
    page,
    prefix + `/sales-orders/${order.data.id}/fulfillments/`,
    {
      version: order.data.version,
      client_token: crypto.randomUUID(),
      warehouse_id: warehouseId,
      lines: [{ order_line_id: order.data.lines[0].id, quantity: "2" }],
    },
  );
  expect(fulfillment.status).toBe(201);
  expect(fulfillment.data.lines[0].reserved_quantity).toBe("2.000000");
  const invoice = await api(
    page,
    prefix + `/receivables/fulfillments/${fulfillment.data.id}/`,
    {
      client_token: crypto.randomUUID(),
      due_date: today,
    },
  );
  expect(invoice.status).toBe(201);
  const sourceUrl = root + `/receivables?entry=${invoice.data.id}`;
  const collection = await api(
    page,
    prefix + `/receivables/${invoice.data.id}/collections/`,
    {
      client_token: crypto.randomUUID(),
      reference: `FULL-${nonce}`,
      amount: "24.69",
    },
  );
  expect(collection.status).toBe(201);
  const catalog = await api(page, prefix + `/items/${itemId}/`);
  const service = await api(page, prefix + "/items/", {
    code: `SRV${nonce}`,
    name: "Fixture service",
    kind: "service",
    base_unit_id: catalog.data.base_unit_id,
  });
  expect(service.status).toBe(201);
  const targetOrder = await api(page, prefix + "/sales-orders/", {
    customer_id: customer.data.id,
    client_token: crypto.randomUUID(),
    lines: [{ item_id: service.data.id, quantity: "1", unit_price: "20" }],
  });
  expect(targetOrder.status).toBe(201);
  const targetFulfillment = await api(
    page,
    prefix + `/sales-orders/${targetOrder.data.id}/fulfillments/`,
    {
      version: targetOrder.data.version,
      client_token: crypto.randomUUID(),
      lines: [{ order_line_id: targetOrder.data.lines[0].id, quantity: "1" }],
    },
  );
  expect(targetFulfillment.status).toBe(201);
  const target = await api(
    page,
    prefix + `/receivables/fulfillments/${targetFulfillment.data.id}/`,
    {
      client_token: crypto.randomUUID(),
      due_date: today,
    },
  );
  expect(target.status).toBe(201);
  await page.goto(sourceUrl);
  await page
    .getByRole("button", { name: "Record customer return", exact: true })
    .click();
  await page
    .getByLabel(`Return quantity for ${itemCode}`, { exact: false })
    .fill("1");
  await page
    .getByLabel("Return reason", { exact: true })
    .fill("Saleable item returned");
  await page
    .getByRole("button", { name: "Post return and credit note", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: /^Credit note CN-/ }),
  ).toBeVisible();
  await expect(page.getByText("12.35 BDT", { exact: true })).toBeVisible();
  await expect(
    page.getByRole("link", { name: /^Open stock return CU-/ }),
  ).toBeVisible();
  await scan(page);
  await narrow(page);
  await page
    .getByRole("link", { name: "Open related invoice", exact: true })
    .click();
  await expect(
    page.getByText("Available credit", { exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Apply credit to another invoice" })
    .click();
  await page
    .getByLabel("Search destination invoices")
    .fill(target.data.reference);
  await page
    .getByRole("combobox", { name: "Destination invoice", exact: true })
    .selectOption(target.data.id);
  await page.getByLabel("Credit to apply").fill("7");
  await scan(page);
  await narrow(page);
  await page.getByRole("button", { name: "Apply credit", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: /^Credit application CA-/ }),
  ).toBeVisible();
  const application = new URL(page.url()).searchParams.get("entry");
  await page.getByRole("link", { name: "Open destination invoice" }).click();
  await expect(page.getByText("13.00 BDT", { exact: true })).toBeVisible();

  await page.goto(sourceUrl);
  await page.getByRole("button", { name: "Record refund" }).click();
  await page.getByLabel("Refund payment reference").fill(`REF-${nonce}`);
  await page.getByLabel("Amount refunded").fill("5.35");
  await page.getByRole("button", { name: "Post refund" }).click();
  await expect(
    page.getByRole("heading", { name: `Refund REF-${nonce}` }),
  ).toBeVisible();
  const refund = new URL(page.url()).searchParams.get("entry");
  for (const id of [refund, application]) {
    expect(
      (
        await api(page, prefix + `/receivables/${id}/reverse/`, {
          client_token: crypto.randomUUID(),
          note: "Correct test settlement",
        })
      ).status,
    ).toBe(201);
  }
  await page.goto(sourceUrl);
  await page
    .getByRole("link", { name: "View invoice activity", exact: true })
    .click();
  await page.getByRole("link", { name: /^CN-/ }).click();
  await page
    .getByRole("button", { name: "Reverse customer transaction", exact: true })
    .click();
  await page
    .getByLabel("Customer reversal reason", { exact: true })
    .fill("Correct the returned quantity");
  await page
    .getByRole("button", { name: "Confirm customer reversal", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: /^Credit note CN-.*reversal$/ }),
  ).toBeVisible();
  expect(
    (
      await api(page, prefix + `/receivables/${collection.data.id}/reverse/`, {
        client_token: crypto.randomUUID(),
        note: "Reverse fixture collection",
      })
    ).status,
  ).toBe(201);
  expect(
    (
      await api(page, prefix + `/receivables/${invoice.data.id}/reverse/`, {
        client_token: crypto.randomUUID(),
        note: "Reverse fixture invoice",
      })
    ).status,
  ).toBe(201);
  expect(
    (
      await api(
        page,
        prefix +
          `/sales-orders/${order.data.id}/fulfillments/${fulfillment.data.id}/reverse/`,
        {
          reason: "Reverse fixture dispatch",
        },
      )
    ).status,
  ).toBe(200);
  await page.goto(orderUrl);
  await reservations.getByText(/2\.000000 .*held/).click();
  await reservations
    .getByRole("button", { name: "Release reservation", exact: true })
    .click();
  await reservations
    .getByLabel("Reservation release reason")
    .fill("Release the restored stock");
  await reservations
    .getByRole("button", { name: "Confirm reservation release" })
    .click();
  await expect(reservations.getByRole("status")).toContainText(
    "Reservation released",
  );
}

test("historical stock cutover keeps quantities and reconciles verified costs", async ({
  page,
}) => {
  test.setTimeout(90_000);
  await login(page);
  await page.getByLabel("Customer account", { exact: true }).selectOption({
    label: "Omilique Demo Account",
  });
  await page.getByLabel("Company", { exact: true }).selectOption({
    label: "Northstar Services Demo",
  });
  const root = page.url();
  const prefix = root.replace("/tenants/", "/api/v1/tenants/");
  const nonce = Date.now();
  const bootstrap = (await api(page, prefix + "/bootstrap/")).data;
  const payload = structuredClone(bootstrap.configuration.payload);
  payload.modules = [...new Set([...payload.modules, "inventory", "finance"])];
  const revision = await api(page, prefix + "/configuration/", {
    base_version: bootstrap.configuration.version,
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
  if (!ledger.ledger) {
    expect(
      (
        await api(
          page,
          prefix + "/ledger/",
          {
            version: 0,
            decimal_places: 2,
            independent_posting: true,
          },
          "PUT",
        )
      ).status,
    ).toBe(200);
  }
  const year = ledger.company_date.slice(0, 4);
  const today = ledger.company_date;
  const currentPeriod = (
    await api(page, prefix + "/accounting-periods/")
  ).data.results.find(
    (row: { starts_on: string; ends_on: string }) =>
      row.starts_on <= today && today <= row.ends_on,
  );
  if (!currentPeriod) {
    expect(
      (
        await api(page, prefix + "/accounting-periods/", {
          code: `CT${year}`,
          name: "Cutover accounting period",
          starts_on: `${year}-01-01`,
          ends_on: `${year}-12-31`,
        })
      ).status,
    ).toBe(201);
  } else if (currentPeriod.is_closed) {
    expect(
      (
        await api(
          page,
          prefix + `/accounting-periods/${currentPeriod.id}/state/`,
          {
            version: currentPeriod.version,
            is_closed: false,
            note: "Reopen for cutover fixture",
          },
        )
      ).status,
    ).toBe(200);
  }
  const unit = await api(page, prefix + "/units/", {
    code: `CTU${nonce}`,
    name: "Each",
    decimal_places: 0,
  });
  expect(unit.status).toBe(201);
  const item = await api(page, prefix + "/items/", {
    code: `CTI${nonce}`,
    name: "Historical item",
    base_unit_id: unit.data.id,
  });
  const warehouse = await api(page, prefix + "/warehouses/", {
    code: `CTW${nonce}`,
    name: "Historical warehouse",
  });
  expect(item.status).toBe(201);
  expect(warehouse.status).toBe(201);
  const stock = await api(page, prefix + "/stock-corrections/", {
    kind: "opening",
    warehouse_id: warehouse.data.id,
    client_token: crypto.randomUUID(),
    reason: "Quantity recorded before valuation",
    lines: [
      {
        item_id: item.data.id,
        expected_movement_id: null,
        counted_quantity: "3",
      },
    ],
  });
  expect(stock.status).toBe(201);
  const accounts = [
    ["CTI", "Inventory asset", "asset"],
    ["CTG", "Goods received, not invoiced", "liability"],
    ["CTE", "Stock consumption expense", "expense"],
    ["CTV", "Supplier return variance", "expense"],
    ["CTQ", "Cutover equity account", "equity"],
  ];
  for (const [key, label, kind] of accounts) {
    expect(
      (
        await api(page, prefix + "/accounts/", {
          code: `${key}${nonce}`,
          name: label,
          kind,
        })
      ).status,
    ).toBe(201);
  }
  await page.goto(root + "/valuation");
  for (const [key, label] of accounts) {
    const lookup = page.getByRole("group", { name: label, exact: true });
    await lookup.getByRole("searchbox").fill(`${key}${nonce}`);
    await lookup
      .getByRole("button", { name: `Select ${key}${nonce}`, exact: true })
      .click();
  }
  const preview = await api(page, prefix + "/stock-valuation/cutover/");
  expect(preview.status).toBe(200);
  const paste = preview.data.buckets
    .map(
      (row: { warehouse_code: string; item_code: string }) =>
        `${row.warehouse_code},${row.item_code},${row.item_code === item.data.code ? "30" : "0"}`,
    )
    .join("\n");
  const reference = `Physical count ${nonce}`;
  await page.getByLabel("Cutover reference").fill(reference);
  await page.getByLabel("Warehouse item values (CSV)").fill(paste);
  await page
    .getByLabel(
      "I have verified the quantities, costs and permanent account mappings.",
    )
    .check();
  await scan(page);
  await narrow(page);
  await page
    .getByRole("button", { name: "Post valuation cutover", exact: true })
    .click();
  await expect(page.getByText(/Historical cutover date/)).toBeVisible();
  await expect(
    page
      .getByRole("status")
      .filter({ hasText: "Inventory and ledger reconcile" }),
  ).toBeVisible();
  await page.getByRole("button", { name: reference, exact: true }).click();
  const detail = page.getByRole("region", { name: "Selected stock posting" });
  await expect(
    detail
      .getByRole("row")
      .filter({ hasText: item.data.code })
      .getByText("3.000000", { exact: true }),
  ).toBeVisible();
  await verifySupplierOpening(page, root, prefix, nonce, today);
});

async function verifySupplierOpening(
  page: Page,
  root: string,
  prefix: string,
  nonce: number,
  today: string,
) {
  const supplier = await api(page, prefix + "/partners/", {
    code: `CTSUP${nonce}`,
    name: "Opening balance supplier",
    is_supplier: true,
  });
  expect(supplier.status).toBe(201);
  const mappings = [
    ["payable_account_id", "CTA", "liability"],
    ["service_account_id", "CTS", "expense"],
    ["variance_account_id", "CTP", "expense"],
    ["bank_account_id", "CTB", "asset"],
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
  await page.goto(root + "/payables");
  await page
    .getByRole("button", { name: "Import opening balances", exact: true })
    .click();
  await page
    .getByLabel("Opening batch reference")
    .fill(`Legacy balances ${nonce}`);
  await page.getByLabel("Ledger opening date").fill(today);
  const chooser = page.getByRole("group", { name: "Opening equity accounts" });
  await chooser.getByRole("searchbox").fill(`CTQ${nonce}`);
  await chooser.getByRole("button", { name: `Select CTQ${nonce}` }).click();
  const control = page.getByLabel("Payable control total (BDT)");
  await control.fill("30");
  const billRef = `AP-${nonce}`;
  await page
    .getByLabel("Opening invoice rows")
    .fill([supplier.data.code, billRef, today, "25.50"].join("\t"));
  const submit = page.getByRole("button", {
    name: "Post opening supplier balances",
  });
  await expect(submit).toBeDisabled();
  await control.fill("25.50");
  await expect(submit).toBeEnabled();
  await page.getByLabel("Invoice source").selectOption("csv");
  await expect(submit).toBeDisabled();
  const download = page.waitForEvent("download");
  await page
    .getByRole("link", { name: "Download invoice CSV template" })
    .click();
  expect((await download).suggestedFilename()).toBe(
    "tessuvra-supplier-opening-template.csv",
  );
  const file = page.getByLabel("Invoice CSV file");
  const preview = page.getByRole("button", { name: "Preview CSV" });
  const header = "supplier_code,reference,due_date,amount\n";
  await file.setInputFiles({
    name: "unpaid.csv",
    mimeType: "text/csv",
    buffer: Buffer.from(`${header}UNKNOWN,${billRef},${today},25.50\n`),
  });
  await preview.click();
  await expect(page.getByRole("alert")).toContainText(
    "Line 2 Use an active supplier in this company.",
  );
  await expect(submit).toBeDisabled();
  await file.setInputFiles({
    name: "unpaid.csv",
    mimeType: "text/csv",
    buffer: Buffer.from(
      `${header}${supplier.data.code},${billRef},${today},25.50\n`,
    ),
  });
  await expect(submit).toBeDisabled();
  await preview.click();
  await expect(
    page
      .getByRole("status")
      .filter({ hasText: "1 invoice matches the control total." }),
  ).toBeVisible();
  await expect(submit).toBeEnabled();
  await scan(page);
  await narrow(page);
  await submit.click();
  await expect(
    page.getByRole("button", { name: "Review opening invoices" }),
  ).toBeVisible();
  await expect(page).toHaveURL(/opening=/);
  await page.getByRole("link", { name: billRef, exact: true }).click();
  await expect(page.getByText(/Opening invoice ·/)).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Record return credit" }),
  ).toHaveCount(0);
  const billUrl = page.url();
  await page.getByRole("button", { name: "Record payment" }).click();
  await page.getByLabel("Payment reference").fill(`OPEN-PAY-${nonce}`);
  await page.getByLabel("Amount", { exact: true }).fill("10");
  await page.getByRole("button", { name: "Post payment", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: `Payment OPEN-PAY-${nonce}` }),
  ).toBeVisible();
  await page.goto(billUrl);
  await expect(
    page.getByText("15.50 BDT", { exact: true }).last(),
  ).toBeVisible();
  await expect(
    page.getByText("Supplier balances reconcile", { exact: true }),
  ).toBeVisible();
}
