import type { components } from "./generated/purchasing";
export type PurchaseSchemas = components["schemas"];
export type Requisition = PurchaseSchemas["RequisitionRead"];
export type RequisitionPage = PurchaseSchemas["RequisitionPage"];
export type PolicyEnvelope = PurchaseSchemas["PolicyEnvelope"];
export const statusLabel = (status: string) =>
  status === "submitted"
    ? "Awaiting approval"
    : status.charAt(0).toUpperCase() + status.slice(1);
