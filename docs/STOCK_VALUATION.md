# Perpetual stock valuation and linked accounting — 6 November 2026

Valuation is an opt-in extension of the existing purchasing and stock commands, using the same code and schema for SaaS and standalone. It uses moving weighted-average cost **per warehouse and item**, in the company's fixed ledger currency. It does not certify statutory accounting compliance or replace invoice matching.

## Activation and transition

Enable General ledger, configure its precision/chart/open accounting periods, then open **Stock valuation**. Activation requires `finance.read`, `finance.configure`, `inventory.read` and `inventory.manage`; the production finance-configure MFA policy applies. Native Django admin calls the same activation service.

Select four distinct active accounts: inventory asset (asset), goods received not invoiced / GRNI (liability), company-use consumption (expense) and supplier-return variance (expense). Mappings are permanent in this increment and mapped accounts cannot be archived. Activation is serialized against stock commands. Identical setup retries return the existing setup; different mappings conflict.

Standard activation takes place before the first stock movement. Companies with a clean movement history can then post valued opening balances.

### Existing stock

Choose **Migrate existing stock into valuation** in the Stock valuation workspace. Review the current warehouse quantities, download the value template, and enter each bucket's verified total cost in the company currency. Paste the completed CSV, choose an active equity offset account, and provide a cutover reference. The snapshot covers up to 5,000 warehouse items with nonzero balances. Correct quantities or negative balances before taking the snapshot. Any stock movement after the snapshot requires a reload and verification.

The cutover runs on the current company date in an open period. It preserves quantities, reservations and old stock documents. It records a new per-warehouse cost baseline using the entered values. The journal adjusts inventory only by the difference from the inventory control balance through that date, with the corresponding equity offset. A matching balance needs no journal. Account mappings and the cutover are permanent.

Valuation reports begin on the cutover date. Pre-cutover movements retain their original history. Returns and reversals that require a historical source cost are blocked for those documents. Reconcile a physical difference through a new count adjustment. Historical supplier accruals and old vendor balances require separate finance migration.

## Costs and posting rules

Every stock command already holds the company row lock and an atomic transaction. After activation it adds immutable cost records, a source posting, optional journal and audit before committing. Failure rolls back stock, costs, document/journal counters and versions together. Receiving/stock action grants authorize these narrowly generated journals; they do not grant arbitrary manual journal posting or visibility of costs.

| Operation | Cost | Accounting |
| --- | --- | --- |
| Stock receipt | Received quantity × frozen PO unit price, rounded per receipt line | Debit inventory; credit GRNI |
| Warehouse transfer | Source warehouse moving average; exact same value added to destination | No journal: one inventory control account, zero net company value |
| Company-use issue | Source warehouse moving average | Debit consumption expense; credit inventory |
| Supplier return | Remove current warehouse moving-average value; allocate the original receipt's clearing value | Debit GRNI, credit inventory; difference to configured return-variance expense account |
| Opening stock | Entered total value in ledger currency | Debit inventory and credit the chosen active opening equity account |
| Stock count adjustment | Moving average for an existing bucket. An increase from zero uses the entered total value | Inventory and the configured stock issue expense account offset the adjustment |
| Source reversal | Exact inverse of the original cost entries and journal | New linked journal with swapped original lines, if the original had one |

All currency arithmetic uses Decimal/PostgreSQL NUMERIC. Costs round half up to the ledger's configured 0–4 decimal places. Exhausting a stock bucket consumes its exact remaining value, so a zero quantity cannot retain a rounding residual. Partial returns allocate the original receipt value cumulatively; the last returned unit carries its remaining clearing cent. Purchase-order totals remain four-place commercial amounts and can differ from receipt valuation totals due to receipt-line currency rounding.

All posting dates use the company's current local date; no stock backdating input is exposed, and dates cannot move backwards after a timezone/clock change. A matching open accounting period is required, including transfers and free stock. Company, PO and ledger currency must match. New valued transactions require finance enabled; authorized source corrections remain possible when modules are disabled. Service-only receipts retain their purchasing rules, with no stock-accounting period/module prerequisite; their lines have no stock cost or automatic journal. Mixed receipts value only their stock lines. Free stock and zero-value transfers retain the full cost trail without a zero-total journal.

