# Stock control — 6 November 2026

Stock control now tracks receipt quantities, warehouse transfers, issues for company use and physical supplier returns. One shared quantity ledger serves SaaS and standalone installations. Companies can opt into weighted-average valuation and source-linked financial posting before their first movement; see STOCK_VALUATION.md. Physical returns do not create supplier credit notes.

## Working operations

- **Warehouse transfer:** choose distinct active source/destination warehouses and 1–50 distinct stock items. Posting atomically deducts source quantities and adds exactly the same base-unit quantities at the destination. This is an immediate transfer, without an in-transit/dispatch/acceptance state.
- **Stock issue:** record company-use consumption from one warehouse, with a mandatory reason and optional business reference. It is not a customer delivery or a sales reservation.
- **Supplier return:** start from the original posted receipt in purchase-order receipt history. Select quantities from its stock lines; the source warehouse, item and unit come from that receipt. Service acceptance cannot be returned as stock. Aggregate active returns cannot exceed each originally received line, and the original warehouse must have enough stock. Move goods back to that warehouse first if necessary.

Supplier returns preserve the original order's received quantities and do **not** reopen its outstanding commitment. Request replacement goods through a new approved requisition/order. Supplier credits are documented in [supplier accounting](PAYABLES.md). Tax settlement remains open. The original receipt cannot be reversed while any active supplier-return document depends on it.

Each document freezes item/unit labels and keeps its business reference, reason, actor and time. Numbers use company-local years and independent `ST`, `SI` and `SR` counters. Ledger history links to the document. Lists/search and receipt-specific return history are paginated; details contain at most 100 warehouse entries (two per transferred item).

Customer returns start from a posted customer invoice. The return restores saleable stock to its original dispatch warehouse and posts a linked credit note. Correct it through the credit note. See [customer accounting](RECEIVABLES.md).

## Corrections and concurrency

Posted documents have no edit/delete interface. A versioned, reasoned reversal appends opposing movements and preserves the original rows. Transfer reversal requires the destination stock still to be available; reverse dependent issues first. Warehouses receiving restored stock must be active. Archived items can remain in historical corrections; new postings require active stock items/base units and active warehouses.

Company row locks serialize receipts, transfers, issues, returns, reversals, sales reservations, numbering and warehouse changes. Available stock equals on-hand stock minus outstanding sales reservations. A dispatch draws on its own reservation before using available stock. Required outbound quantities are aggregated by warehouse/item before writing; insufficient stock produces a conflict and leaves no document, number or partial movement. Concurrent consumption cannot spend the same stock twice. Transfer entries always balance within one company; cross-company transfers are unsupported.

`GET stock-balances/export/` downloads on-hand, reserved and available quantities per warehouse and item as CSV (`tessuvra-stock-balances-{company}-{date}.csv`), using the same search, warehouse and item filters as the balances list and no `page`. The attachment is UTF-8, quotes every field, prefixes spreadsheet formula starters in text cells, is limited to 5,000 rows (a larger result asks the user to narrow the filters) and records the report name and filters, not row data, in company activity as `inventory.report_exported`. It needs the same grants as the on-screen report plus `inventory.export`, and like the report stays readable when the module is later disabled.

A client UUID token and canonical actor/content hash make document posting retry-safe. Identical retries return the original document, even after reversal; changing content with the same token conflicts. Reversal uses the version opened in the form, and repeating it has no second effect. Supplier returns also check and increment the original receipt version; return reversal increments it again. Background refresh preserves typed quantities and the version opened; returning users explicitly reload to discard stale edits.

New documents require **Stock control** enabled. Supplier returns also require **Purchasing** enabled. Authorized history and corrections remain available after modules are disabled. Read access remains separate from posting grants.

| Action | Required grants |
| --- | --- |
| Read stock documents, balances and movements | `inventory.read` |
| Transfer stock | `inventory.read`, `catalog.read`, `inventory.transfer` |
| Issue stock | `inventory.read`, `catalog.read`, `inventory.issue` |
| Read return source / post supplier return | `inventory.read`, `purchasing.read`; posting also needs `purchasing.return` |
| Reverse a stock document | `inventory.read`, `inventory.reverse`; supplier returns also need `purchasing.read` |
| Maintain warehouse state | `inventory.manage` (plus `inventory.read` for the workspace) |

All four new posting/reversal permissions require MFA enrollment when production mandatory MFA is enabled, including delegated company roles. Django admin exposes stock documents as scoped read-only records with a link to the operational workspace; services own posting, reversal and audit events.

## Database and verification

Migrations 0006/0007 add two tenant-owned document/entry tables, forced tenant RLS, company/actor/warehouse/item-unit/receipt relationships and a composite link from ledger movements to their exact document entry. Movement constraints require exactly one source: a purchase receipt line or a stock-document entry. Signed ledger kinds and source uniqueness prevent duplicate posting/reversal effects. Nullable optional receipt links also have explicit kind/source checks; required scope links do not depend on nullable foreign keys.

