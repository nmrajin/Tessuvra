import AxeBuilder from "@axe-core/playwright";
import { expect, type Page } from "@playwright/test";
export async function api(
  page: Page,
  path: string,
  body?: unknown,
  method = body ? "POST" : "GET",
) {
  return page.evaluate(
    async ({ path, body, method }) => {
      const csrf = document.cookie
        .split("; ")
        .find((row) => row.startsWith("csrftoken="))
        ?.split("=")[1];
      const response = await fetch(path, {
        method,
        headers: {
          "Content-Type": "application/json",
          ...(csrf ? { "X-CSRFToken": decodeURIComponent(csrf) } : {}),
        },
        ...(body ? { body: JSON.stringify(body) } : {}),
      });
      return { status: response.status, data: await response.json() };
    },
    { path, body, method },
  );
}
export async function login(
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
export async function scan(page: Page) {
  expect(
    (
      await new AxeBuilder({ page })
        .withTags(["wcag2a", "wcag2aa", "wcag21aa", "wcag22aa"])
        .analyze()
    ).violations,
  ).toEqual([]);
}
