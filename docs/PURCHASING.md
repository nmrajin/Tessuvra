# Purchase requisitions

This increment implements the request and independent-approval portion of purchasing in the shared SaaS/standalone application. An approved requisition is permission to proceed with procurement; it does not itself create a purchase order or stock/accounting entries. Purchase orders and receipt stock now build on approved requests; see FULFILLMENT.md.

## Company setup

1. Maintain Units and Items. Quantities use each item's immutable base unit and its allowed decimal precision. Optional suppliers must be active supplier Partners in the same company; optional work references must belong to that company.
2. Grant requester roles `purchasing.read`, `purchasing.create` and `catalog.read`. Add `partners.read` / `work.read` only when their optional selectors are needed. Grant `purchasing.manage` for managing other people's drafts/cancellations, and `purchasing.approve` to independent approvers. Read grants alone never allow writing.
3. Configure the company Approval policy, in the workspace or Django admin. Select 1–50 active company approvers and require 1–10 decisions. Each selected person must currently have both document-read and approval permission. Inactive or no-longer-eligible selections are excluded from the next policy form; saving that correction still requires explicit review and the current version. Policy edits require `purchasing.configure`, an expected version and production MFA enrollment.
4. Publish Company settings with **Purchasing** enabled. This exposes the implemented capability only; other unimplemented modules remain unavailable.

## Document behavior

| State/action | Rules |
|---|---|
| Create draft | Requester permission, active module, 1–50 distinct items, positive quantities and scoped references |
| Save draft | Creator with create permission or a requisition manager; expected version; submitted documents cannot be edited |
| Submit | Revalidates current item/unit/supplier state and grants; enough independent active approvers required |
| Number | Allocated at successful submission as `PR-{company-local-year}-{counter:06d}`, separately per company/year |
| Approve | Current approval permission plus inclusion in the saved policy; requester and submitter excluded; one vote per person |
| Quorum | Remains awaiting approval until the saved count is reached; any rejection immediately rejects the document |
| Reject/cancel | Reason required; cancellation allowed only for drafts or pending documents by requester/manager |
| Terminal records | Approved, rejected and cancelled documents retain their number, snapshots, attribution and decisions; no delete endpoint |
| Module disabled | New drafts/edits/submissions blocked; history, pending decisions and valid cancellations remain available |

Submission saves item names/codes, unit semantics, supplier/work names and the policy's version/approver list/quorum. Later master or policy edits do not rewrite those snapshots. Current access revocation still applies, so a revoked approver cannot act using an older policy. If revocations leave no viable quorum, a manager can cancel the pending document; it cannot silently switch to a more permissive policy.

Creating a draft requires a client UUID token. Identical retries return the original document; reuse with different content conflicts. All other writes require the version just read, so stale/replayed actions conflict instead of repeating an effect. The company lock serializes grants, masters, configuration, numbering and document actions. Failed submissions consume no number. Numbers are never reused after cancellation. These are internal request identifiers, not statutory invoice numbering.

Django admin edits approval policy through the same service. Requisition records are read-only there and link to their operational workspace, preserving the shared command path and decision history. Lists return document summaries; lines, snapshots and decisions load on the detail endpoint. Lists and selectors have server pagination and search; no first-page-only selector truncation.

## CSV draft import

`GET requisitions/csv/` returns the template (`item_code`, `quantity`, `note`). `POST requisitions/csv/` (multipart: `file` plus optional `supplier_id` and `work_reference_id`) previews up to 50 rows without writing: item codes match active items with active units in the company case-insensitively, quantities must be positive, at most six decimals and within the unit's precision, duplicate items are flagged, and the response lists per-row errors and header issues. `POST requisitions/import/` takes JSON `client_token`, the ordinary header fields (`title`, `purpose`, `needed_by`, `supplier_id`, `work_reference_id`) and `lines` of `item_code`, `quantity`, `note`. It resolves the codes and creates one draft through `save_requisition`, so the grants (`purchasing.create`, `purchasing.read`, `catalog.read`, plus `partners.read` or `work.read` when selected), module check, audit event and retry semantics are identical: a replay returns the original draft with 200, changed content conflicts with 409. Bad rows return 400 with `fields.rows` messages of the form `Row N: ...` and nothing is written. The imported draft is submitted and approved through the normal workflow. No tables or migrations are added.

## Isolation and contracts

Five purchasing tables extend `TenantOwned`. Migration 0002 forces PostgreSQL tenant policies and composite company/document/item-unit/actor/reference relationships. The production runtime-role check now requires all 48 protected business tables. Apply migrations using the separate owner role, grant runtime access to newly created tables/sequences, then check with the restricted runtime role.

`manage.py export_purchasing_contract` generates `contracts/purchasing.openapi.json`; `npm run contract:generate` generates its TypeScript types alongside master data. Both CI pipelines reject contract drift, run actual PostgreSQL locking/RLS tests, and run the real browser workflow with separate requester/approver identities. SQLite development tests do not establish locking or RLS correctness.

Purchase orders with unit prices, partial receipts and entry reversals are now implemented in FULFILLMENT.md. STOCK_CONTROL.md adds physical returns; STOCK_VALUATION.md adds opt-in costing and automatic stock journals, alongside the manual ledger in ACCOUNTING.md. Vendor price lists, tax calculations, currency conversion, supplier invoice/credit-note matching and financial settlement remain follow-ups.
