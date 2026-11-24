import { readFile } from "node:fs/promises";
import { expect, test, type Page } from "@playwright/test";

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
}

test("master CSV preview identifies invalid rows and imports a corrected batch", async ({
  page,
}) => {
  await owner(page);
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Units", exact: true })
    .click();
  await page.getByRole("button", { name: "Import CSV", exact: true }).click();
  const template = page.waitForEvent("download");
  await page.getByRole("link", { name: "Download CSV template" }).click();
  expect(await readFile(await (await template).path(), "utf8")).toBe(
    "code,name,is_active,decimal_places\r\n",
  );
  const file = page.getByLabel("CSV file");
  const code = `CSV-${Date.now()}`;
  const select = (data: string) =>
    file.setInputFiles({
      name: "units.csv",
      mimeType: "text/csv",
      buffer: Buffer.from(data),
    });
  await select(
    `code,name,decimal_places\n${code},Imported unit,2\nINVALID,Invalid,7\n`,
  );
  await page.getByRole("button", { name: "Preview CSV" }).click();
  await expect(page.getByRole("alert")).toContainText("Line 3");
  await expect(
    page.getByRole("button", { name: "Import 1 record" }),
  ).toHaveCount(0);
  await select(`code,name,decimal_places\n${code},Imported unit,2\n`);
  await page.getByRole("button", { name: "Preview CSV" }).click();
  await expect(page.getByRole("status")).toContainText(
    "1 row is ready to import.",
  );
  await page
    .getByRole("textbox", { name: "Search units", exact: true })
    .fill(code);
  await expect(page.getByRole("cell", { name: "Imported unit" })).toHaveCount(
    0,
  );
  await page.getByRole("button", { name: "Import 1 record" }).click();
  await expect(page.getByRole("status")).toContainText("Imported 1 record.");
  await expect(page.getByRole("cell", { name: "Imported unit" })).toBeVisible();
});

