import { expect, test } from "@playwright/test";
import { api, login, scan } from "./helpers/erp";

test("sales staff deliver, invoice, collect and correct a customer order", async ({
  page,
}) => {
  test.setTimeout(60000);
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
  const boot = (await api(page, prefix + "/bootstrap/")).data;
  const payload = structuredClone(boot.configuration.payload);
  if (
    !payload.modules.includes("sales") ||
    !payload.modules.includes("finance")
  ) {
    payload.modules = [...new Set([...payload.modules, "sales", "finance"])];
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
  }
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
  const period = (
    await api(page, prefix + "/accounting-periods/")
  ).data.results.find(
    (row: { starts_on: string; ends_on: string }) =>
      row.starts_on <= ledger.company_date &&
      row.ends_on >= ledger.company_date,
  );
  if (!period) {
    expect(
      (
        await api(page, prefix + "/accounting-periods/", {
          code: `AR${year}`,
          name: "Customer posting period",
          starts_on: `${year}-01-01`,
          ends_on: `${year}-12-31`,
        })
      ).status,
    ).toBe(201);
  }
  if (!(await api(page, prefix + "/receivable-setup/")).data.setup) {
    const accounts = [
      ["AR", "Receivables control account", "asset"],
      ["REV", "Sales revenue account", "income"],
      ["BANK", "Collection bank or cash account", "asset"],
    ];
    for (const [code, label, kind] of accounts) {
      expect(
        (
          await api(page, prefix + "/accounts/", {
            code: `${code}${nonce}`,
            name: label,
            kind,
          })
        ).status,
      ).toBe(201);
    }
    await page.goto(root + "/receivables");
    for (const [code, label] of accounts) {
      const lookup = page.getByRole("group", { name: label, exact: true });
      await lookup.getByRole("searchbox").fill(`${code}${nonce}`);
      await lookup
        .getByRole("button", { name: `Select ${code}${nonce}` })
        .click();
    }
    await page
      .getByRole("button", { name: "Configure customer accounts" })
      .click();
    await expect(
      page.getByRole("heading", { name: "Receivables balance" }),
    ).toBeVisible();
  }
  const buyer = await api(page, prefix + "/partners/", {
    code: `BUY${nonce}`,
    name: "Demo customer",
    is_customer: true,
  });
  const unit = await api(page, prefix + "/units/", {
    code: `SALE${nonce}`,
    name: "Each",
    decimal_places: 0,
  });
  const item = await api(page, prefix + "/items/", {
    code: `SKU${nonce}`,
    name: "Installation service",
    kind: "service",
    base_unit_id: unit.data.id,
  });
  expect(buyer.status).toBe(201);
  expect(item.status).toBe(201);
  await page.goto(root + "/sales-orders");
  await page
    .getByRole("link", { name: "New sales order", exact: true })
    .click();
  for (const [label, code] of [
    ["Customers", buyer.data.code],
    ["Sales items", item.data.code],
  ]) {
    const group = page.getByRole("group", { name: label, exact: true });
    await group.getByRole("searchbox").fill(code);
    await group
      .getByRole("button", { name: `Select ${code}`, exact: true })
      .click();
  }
  await page
    .getByLabel("Customer order reference", { exact: true })
    .fill(`CUSTOMER-${nonce}`);
  await page.getByLabel("Quantity 1", { exact: true }).fill("2");
  await page.getByLabel("Unit price 1", { exact: true }).fill("12.3456");
  await page.setViewportSize({ width: 390, height: 844 });
  await scan(page);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page
    .getByRole("button", { name: "Confirm sales order", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: /^SO-\d{4}-\d+ · Confirmed$/ }),
  ).toBeVisible();
  await expect(page.getByText("24.6912 BDT", { exact: true })).toBeVisible();
  await scan(page);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  const fulfillment = page.getByRole("region", { name: "Order fulfillment" });
  await fulfillment.getByRole("button", { name: "Record fulfillment" }).click();
  await fulfillment
    .getByLabel(`Quantity delivered for ${item.data.code}`)
    .fill("1");
  await fulfillment.getByRole("button", { name: "Post fulfillment" }).click();
  const delivery = fulfillment
    .locator("summary")
    .filter({ hasText: /SD-.*Posted/ });
  await expect(delivery).toBeVisible();
  await expect(
    page.getByRole("button", { name: "Cancel sales order", exact: true }),
  ).toHaveCount(0);
  await delivery.click();
  const orderUrl = page.url();
  await fulfillment
    .getByRole("link", { name: "Customer invoice", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Customer invoice", exact: true }),
  ).toBeVisible();
  await expect(page.getByText("12.35 BDT", { exact: true })).toHaveCount(2);
  await page
    .getByRole("button", { name: "Post customer invoice", exact: true })
    .click();
  const invoiceHeading = page.getByRole("heading", { name: /^Invoice CI-/ });
  await expect(invoiceHeading).toBeVisible();
  await scan(page);
  await page
    .getByRole("button", { name: "Record collection", exact: true })
    .click();
  await page
    .getByLabel("Collection reference", { exact: true })
    .fill(`PAY-${nonce}`);
  await page.getByLabel("Amount collected", { exact: true }).fill("5");
  await page
    .getByRole("button", { name: "Post collection", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: `Collection PAY-${nonce}`, exact: true }),
  ).toBeVisible();
  await page
    .getByRole("link", { name: "Open related invoice", exact: true })
    .click();
  await expect(page.getByText("7.35 BDT", { exact: true })).toBeVisible();
  const invoiceUrl = page.url();
  await page.goto(root + "/receivables");
  await page.getByRole("link", { name: "Customer aging report" }).click();
  await expect(
    page.getByRole("heading", { name: "Customer aging" }),
  ).toBeVisible();
  await expect(
    page.getByRole("status").filter({ hasText: "Customer balances reconcile" }),
  ).toBeVisible();
  const agingRow = page.getByRole("row").filter({ hasText: buyer.data.code });
  await expect(agingRow.getByRole("cell").first()).toHaveText("7.35");
  await expect(agingRow.getByRole("cell").last()).toHaveText("7.35");
  await scan(page);
  await page.goto(invoiceUrl);
  await page
    .getByRole("link", { name: "View invoice activity", exact: true })
    .click();
  await page.getByRole("link", { name: `PAY-${nonce}`, exact: true }).click();
  await page
    .getByRole("button", { name: "Reverse customer transaction", exact: true })
    .click();
  await page
    .getByLabel("Customer reversal reason")
    .fill("Collection entered twice");
  await page
    .getByRole("button", { name: "Confirm customer reversal", exact: true })
    .click();
  await expect(
    page.getByRole("heading", {
      name: `Collection PAY-${nonce} reversal`,
      exact: true,
    }),
  ).toBeVisible();
  await page
    .getByRole("link", { name: "Open related invoice", exact: true })
    .click();
  await page
    .getByRole("button", { name: "Reverse customer transaction", exact: true })
    .click();
  await page
    .getByLabel("Customer reversal reason")
    .fill("Delivery entered twice");
  await page
    .getByRole("button", { name: "Confirm customer reversal", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: /^Invoice CI-.*reversal$/ }),
  ).toBeVisible();
  await page.goto(orderUrl);
  await delivery.click();
  await fulfillment
    .getByRole("button", { name: "Reverse fulfillment", exact: true })
    .click();
  await fulfillment
    .getByLabel("Fulfillment reversal reason")
    .fill("Work was entered twice");
  await fulfillment
    .getByRole("button", { name: "Confirm fulfillment reversal" })
    .click();
  await expect(
    fulfillment.locator("summary").filter({ hasText: /SD-.*Reversed/ }),
  ).toBeVisible();
  await scan(page);
  await page
    .getByRole("button", { name: "Cancel sales order", exact: true })
    .click();
  await page
    .getByLabel("Cancellation reason", { exact: true })
    .fill("Customer withdrew");
  await page
    .getByRole("button", { name: "Confirm cancellation", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: /^SO-\d{4}-\d+ · Cancelled$/ }),
  ).toBeVisible();
  await page.reload();
  await expect(page.getByText(/Customer withdrew/)).toBeVisible();
});
