import type { components } from "./generated/accounting";
export type FinanceSchemas = components["schemas"];
export function moneyText(value: string, places: number) {
  const [whole, fraction = ""] = value.split(".");
  return places
    ? `${whole}.${fraction.padEnd(places, "0").slice(0, places)}`
    : whole;
}
