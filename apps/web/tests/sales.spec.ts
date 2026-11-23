import { expect, test } from "@playwright/test";
import { api, login, scan } from "./helpers/erp";

test("sales staff confirm, deliver, reverse and cancel a customer order", async ({
  page,
}) => {
  test.setTimeout(60000);
  await login(page);
  const root = page.url(),
    prefix = root.replace("/tenants/", "/api/v1/tenants/"),
    nonce = Date.now();
  const boot = (await api(page, prefix + "/bootstrap/")).data;
  const payload = structuredClone(boot.configuration.payload);
  if (!payload.modules.includes("sales")) {
    payload.modules.push("sales");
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
