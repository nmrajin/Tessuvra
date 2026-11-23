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
  await expect(
    page.getByRole("heading", { name: "Omilique Demo", exact: true }),
  ).toBeVisible();
}

test("real login, company isolation, work registration and logout", async ({
  page,
}) => {
  const errors: string[] = [];
  page.on("pageerror", (error) => errors.push(error.message));
  await signIn(page);
  await expect(
    page.getByRole("heading", { name: "Omilique Demo", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Work packages" })
    .click();
  await page.getByRole("button", { name: "New work package" }).click();
  const code = `E2E-${Date.now()}`;
  await page.getByLabel("Code", { exact: true }).fill(code);
  await page
    .getByLabel("Title", { exact: true })
    .fill("A scoped purchasing pilot");
  await page.getByRole("button", { name: "Save reference" }).click();
  await expect(page.getByText(code, { exact: true })).toBeVisible();
  await page
    .getByLabel("Company", { exact: true })
    .selectOption({ label: "Northstar Services Demo" });
  await expect(
    page.getByRole("heading", { name: "Northstar Services Demo", exact: true }),
  ).toBeVisible();
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Engagements" })
    .click();
  await page
    .getByRole("textbox", { name: "Search work references" })
    .fill(code);
  await expect(
    page.getByText("No matching records.", { exact: false }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: /Demo.*Company administrator/ })
    .click();
  await expect(page).toHaveURL(/\/login$/);
  expect(errors).toEqual([]);
});

test("configuration changes only after publication and persists after reload", async ({
  page,
}) => {
  await signIn(page);
  const companyUrl = page.url();
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Company settings" })
    .click();
  const input = page.getByLabel("Display name", { exact: true });
  const original = await input.inputValue();
  await input.fill("Published pilot workspace");
  await page.getByRole("button", { name: "Save draft", exact: true }).click();
  await expect(
    page
      .getByRole("status")
      .filter({ hasText: /Review revision .* before publishing/ }),
  ).toBeVisible();
  await page.goto(companyUrl);
  await expect(
    page.getByRole("heading", { name: original, exact: true }),
  ).toBeVisible();
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Company settings" })
    .click();
  await page
    .getByRole("button", { name: "Review", exact: true })
    .first()
    .click();
  await page
    .getByRole("button", { name: "Publish draft", exact: true })
    .click();
  await expect(page.getByLabel("Display name")).toHaveValue(
    "Published pilot workspace",
  );
  await page.goto(companyUrl);
  await expect(
    page.getByRole("heading", {
      name: "Published pilot workspace",
      exact: true,
    }),
  ).toBeVisible();
  await page.reload();
  await expect(
    page.getByRole("heading", {
      name: "Published pilot workspace",
      exact: true,
    }),
  ).toBeVisible();
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Company settings" })
    .click();
  await page.getByLabel("Display name").fill(original);
  await page.getByRole("button", { name: "Save draft", exact: true }).click();
  await expect(
    page
      .getByRole("status")
      .filter({ hasText: /Review revision .* before publishing/ }),
  ).toBeVisible();
  await page
    .getByRole("button", { name: "Publish draft", exact: true })
    .click();
  await expect(page.getByLabel("Display name")).toHaveValue(original);
});

test("Django admin publishes configuration consumed by the frontend", async ({
  page,
  context,
}) => {
  await signIn(page);
  const companyUrl = page.url();
  const companyId = companyUrl.split("/").pop()!;
  const tenantId = new URL(companyUrl).pathname.split("/")[2];
  const response = await context.request.get(
    `/api/v1/tenants/${tenantId}/companies/${companyId}/bootstrap/`,
  );
  const original = await response.json();
  const payload = structuredClone(original.configuration.payload);
  payload.brand.display_name = "Configured in Django admin";
  await page.goto(
    `/admin/foundation/configurationrevision/add/?tenant=${tenantId}`,
  );
  await page.locator("#id_company").selectOption(companyId);
  await page
    .locator("#id_base_version")
    .fill(String(original.configuration.version));
  await page.locator("#id_payload").fill(JSON.stringify(payload));
  await page.locator('input[name="_save"]').click();
  await expect(page.locator(".messagelist .success")).toBeVisible();
  await page.locator("input.action-select").first().check();
  await page.locator('select[name="action"]').selectOption("publish_selected");
  await page.getByRole("button", { name: "Go", exact: true }).click();
  await expect(
    page.getByText("Company configuration published.", { exact: true }),
  ).toBeVisible();
  await page.goto(companyUrl);
  await expect(
    page.getByRole("heading", {
      name: "Configured in Django admin",
      exact: true,
    }),
  ).toBeVisible();
  // Restore the demo profile through the same real API for repeatable runs.
  const current = await (
    await context.request.get(
      `/api/v1/tenants/${tenantId}/companies/${companyId}/bootstrap/`,
    )
  ).json();
  const token = (await context.cookies()).find(
    (cookie) => cookie.name === "csrftoken",
  )!.value;
  const draftResponse = await context.request.post(
    `/api/v1/tenants/${tenantId}/companies/${companyId}/configuration/`,
    {
      headers: { "X-CSRFToken": token },
      data: {
        base_version: current.configuration.version,
        payload: original.configuration.payload,
      },
    },
  );
  expect(draftResponse.status()).toBe(201);
  const draft = await draftResponse.json();
  const published = await context.request.post(
    `/api/v1/tenants/${tenantId}/companies/${companyId}/configuration/${draft.id}/publish/`,
    { headers: { "X-CSRFToken": token } },
  );
  expect(published.status()).toBe(200);
});

test("mobile workspace has no horizontal overflow", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await signIn(page);
  await expect(
    page.getByRole("heading", { name: "Omilique Demo", exact: true }),
  ).toBeVisible();
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth,
    ),
  ).toBe(true);
  await page.getByRole("button", { name: "Toggle navigation" }).click();
  await expect(
    page.getByRole("link", { name: "Overview", exact: true }),
  ).toBeVisible();
});

