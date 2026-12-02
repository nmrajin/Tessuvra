# Purchase orders and receipt stock — 6 November 2026

The shared SaaS/standalone application now carries an approved requisition through purchase-order issue, partial receipt and a permanent receipt stock ledger. This is a procurement and quantity-tracking slice; it does not implement a complete inventory, accounting or statutory invoicing system.

`GET purchase-orders/export/` downloads the purchase order list as CSV (`tessuvra-purchase-orders-{company}-{date}.csv`) with number, created time, requisition, supplier, currency, total and status. It accepts the list's `search` filter without `page`, needs `purchasing.read` plus `orders.export`, is limited to 5,000 rows, quotes every field, prefixes spreadsheet formula starters and records the report name, filters and row count in company activity as `purchasing.report_exported`.

## Supported workflow

1. Enable **Purchasing** in published Company settings. Maintain the catalog and active supplier records, submit a requisition and obtain independent approval.
2. A buyer with purchase-read, supplier-read and `purchasing.order` grants issues an order from that approved requisition. Exactly one price is required for every approved line. Quantities/base units come from the approved document. One requisition creates one order; its source cannot be reused, including after cancellation. Create a new approved requisition for a replacement commitment.
3. Issuance allocates `PO-{company-local-year}-{counter:06d}` and freezes supplier identity/address, currency, item/unit snapshots, quantities, unit prices and net amounts. Exact decimal arithmetic uses four decimal places for prices and line amounts; line amounts round half up to four places before summing. These are pre-tax commercial amounts, not currency-rounded tax invoices, payable recognition or general-ledger postings.
4. Set up a warehouse through the workspace or scoped Django admin. Stock receipt posting additionally requires **Stock control** enabled and inventory-read permission to select an active company warehouse. Service-only acceptance uses no warehouse and creates no stock movement.
5. A receiver with `purchasing.receive` records actual accepted quantities against order lines. Receipts can be partial. Zero, negative, excess-precision, duplicate, foreign and over-outstanding lines are rejected. Failed receipts allocate no number and make no stock change.
6. Each posted receipt receives a `GR-…` number. Stock items create positive immutable movement rows in their base units. Service lines remain in receipt history without affecting on-hand stock. On-hand quantities are the sum of the scoped ledger, never a client-supplied balance.
7. An authorized operator with `purchasing.reverse` can correct an entire receipt using a reason and current receipt/order versions. The original document stays visible; a compensating negative entry is appended for each original stock entry. A receipt can be reversed once. Reversal restores outstanding order quantities. Physical supplier returns are separate documents (STOCK_CONTROL.md); active returns must be reversed before correcting the original receipt.
8. Orders with no active receipts can be cancelled with a reason. Active receipts must be reversed first. A warehouse with nonzero stock cannot be archived. Stable warehouse codes cannot be reassigned.

New issuing/receiving is blocked when Purchasing is disabled. Disabling receipt stock additionally blocks new stock receipts. Authorized document/ledger history, receipt corrections and valid cancellations remain available. Existing orders can be received after a supplier is archived; their supplier snapshot remains historical. New orders require an active supplier, and new receipts require active items/units.

## Safety and access

- Company-row locks serialize source commitment, numbering, receipt posting/reversal and warehouse changes. Concurrent over-receipts and duplicate reversals have one effect. Each posting increments the order version; stale actions fail with 409.
- Identical order-issue retries return the original order, using a canonical actor/content hash and unique requisition ownership. Receipt creation uses a client UUID token and canonical actor/content hash. Reuse with different content conflicts. A retry never revives cancelled/reversed documents.
- The receipt form keeps the version opened and retains typed quantities on background refresh; reloading the form is explicit. Draft request editors retain unsaved text and already enforce stale-save rejection.
- Purchasing-read grants cover order/receipt reads. Separate order/receive/reverse grants control mutations. `inventory.read` covers warehouses, balances and movements; `inventory.manage` maintains warehouses. Grant both read and manage actions for the workspace. Production mandatory MFA also applies to order issue/cancellation and receipt reversal, including custom roles.
- Shared backend services own all writes. Warehouse maintenance in Django admin uses that service and expected versions. Orders, receipts and stock movements are read-only in admin; no business delete API exists.

Seven additional tenant-owned tables are protected by forced PostgreSQL policies and composite source/order/receipt/item-unit/warehouse/actor relationships. The runtime schema guard now requires **47 protected business tables**. Apply migrations with the separate migration role, grant the restricted runtime role access to new tables/sequences, then run deployment checks. SQLite cannot establish row-lock/RLS behavior.

The generated purchasing OpenAPI/TypeScript contract covers orders, receipts, warehouses, balances and movements. Lists and lookups use server pagination/search. Order lists return summaries; details load bounded order lines; a separately paginated receipt-history endpoint loads deliveries. Stock ledger filters accept scoped warehouse/item IDs. Historical raw document identifiers and actor attribution remain retained.

## Explicit remaining scope

Purchase-order approval/budget thresholds, blanket or split orders, tax/freight/discount allocation, currency conversion, goods inspection/rejection, split-invoice matching, inventory opening adjustments, alternative costing methods and stock counts remain separate modules. STOCK_CONTROL.md describes physical supplier returns, quantity transfers and issues, and the stock availability rules for sales reservations. STOCK_VALUATION.md describes opt-in valuation and linked financial posting. Neither delivery mode is claimed production-ready; identity recovery, billing/installer/upgrade tooling, monitoring and rehearsed backup/TLS acceptance remain open.

Manual journals and trial balance are implemented in ACCOUNTING.md. These quantity workflows still do not automatically post financial entries.
