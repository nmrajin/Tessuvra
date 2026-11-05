import { test, expect, chromium } from "@playwright/test";
import { writeFile } from "node:fs/promises";
test("production login Lighthouse audit", async ({}, testInfo) => {
  test.skip(
    process.env.ERP_TEST_BUILD !== "1",
    "Audits the production bundle.",
  );
  test.setTimeout(120_000);
  const chrome = await chromium.launch({
    args: ["--remote-debugging-port=9223"],
  });
  try {
    const { default: lighthouse } = await import("lighthouse");
    const result = await lighthouse("http://127.0.0.1:5173/login", {
      port: 9223,
      output: "json",
      logLevel: "error",
      onlyCategories: ["performance", "accessibility", "best-practices"],
    });
    if (!result) throw new Error("No Lighthouse report");
    const output = testInfo.outputPath("lighthouse.json");
    await writeFile(output, JSON.stringify(result.lhr, null, 2));
    await testInfo.attach("lighthouse", {
      path: output,
      contentType: "application/json",
    });
    console.log(
      "Lighthouse",
      Object.fromEntries(
        Object.entries(result.lhr.categories).map(([key, value]) => [
          key,
          value.score,
        ]),
      ),
    );
    expect(result.lhr.categories.accessibility.score).toBeGreaterThanOrEqual(
      0.95,
    );
    expect(
      result.lhr.categories["best-practices"].score,
    ).toBeGreaterThanOrEqual(0.95);
  } finally {
    await chrome.close();
  }
});