## Corrections and dependencies

Posted cost records, source postings and valued quantity movements cannot be edited or deleted. Automatic journals identify their stock origin and cannot be edited, cancelled, independently posted or reversed through manual journal commands. Correct the source receipt or stock document instead.

A correction rejects later **active** valued movements for each affected warehouse/item. Reverse those dependent documents first, in reverse order. Fully unwound later transactions no longer block, but the current quantity/value must still match the original document's final bucket state. A reversal can restore the original exact value without silently repricing intervening operations. Existing stock availability and supplier-return receipt dependencies also apply. Closed target dates reject corrections atomically; original closed-period history stays intact.

## Workspace, API and reconciliation

The generated accounting contract now includes:

- `stock-valuation/` GET and activation POST, and `stock-valuation/cutover/` snapshot GET and cutover POST;
- `stock-postings/` paginated source history, optional `receipt_id` / `document_id`, and `stock-postings/{id}/` bounded movement detail;
- `stock-values/?as_of=YYYY-MM-DD&page=...` warehouse/item values and all-page totals.

All endpoints require both finance and inventory read grants, with verified tenant/company scope. The workspace uses decimal-string money display, paginated account lookups, explicit permanent-mapping acknowledgement, accessible labels/tables, and mobile horizontal table scrolling. Journals link back to the accounting trail. Source history includes reversal records and zero-value postings.

As-of valuation selects the last finalized cost record per warehouse/item through the chosen business date. It compares the all-page inventory total with the actual posted inventory-account balance through that date. Manual journals against the control account are permitted but produce a visible difference. Shared company report locks keep rows, totals and ledger sums consistent with concurrent commands. This is a value reconciliation, not a complete stock-count or accounting-completeness certification.

## Database safeguards and validation

Three new tables have forced tenant RLS and composite setup/source/journal/movement/item/warehouse/actor scope constraints. Runtime deployment checks now require **43 protected tables and forty-three enabled guards**, including the five existing general-ledger guards. New guards enforce fixed setup, append-only ordered cost chains, source movement coverage, receipt/average/transfer cost formulas, cumulative return clearing, balanced source-matching journals, finite amounts, exact reversals and immutable valued movements. Functions use the invoking role and company locks, without SECURITY DEFINER. Valuation validates accounts and costs during posting. Correction documents also verify complete quantity and valuation records at transaction commit. Supported services never commit an unfinished posting; incomplete direct database writes are outside the application command interface.

Backend tests exercise SaaS/standalone lifecycles, weighted averages/transfers/exhaustion, returns/variances/last-cent allocation, free stock, historical migration rejection, delegated receiving, currency/period/module controls, and manual-control-account differences. PostgreSQL-only cases cover exact large values, restricted-role RLS, immutable records, tampered cost/journal rejection and concurrent issues. Browser coverage uses the production build and real backend for activation, source journals, reconciliation, source corrections, denied reads, axe and mobile checks. See exact runner results in the draft PR/MR.

## Remaining scope

Historical cost reconstruction, pre-cutover supplier balance migration, inventory write-downs/NRV, landed costs/tax/freight/discount allocation, invoice adjustments that revalue stock, supplier refunds, FX, lots/serials, alternative costing methods, posting-account remapping and backdated stock reconstruction remain open. A supplier return records the physical movement and accrual adjustment. PAYABLES.md describes the separately recorded supplier credit note. Sales fulfilment/COGS and production costing await their business modules. Operational, identity-recovery, commercial and installer release gates still apply.

Design references: [IAS 2 inventory cost overview](https://www.ifrs.org/issued-standards/list-of-standards/ias-2-inventories/) and [PostgreSQL 18 exact numeric types](https://www.postgresql.org/docs/18/datatype-numeric.html). Weighted-average cost is one supported formula; full inventory accounting also needs the unimplemented adjustments described above.

Customer returns restore the original dispatch's stock cost to the original warehouse. Partial returns allocate that cost cumulatively. A linked credit note records the separate revenue and receivables effect. Correct the return through [customer accounting](RECEIVABLES.md).