test("customer switching clears company scope and rejects a forged company URL", async ({
  page,
  context,
}) => {
  await signIn(page);
  const originalUrl = new URL(page.url());
  const originalParts = originalUrl.pathname.split("/");
  const originalCompany = originalParts[4];
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Work packages" })
    .click();
  await page.getByRole("button", { name: "New work package" }).click();
  const privateCode = `TENANT-${Date.now()}`;
  await page.getByLabel("Code", { exact: true }).fill(privateCode);
  await page
    .getByLabel("Title", { exact: true })
    .fill("Customer-isolated record");
  await page.getByRole("button", { name: "Save reference" }).click();
  await expect(page.getByText(privateCode, { exact: true })).toBeVisible();
  await page
    .getByLabel("Customer account", { exact: true })
    .selectOption({ label: "Horizon Demo Account" });
  await expect(
    page.getByRole("heading", { name: "Horizon Operations Demo", exact: true }),
  ).toBeVisible();
  const foreignTenant = new URL(page.url()).pathname.split("/")[2];
  const forged = await context.request.get(
    `/api/v1/tenants/${foreignTenant}/companies/${originalCompany}/bootstrap/`,
  );
  expect(forged.status()).toBe(404);
  await page
    .getByRole("navigation")
    .getByRole("link", { name: "Projects", exact: true })
    .click();
  await page
    .getByRole("textbox", { name: "Search work references" })
    .fill(privateCode);
  await expect(
    page.getByText("No matching records.", { exact: false }),
  ).toBeVisible();
  await page.goto(
    `/admin/foundation/configurationrevision/add/?tenant=${foreignTenant}`,
  );
  await expect(page.locator("#id_company")).not.toContainText("Omilique Demo");
});
