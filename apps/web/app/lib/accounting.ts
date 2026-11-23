import type { components } from "./generated/accounting";
export type FinanceSchemas = components["schemas"];
export function moneyText(value: string, places: number) {
  const [whole, fraction = ""] = value.split(".");
  return places
    ? `${whole}.${fraction.padEnd(places, "0").slice(0, places)}`
    : whole;
}

export async function invalidateStockAccounting(
  client: import("@tanstack/react-query").QueryClient,
) {
  await Promise.all(
    [
      "stock-values",
      "payables",
      "payables",
      "stock-postings",
      "stock-posting",
      "finance-journals",
      "finance-journal",
      "finance-trial",
      "finance-masters",
    ].map((key) => client.invalidateQueries({ queryKey: [key] })),
  );
}
