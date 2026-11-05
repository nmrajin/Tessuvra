import type { components } from "./generated/master-data";

export type MasterSchemas = components["schemas"];
export type Unit = MasterSchemas["UnitRead"];
export type Item = MasterSchemas["ItemRead"];
export type Partner = MasterSchemas["PartnerRead"];
export type MasterRecord = Unit | Item | Partner;
export type MasterKind = "units" | "items" | "partners";
export type MasterPage =
  | MasterSchemas["UnitPage"]
  | MasterSchemas["ItemPage"]
  | MasterSchemas["PartnerPage"];
