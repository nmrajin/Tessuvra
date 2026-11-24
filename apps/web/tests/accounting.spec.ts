import { test, expect, type Page } from "@playwright/test";
import { api, login, scan } from "./helpers/erp";
async function choose(page: Page, label: string, code: string) {
  const group = page.getByRole("group", { name: label, exact: true });
  await group.getByRole("searchbox").fill(code);
  await group
    .getByRole("button", { name: `Select ${code}`, exact: true })
    .click();
}
async function narrow(page: Page) {
  await page.setViewportSize({ width: 390, height: 844 });
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  ).toBe(true);
  await page.setViewportSize({ width: 1280, height: 720 });
}
test("general ledger independently posts, closes periods and reverses with balanced reports", async ({
  page,
  browser,
}) => {
  test.setTimeout(180_000);
  page.setDefaultTimeout(15_000);
  await login(page);
  await page
    .getByLabel("Customer account", { exact: true })
    .selectOption({ label: "Omilique Demo Account" });
  await page
    .getByLabel("Company", { exact: true })
    .selectOption({ label: "Northstar Services Demo" });
  const root = page.url(),
    prefix = root.replace("/tenants/", "/api/v1/tenants/"),
    nonce = Date.now();
  const boot = (await api(page, prefix + "/bootstrap/")).data,
    payload = structuredClone(boot.configuration.payload);
  payload.modules = [...new Set([...payload.modules, "finance"])];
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
  await page.goto(root + "/accounting");
  await page
    .getByRole("button", { name: "Configure ledger", exact: true })
    .click();
  await page
    .getByLabel("Require independent posting for new journals", { exact: true })
    .check();
  await page
    .getByRole("button", { name: "Save posting policy", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "Posting policy", exact: true }),
  ).not.toBeVisible();
  const today = (await api(page, prefix + "/ledger/")).data.company_date,
    year = Number(today.slice(0, 4));
  // Clean only old draft fixtures from prior runs of this development-only scenario.
  const stale = (
    await api(
      page,
      prefix + "/journals/?status=draft&search=Ledger%20browser%20regression",
    )
  ).data;
  for (const row of stale.results) {
    expect(
      (
        await api(page, prefix + `/journals/${row.id}/cancel/`, {
          version: row.version,
          note: "Retire an earlier integration-test draft",
        })
      ).status,
    ).toBe(200);
  }
  for (const [code, name, kind] of [
    [`BA${nonce}`, "Regression bank", "asset"],
    [`CE${nonce}`, "Regression capital", "equity"],
  ]) {
    await page
      .getByRole("button", { name: "New account", exact: true })
      .click();
    await page.getByLabel("Account code", { exact: true }).fill(code);
    await page.getByLabel("Account name", { exact: true }).fill(name);
    await page
      .getByLabel("Account classification", { exact: true })
      .selectOption(kind);
    await page
      .getByRole("button", { name: "Save account", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: "Create account", exact: true }),
    ).not.toBeVisible();
  }
  await scan(page);
  async function ensurePeriod(value: number) {
    const result = (
      await api(page, prefix + `/accounting-periods/?search=FY${value}`)
    ).data.results.find((p: { code: string }) => p.code === `FY${value}`);
    await page.goto(root + "/accounting");
    await page
      .getByRole("button", { name: "Accounting periods", exact: true })
      .click();
    if (!result) {
      await page
        .getByRole("button", { name: "New period", exact: true })
        .click();
      await page.getByLabel("Period code", { exact: true }).fill(`FY${value}`);
      await page
        .getByLabel("Period name", { exact: true })
        .fill(`Financial year ${value}`);
      await page
        .getByLabel("Period starts", { exact: true })
        .fill(`${value}-01-01`);
      await page
        .getByLabel("Period ends", { exact: true })
        .fill(`${value}-12-31`);
      await page
        .getByRole("button", { name: "Save period", exact: true })
        .click();
      await expect(
        page.getByRole("heading", {
          name: "Create accounting period",
          exact: true,
        }),
      ).not.toBeVisible();
    } else if (result.is_closed) {
      await page
        .getByRole("button", { name: `Reopen FY${value}`, exact: true })
        .click();
      await page
        .getByLabel("Period state reason", { exact: true })
        .fill("Reopen the integration-test period");
      await page
        .getByRole("button", { name: "Confirm period state", exact: true })
        .click();
      await expect(
        page.getByRole("button", { name: `Close FY${value}`, exact: true }),
      ).toBeVisible();
    }
  }
  await ensurePeriod(year);
  await ensurePeriod(year + 1);
  await scan(page);
  const role = await api(page, prefix + "/roles/", {
    name: `Finance preparation ${nonce}`,
    permissions: ["finance.read", "finance.draft", "finance.post"],
  });
  expect(role.status).toBe(201);
  const email = `finance-${nonce}@example.test`,
    password = "finance-preparer-password-123!",
    invite = await api(page, prefix + "/invitations/", {
      email,
      role: "member",
      custom_role_id: role.data.id,
    });
  const [tenant_id, token] = invite.data.accept_path.split("#")[1].split(":");
  const context = await browser.newContext(),
    preparer = await context.newPage();
  preparer.setDefaultTimeout(15_000);
  try {
    await preparer.goto("/login");
    await expect(preparer.getByLabel("Email", { exact: true })).toBeVisible();
    expect(
      (
        await api(preparer, "/api/v1/auth/invitations/accept/", {
          tenant_id,
          token,
          email,
          password,
        })
      ).status,
    ).toBe(200);
    await login(preparer, email, password);
    await preparer.goto(root + "/journals/new");
    await preparer.getByLabel("Journal date", { exact: true }).fill(today);
    await preparer
      .getByLabel("Journal description", { exact: true })
      .fill(`Ledger browser regression ${nonce}`);
    const depositReference = `REF-${nonce}-${"R".repeat(120)}`;
    await preparer
      .getByLabel("Journal reference", { exact: true })
      .fill(depositReference);
    await choose(preparer, "Journal account 1", `BA${nonce}`);
    await choose(preparer, "Journal account 2", `CE${nonce}`);
    await preparer.getByLabel("Debit 1", { exact: true }).fill("100.10");
    await preparer.getByLabel("Credit 2", { exact: true }).fill("100.10");
    await scan(preparer);
    await narrow(preparer);
    await preparer
      .getByRole("button", { name: "Save journal draft", exact: true })
      .click();
    await expect(
      preparer.getByRole("heading", { name: "Journal draft", exact: true }),
    ).toBeVisible();
    const journalUrl = preparer.url(),
      id = journalUrl.split("/").pop();
    await expect(
      preparer.getByText(/A finance poster who has not prepared/),
    ).toBeVisible();
    expect(
      (await api(preparer, prefix + `/journals/${id}/post/`, { version: 1 }))
        .status,
    ).toBe(403);
    await page.goto(journalUrl);
    await page
      .getByRole("button", { name: "Post journal", exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: /^JV-\d{4}-\d{6}$/ }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Edit journal draft", exact: true }),
    ).not.toBeVisible();
    await scan(page);
    await narrow(page);
    async function trial(value: number, expected: string) {
      await page.goto(root + "/trial-balance");
      await page
        .getByLabel("Trial balance as of", { exact: true })
        .fill(`${value}-12-31`);
      await page
        .getByRole("button", { name: "Run trial balance", exact: true })
        .click();
      await expect(
        page.getByRole("heading", {
          name: `As of ${value}-12-31 · BDT`,
          exact: true,
        }),
      ).toBeVisible();
      const row = page.getByRole("row").filter({ hasText: `BA${nonce}` });
      for (
        let i = 0;
        i < 10 &&
        (await row.count()) === 0 &&
        (await page
          .getByRole("button", { name: "Next accounts", exact: true })
          .isEnabled());
        i++
      ) {
        await page
          .getByRole("button", { name: "Next accounts", exact: true })
          .click();
        await expect(
          page.getByText(`Page ${i + 2} ·`, { exact: false }),
        ).toBeVisible();
      }
      await expect(row.getByRole("cell").nth(4)).toHaveText(expected);
      await expect(
        page.getByText("Trial balance is balanced", { exact: true }),
      ).toBeVisible();
      await scan(page);
    }
    await trial(year, "100.10");
    const statementAccounts: Record<string, string> = {};
    for (const [code, name, kind] of [
      ["STA", "Statement receivables", "asset"],
      ["STR", "Statement revenue", "income"],
      ["STE", "Statement expense", "expense"],
    ]) {
      const created = await api(page, prefix + "/accounts/", {
        code: `${code}${nonce}`,
        name,
        kind,
      });
      expect(created.status).toBe(201);
      statementAccounts[code] = created.data.id;
    }
    const accrual = await api(preparer, prefix + "/journals/", {
      client_token: crypto.randomUUID(),
      entry_date: today,
      reference: `STATEMENTS-${nonce}`,
      description: "Income and expense reported in the statements",
      lines: [
        { account_id: statementAccounts.STA, debit: "17.50", credit: "0" },
        { account_id: statementAccounts.STE, debit: "7.50", credit: "0" },
        { account_id: statementAccounts.STR, debit: "0", credit: "25" },
      ],
    });
    expect(accrual.status).toBe(201);
    expect(
      (
        await api(page, prefix + `/journals/${accrual.data.id}/post/`, {
          version: 1,
        })
      ).status,
    ).toBe(200);
    await page.goto(root + "/accounting");
    await page
      .getByRole("link", { name: "Financial statements", exact: true })
      .click();
    await page.getByLabel("Statement start date").fill(today);
    await page
      .getByRole("button", { name: "Run financial statements" })
      .click();
    const incomeStatement = page.getByRole("region", {
      name: "Income statement",
    });
    await expect(
      incomeStatement.getByText(`${today} to ${today} · BDT`, { exact: true }),
    ).toBeVisible();
    await expect(
      incomeStatement
        .getByRole("table", { name: "Income", exact: true })
        .getByRole("row")
        .filter({ hasText: `STR${nonce}` })
        .getByRole("cell", { name: "25.00", exact: true }),
    ).toBeVisible();
    await expect(
      incomeStatement
        .getByRole("table", { name: "Expenses", exact: true })
        .getByRole("row")
        .filter({ hasText: `STE${nonce}` })
        .getByRole("cell", { name: "7.50", exact: true }),
    ).toBeVisible();
    const balanceSheet = page.getByRole("region", { name: "Balance sheet" });
    await expect(balanceSheet.getByRole("status")).toHaveText(
      "Balance sheet is balanced",
    );
    await expect(
      balanceSheet
        .getByRole("table", { name: "Assets", exact: true })
        .getByRole("row")
        .filter({ hasText: `STA${nonce}` })
        .getByRole("cell", { name: "17.50", exact: true }),
    ).toBeVisible();
    await scan(page);
    await narrow(page);
    await page.getByRole("link", { name: "Cash flow", exact: true }).click();
    const runCashFlow = page.getByRole("button", {
      name: "Run cash flow report",
    });
    await expect(runCashFlow).toBeDisabled();
    await page.getByLabel("Cash flow start date").fill(today);
    await choose(page, "Ledger accounts", `BA${nonce}`);
    await runCashFlow.click();
    const cashFlow = page.getByRole("region", { name: "Cash flow results" });
    await expect(cashFlow.getByRole("status")).toHaveText(
      "Cash change reconciles to the ledger · 1 unclassified journal",
    );
    const review = cashFlow.getByRole("table", {
      name: "Unclassified cash movements",
    });
    await expect(review.getByRole("link")).toHaveAttribute(
      "href",
      new URL(journalUrl).pathname,
    );
    await expect(review.getByRole("cell", { name: "100.10" })).toBeVisible();
    await scan(page);
    await narrow(page);
    await page.getByLabel("Account use").selectOption("financing");
    await choose(page, "Ledger accounts", `CE${nonce}`);
    await expect(cashFlow).not.toBeVisible();
    await runCashFlow.click();
    await expect(cashFlow.getByRole("status")).toHaveText(
      "Cash change reconciles to the ledger",
    );
    await expect(
      cashFlow
        .getByRole("row")
        .filter({ hasText: "Financing" })
        .getByRole("cell"),
    ).toHaveText(["100.10", "0.00", "100.10"]);
    await expect(review).not.toBeVisible();
    await page.goto(root + "/bank-reconciliation");
    await page
      .getByRole("button", { name: "Import bank statement", exact: true })
      .click();
    await choose(page, "Bank ledger accounts", `BA${nonce}`);
    const statement = `Regression statement ${nonce}`;
    await page.getByLabel("Statement reference").fill(statement);
    await page.getByLabel("Statement start date").fill(today);
    await page.getByLabel("Statement end date").fill(today);
    await page.getByLabel("Opening bank balance (BDT)").fill("0");
    await page.getByLabel("Closing bank balance (BDT)").fill("100.10");
    await page.getByLabel("Transaction source").selectOption("csv");
    const upload = page.getByLabel("Bank statement CSV file");
    const preview = page.getByRole("button", { name: "Preview bank CSV" });
    const saveStatement = page.getByRole("button", {
      name: "Save bank statement",
      exact: true,
    });
    const header = "entry_date,reference,amount\n";
    await upload.setInputFiles({
      name: "statement.csv",
      mimeType: "text/csv",
      buffer: Buffer.from(`${header}${today},Initial deposit,0\n`),
    });
    await preview.click();
    await expect(page.getByRole("alert")).toContainText(
      "Line 2 Use nonzero amounts",
    );
    await expect(saveStatement).toBeDisabled();
    await upload.setInputFiles({
      name: "statement.csv",
      mimeType: "text/csv",
      buffer: Buffer.from(`${header}${today},${depositReference},100.10\n`),
    });
    await preview.click();
    await expect(
      page.getByRole("status").filter({ hasText: "Net movement 100.10 BDT" }),
    ).toBeVisible();
    const endDate = page.getByLabel("Statement end date");
    await endDate.fill("");
    await endDate.fill(today);
    await expect(saveStatement).toBeDisabled();
    await preview.click();
    await expect(saveStatement).toBeEnabled();
    await scan(page);
    await narrow(page);
    await saveStatement.click();
    await expect(
      page.getByRole("heading", { name: statement, exact: true }),
    ).toBeVisible();
    await page.goto(root + "/accounting");
    await page
      .getByRole("button", { name: "Accounting periods", exact: true })
      .click();
    await page
      .getByRole("button", { name: `Close FY${year}`, exact: true })
      .click();
    await expect(
      page.getByRole("heading", { name: "Open bank statements (1)" }),
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: "Confirm period state" }),
    ).toBeDisabled();
    await page.getByRole("link", { name: statement, exact: true }).click();
    await expect(
      page.getByRole("heading", { name: statement, exact: true }),
    ).toBeVisible();
    const close = page.getByRole("button", {
      name: "Close reconciliation",
      exact: true,
    });
    await expect(close).toBeDisabled();
    await page
      .getByRole("button", { name: "Match exact transactions" })
      .click();
    await expect(
      page
        .getByRole("status")
        .filter({ hasText: "Matched 1 transaction. 0 still unmatched." }),
    ).toBeVisible();
    const statementRow = page
      .getByRole("row")
      .filter({ hasText: depositReference });
    await statementRow
      .getByRole("button", { name: /^Clear match for/ })
      .click();
    await page.getByRole("button", { name: /^Find match for/ }).click();
    await page
      .getByRole("button", { name: /^Match JV-\d{4}-\d{6}, line 1$/ })
      .click();
    await expect(close).toBeEnabled();
    await close.click();
    await expect(
      page
        .getByRole("status")
        .filter({ hasText: "Reconciled · 1 of 1 transactions matched" }),
    ).toBeVisible();
    await page.goto(root + "/accounting");
    await page
      .getByRole("button", { name: "Accounting periods", exact: true })
      .click();
    await page
      .getByRole("button", { name: `Close FY${year}`, exact: true })
      .click();
    await expect(
      page.getByRole("status").filter({
        hasText: "No draft journals or open bank statements block closing.",
      }),
    ).toBeVisible();
    await page
      .getByLabel("Period state reason", { exact: true })
      .fill("Reconciled and closed");
    await page
      .getByRole("button", { name: "Confirm period state", exact: true })
      .click();
    await expect(
      page.getByRole("button", { name: `Reopen FY${year}`, exact: true }),
    ).toBeVisible();
    await page.goto(journalUrl);
    await page
      .getByRole("button", { name: "Reverse journal", exact: true })
      .click();
    await page
      .getByLabel("Reversal posting date", { exact: true })
      .fill(`${year}-06-02`);
    await page
      .getByLabel("Journal correction reason", { exact: true })
      .fill("Correct contribution in the next open period");
    await page
      .getByRole("button", { name: "Confirm journal reversal", exact: true })
      .click();
    await expect(
      page.getByText(/must fall in an open accounting period/),
    ).toBeVisible();
    await page
      .getByLabel("Reversal posting date", { exact: true })
      .fill(`${year + 1}-01-01`);
    await page
      .getByRole("button", { name: "Confirm journal reversal", exact: true })
      .click();
    await expect(
      page.getByText("posted · Reversed · v2", { exact: true }),
    ).toBeVisible();
    await scan(page);
    await trial(year + 1, "0.00");
    await narrow(page);
    await page.goto(root + "/journals");
    await page
      .getByLabel("Search journals", { exact: true })
      .fill(`Ledger browser regression ${nonce}`);
    await expect(page.getByRole("link", { name: /^JV-/ })).toBeVisible();
  } finally {
    await context.close();
  }
});