test("unit and item catalog persists, resolves a stale edit and isolates companies", async ({
  page,
  context,
}) => {
  await owner(page);
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Units", exact: true })
    .click();
  await page.getByRole("button", { name: "New unit", exact: true }).click();
  const suffix = Date.now();
  const unitCode = `EA-${suffix}`;
  const itemCode = `ITEM-${suffix}`;
  await page.getByLabel("Code", { exact: true }).fill(unitCode);
  await page.getByLabel("Name", { exact: true }).fill("Each");
  await page.getByRole("button", { name: "Save unit", exact: true }).click();
  await expect(page.getByRole("status")).toContainText(`${unitCode} saved.`);
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Items", exact: true })
    .click();
  await page.getByRole("button", { name: "New item", exact: true }).click();
  await page.getByLabel("Code", { exact: true }).fill(itemCode);
  await page.getByLabel("Name", { exact: true }).fill("Paper for purchasing");
  await page.getByLabel("Find a unit", { exact: true }).fill(unitCode);
  await expect(
    page
      .getByLabel("Base unit", { exact: true })
      .getByRole("option", { name: `${unitCode} · Each`, exact: true }),
  ).toHaveCount(1);
  await page
    .getByLabel("Base unit", { exact: true })
    .selectOption({ label: `${unitCode} · Each` });
  const created = page.waitForResponse(
    (r) =>
      r.url().endsWith("/items/") &&
      r.request().method() === "POST" &&
      r.status() === 201,
  );
  await page.getByRole("button", { name: "Save item", exact: true }).click();
  const record = await (await created).json();
  await page
    .getByRole("textbox", { name: "Search items", exact: true })
    .fill(itemCode);
  await expect(page.getByText(itemCode, { exact: true })).toBeVisible();
  const downloading = page.waitForEvent("download");
  await page
    .getByRole("button", { name: "Download filtered CSV", exact: true })
    .click();
  const download = await downloading;
  expect(download.suggestedFilename()).toBe("tessuvra-items.csv");
  const csv = await readFile(await download.path(), "utf8");
  expect(csv).toContain('"base_unit_code"');
  expect(csv).toContain(`"${unitCode}"`);
  expect(csv.split("\r\n").filter(Boolean)).toHaveLength(2);
  await page.reload();
  await page
    .getByRole("textbox", { name: "Search items", exact: true })
    .fill(itemCode);
  await page
    .getByRole("button", { name: `Edit ${itemCode}`, exact: true })
    .click();
  await expect(page.getByLabel("Code", { exact: true })).toBeDisabled();
  const parts = new URL(page.url()).pathname.split("/");
  const csrf = (await context.cookies()).find(
    (c) => c.name === "csrftoken",
  )!.value;
  const concurrent = await context.request.put(
    `/api/v1/tenants/${parts[2]}/companies/${parts[4]}/items/${record.id}/`,
    {
      headers: { "X-CSRFToken": csrf },
      data: {
        code: record.code,
        name: "Saved by another teammate",
        is_active: true,
        kind: record.kind,
        base_unit_id: record.base_unit_id,
        description: record.description,
        version: 1,
      },
    },
  );
  expect(concurrent.status()).toBe(200);
  await page.getByLabel("Name", { exact: true }).fill("Stale browser changes");
  await page.getByRole("button", { name: "Save item", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "Reload latest record", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Reload latest record", exact: true })
    .click();
  await expect(page.getByLabel("Name", { exact: true })).toHaveValue(
    "Saved by another teammate",
  );
  await page.getByLabel("Name", { exact: true }).fill("Resolved catalog item");
  await page.getByRole("button", { name: "Save item", exact: true }).click();
  await expect(
    page.getByText("Resolved catalog item", { exact: true }),
  ).toBeVisible();
  if (process.env.ERP_VISUAL_DIR)
    await page.screenshot({
      path: `${process.env.ERP_VISUAL_DIR}/masters-items-desktop.png`,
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
      path: `${process.env.ERP_VISUAL_DIR}/masters-items-mobile.png`,
      fullPage: true,
      animations: "disabled",
    });
  await page.setViewportSize({ width: 1280, height: 720 });
  await page
    .getByLabel("Company", { exact: true })
    .selectOption({ label: "Northstar Services Demo" });
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Items", exact: true })
    .click();
  await page
    .getByRole("textbox", { name: "Search items", exact: true })
    .fill(itemCode);
  await expect(
    page.getByText("No matching records.", { exact: false }),
  ).toBeVisible();
});

test("combined customer and supplier record can be archived without deletion", async ({
  page,
}) => {
  await owner(page);
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Customers & Suppliers", exact: true })
    .click();
  await page.getByRole("button", { name: "New partner", exact: true }).click();
  const code = `ACME-${Date.now()}`;
  await page.getByLabel("Code", { exact: true }).fill(code);
  await page.getByLabel("Name", { exact: true }).fill("Acme Distribution");
  await page.getByLabel("Customer", { exact: true }).check();
  await page.getByLabel("Supplier", { exact: true }).check();
  await page.getByLabel("Email", { exact: true }).fill("acme@example.test");
  await page.getByLabel("Phone", { exact: true }).fill("+880 1700 000000");
  await page.getByLabel("Address", { exact: true }).fill("Dhaka");
  if (process.env.ERP_VISUAL_DIR)
    await page.screenshot({
      path: `${process.env.ERP_VISUAL_DIR}/masters-partner-form.png`,
      fullPage: true,
      animations: "disabled",
    });
  await page.getByRole("button", { name: "Save partner", exact: true }).click();
  await page
    .getByRole("textbox", { name: "Search partners", exact: true })
    .fill(code);
  await page.getByLabel("Partner role", { exact: true }).selectOption("both");
  await expect(page.getByText(code, { exact: true })).toBeVisible();
  await page.getByRole("button", { name: `Edit ${code}`, exact: true }).click();
  await page.getByLabel("Active", { exact: true }).uncheck();
  await page.getByRole("button", { name: "Save partner", exact: true }).click();
  await expect(page.getByRole("status")).toContainText(`${code} saved.`);
  await page.getByLabel("Record status", { exact: true }).selectOption("false");
  await expect(page.getByText(code, { exact: true })).toBeVisible();
  await expect(
    page.getByRole("cell", { name: "Archived", exact: true }),
  ).toBeVisible();
  await page.reload();
  await page.getByLabel("Record status", { exact: true }).selectOption("false");
  await page
    .getByRole("textbox", { name: "Search partners", exact: true })
    .fill(code);
  await expect(page.getByText(code, { exact: true })).toBeVisible();
});

test("Django admin creates unit and service item consumed by the frontend", async ({
  page,
  context,
}) => {
  await owner(page);
  const parts = new URL(page.url()).pathname.split("/");
  const tenantId = parts[2],
    companyId = parts[4];
  const unitCode = `HR-${Date.now()}`,
    itemCode = `SVC-${Date.now()}`;
  await page.goto(`/admin/masters/unit/add/?tenant=${tenantId}`);
  await page.locator("#id_company").selectOption(companyId);
  await page.locator("#id_code").fill(unitCode.toLowerCase());
  await page.locator("#id_name").fill("Hour");
  await page.locator("#id_decimal_places").fill("2");
  await page.locator('input[name="_save"]').click();
  await expect(page.locator(".messagelist .success")).toBeVisible();
  const units = await (
    await context.request.get(
      `/api/v1/tenants/${tenantId}/companies/${companyId}/units/?search=${unitCode}`,
    )
  ).json();
  expect(units.count).toBe(1);
  await page.goto(`/admin/masters/item/add/?tenant=${tenantId}`);
  await page.locator("#id_company").selectOption(companyId);
  await page.locator("#id_code").fill(itemCode);
  await page.locator("#id_name").fill("Consulting service");
  await page.locator("#id_kind").selectOption("service");
  await page.locator("#id_base_unit").selectOption(units.results[0].id);
  await page.locator('input[name="_save"]').click();
  await expect(page.locator(".messagelist .success")).toBeVisible();
  await page.goto(`/tenants/${tenantId}/companies/${companyId}/items`);
  await page
    .getByRole("textbox", { name: "Search items", exact: true })
    .fill(itemCode);
  await page
    .getByLabel("Filter item type", { exact: true })
    .selectOption("service");
  await expect(page.getByText(itemCode, { exact: true })).toBeVisible();
  await expect(
    page.getByText("Consulting service", { exact: true }),
  ).toBeVisible();
});