The runtime guard now checks **48 forced-policy business tables**. Apply with the migration connection and grant the restricted runtime role access to new tables/sequences before runtime checks. SQLite development tests cannot prove PostgreSQL locking or RLS. CI tests concurrent issues, returns and duplicate transfer reversal, along with missing/wrong tenant context and forged composite references. Browser coverage exercises actual transfers, issues, blocked reversals, supplier returns, corrections, grants, accessibility and mobile layout against the real backend.

## Opening stock and physical counts

In **Stock documents**, select **Opening stock** to enter the initial on-hand quantity for a warehouse item. Opening entries require a warehouse item with no earlier activity. A fully reversed opening can be replaced if it was the item's only activity in that warehouse. When valuation is active, enter the total opening value and select an active opening equity account. Activate valuation before recording costed opening stock in a new company. Companies with existing stock can use the valuation cutover.

Select **Stock count adjustment** and enter the quantity physically counted, including zero. Tessuvra calculates the change against the balance last loaded in the form. A movement after that lookup invalidates the snapshot even if the on-hand quantity returns to its previous amount. A count that would consume reserved stock is rejected. Reload the snapshot and recount after a stock change. The workspace handles one warehouse item per document. The API accepts up to 50 distinct items in the same warehouse per document.

Each correction retains the prior and counted quantities, a reason, and an optional business reference. To reverse a correction, reverse any later active activity for the affected warehouse items first. Quantity-only companies retain the same controls. Valued companies also post the matching cost and journal through [stock valuation](STOCK_VALUATION.md).

### Opening stock CSV import

For many warehouse items, download the template from `GET .../stock-corrections/opening/csv/` (columns `warehouse_code,item_code,quantity,value`) and upload the file to `POST .../stock-corrections/opening/csv/`. The preview accepts up to 500 rows (512 KiB, UTF-8), writes nothing, and reports each row's errors: unknown or inactive warehouse or item, quantity that is not positive or exceeds the item's unit precision, a warehouse item repeated in the file, a bucket with earlier stock history, and a missing value when valuation is active (or a value when it is not). `POST .../stock-corrections/opening/import/` with `client_token`, `rows` and, for valued companies, one active opening `equity_account_id` records every row, or none, under one company lock. Each row posts as its own opening document through the same command as the single entry, with the same grants (`inventory.opening`, `inventory.read`, `catalog.read`, plus `finance.read` when valued), module and MFA checks. Row tokens derive from the import token, warehouse and item, and the documents carry the import token. Repeating the same import returns the stored documents; changed content under the same token returns 409. Reverse an imported opening individually like any other document. The import is audited as `inventory.opening_imported`.

### Physical count sheet CSV import

For a full count, download the template from `GET .../stock-corrections/count/csv/` (columns `warehouse_code,item_code,counted_quantity,value`; `value` is optional) and upload the filled sheet to `POST .../stock-corrections/count/csv/`. The preview accepts up to 500 rows (512 KiB, UTF-8), writes nothing and shows for each row the current on-hand quantity, the quantity reserved for sales orders, the counted quantity, the difference and the bucket's last movement id. Rows whose count equals on-hand are marked `no_change` and are informational, not errors. Errors cover unknown or inactive warehouses and items, negative or malformed quantities, quantities beyond the unit precision, a warehouse item repeated in the file, a count below the reserved quantity, and a missing total `value` when valuation is active and stock is counted into an empty bucket (a value anywhere else is rejected). `POST .../stock-corrections/count/import/` with `client_token`, `reason` and `rows` (each row repeating `warehouse_code`, `item_code`, `counted_quantity`, the previewed `expected_movement_id` and the optional `value`) validates every row under one company lock and posts nothing unless all rows pass. A row whose bucket has moved since the preview is rejected as `Row N: ...`, so stale sheets cannot overwrite newer stock. Unchanged rows are skipped. Changed rows post through the same count command as a single adjustment, one document per warehouse (split at 50 lines), with the same grants (`inventory.count`, `inventory.read`, `catalog.read`, plus `finance.read` when valued), module, MFA and valuation effects. Document tokens derive from the import token and warehouse, and the documents carry the import token. Repeating the same sheet returns the stored documents (200); changed content under the same token returns 409. Reverse an imported count document like any other correction. The import is audited as `inventory.count_imported` with the document, posted-row and skipped-row counts.

## Still open

Historical cost reconstruction, lots/serials, alternate units, in-transit transfers, alternative costing methods, landed costs, return inspection and approval/budget thresholds remain separate increments. Monitoring, rehearsed backups/recovery, identity recovery/email, hosted billing and supported standalone installation/upgrades remain release gates. This is a working procurement and quantity-stock foundation, not the completed universal ERP or a production-ready release.

Manual journals and trial balance are implemented in ACCOUNTING.md. These quantity workflows still do not automatically post financial entries.
