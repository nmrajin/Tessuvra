# Customer accounting

Enable General ledger and configure three distinct active accounts in **Customer accounting** or Django admin. Select an asset account for customer receivables, an income account for sales, and an asset account for bank or cash. Supplier and customer settlement may use the same bank account. Keep the receivable control account separate from bank and inventory. The company mappings stay fixed after setup.

## Invoice and collect

1. Open a posted fulfillment from Sales orders or choose **New customer invoice** from Customer accounting. One active invoice can cover each fulfillment, so separate partial deliveries can be billed separately.
2. Review the delivered quantities and frozen sales prices. Each line rounds half up to the ledger precision before summing. Enter a due date on or after the company posting date. Posting allocates a company-local `CI-` number and debits receivables with an offsetting sales revenue credit.
3. Record a settled collection against the invoice using the bank or cash reference. A collection debits the configured settlement account and credits receivables. Partial collections are supported and the outstanding amount caps the next collection.
4. Correct a mistake with a reasoned reversal. Reverse active invoice activity before reversing an invoice. Reverse the invoice before reversing fulfillment. Corrections retain the original documents and append exact opposite journal entries. A corrected fulfillment can be invoiced again under a new invoice number if it remains posted.

**Allocated collections.** One customer payment can be split across 2 to 50 distinct open invoices of the same customer with `POST receivables/collections/allocated/` (`receivables_collection_allocate`), using the same `receivables.collect` grant, open-period, module and MFA rules as a single collection. Send a client token, the customer, the payment reference and each invoice with its amount. Every amount must be positive, at the ledger precision and no more than that invoice's outstanding balance. The command creates one ordinary collection and journal per invoice under a single company lock and shares the payment reference, so any failure creates nothing. Each entry stores the request token as its allocation token, and a replay with the same token and request returns the stored entries without recomputing, while a changed request, or a token already used as a plain submission token, is rejected with a conflict. The response lists the entries and their total. There is no group reversal: reverse each entry on its own, which restores only that invoice's balance. Reconcile the payment to one bank deposit with grouped matching (see [bank reconciliation](BANK_RECONCILIATION.md)).

Posting uses the company's current business date and an open accounting period. The ledger and sales order must use the same currency. These invoices use the agreed prices before tax. Fulfillment with a zero invoice total remains visible in order history. Collections record external settlement.

Customer accounting lists open and historical documents, links invoices to sales orders and journals, and shows outstanding and overdue balances. Its reconciliation compares invoice balances after all posted transactions against the receivables control account. Manual adjustments to that account appear as differences.

## Customer aging

Open **Customer accounting → Customer aging report** to review balances for an accounting date. Invoices appear under the customer code in current, 1–30, 31–60, 61–90 or 91+ days overdue by due date. Customer credits appear separately and reduce the net receivable. The report includes transactions and reversals posted through the selected date. All-customer totals span every page and reconcile against receivables control at the same cutoff.

`GET receivables/aging/export/?as_of=YYYY-MM-DD` downloads the aging report as CSV (`tessuvra-customer-aging-{company}-{date}.csv`): one row per customer with the five buckets, credits and net, then `Total`, `Ledger control total` and `Difference` rows. The attachment is UTF-8, quotes every field, prefixes spreadsheet formula starters in text cells, is limited to 5,000 rows (a larger result asks the user to narrow the filters) and records the report name and filters, not row data, in company activity as `accounting.report_exported`. It needs the same grants as the on-screen report plus `finance.export`, and like the report stays readable when the module is later disabled.

`GET receivables/export/` downloads the customer documents list (invoices, collections, returns, refunds and credit applications) as CSV (`tessuvra-customer-documents-{company}-{date}.csv`) with the list's columns, including outstanding. It accepts the list's `search`, `invoice_id`, `open_only` and `credit_only` filters without `page`, needs the same grants as the list plus `finance.export`, is limited to 5,000 rows and records the report name, filters and row count in company activity as `accounting.report_exported`.

## Return saleable goods

Open the invoice and choose **Record customer return**. Enter quantities from the original stock dispatch and a reason. Each selected quantity must fit within the original dispatch after earlier returns. The command restocks the original warehouse and posts a numbered pre-tax credit note in one transaction.

The credit reduces the invoice balance at its original price. Partial returns allocate the rounded original line amount cumulatively so the last return preserves the final cent. An invoice already paid can show a customer credit. When stock valuation is active, return cost uses the original dispatch cost and credits the stock issue expense account. The stock return and both journals are linked in history.

Correct the latest credit note on that invoice before correcting an earlier one. A credit note reversal also reverses its stock return and cost. The original posting stays valid if later stock activity prevents that correction. Post a new sales order for replacement goods.

## Settle a customer credit

Use **Customer credits only** to find invoices with available credit. Open an invoice and choose **Record refund** to record a settled bank or cash payment using its external reference. A refund debits receivables, credits the configured bank or cash account, and reduces the credit available on that invoice.

Choose **Apply credit to another invoice** to move some or all of the credit to an outstanding invoice for the same customer within the same company. A numbered application records equal debit and credit lines on the receivables control account, each with its invoice reference. The application changes both invoice balances and leaves net receivables unchanged. Both invoices show the application in their activity.

Each settlement needs an open accounting period and is limited to the credit available when posted. An application is also limited by the destination invoice's outstanding balance. Correct a mistaken settlement using its reversal. Reverse a refund or application before removing a collection or credit note that it still relies on.

## Opening customer invoices and credits

Use the opening import before the company starts customer posting. The receivables control account must have no posted activity and the company must have no customer transactions. Set an opening date that is today or earlier in an open period, choose an active equity offset account, and enter the reconciled receivables control total from the previous system. The company role needs the **Import customer opening balances** grant (`receivables.import_opening`), alongside finance and receivables read access. Production requires MFA for it.

Each row is an `invoice` or a `credit` for an active customer in the company, with an external `reference`, a `document_date` on or before the opening date, a positive amount at ledger precision and, for invoices, a `due_date`. References are unique per kind within the batch and are stored upper-case. A batch has 1 to 500 rows and needs at least one invoice. The declared control total is net: invoices minus credits must equal it, and the net must be positive.

`GET receivables/opening/csv/` downloads the template (`customer_code`, `reference`, `kind`, `document_date`, `due_date`, `amount`) and `POST receivables/opening/csv/` previews a UTF-8 file up to 512 KiB, reporting errors by CSV line without posting. `GET receivables/opening/` shows the batch or the reason it is blocked, and `POST receivables/opening/` imports it with a retry token, reference, opening date, offset account, control total and the previewed `documents`. Posting revalidates everything under the company lock and writes all rows atomically; a replay with the same token and content returns the stored batch, and a different token or content is a conflict because a company has one batch. The list endpoint filters by `opening_id`.

Each opening invoice debits receivables control and credits the equity account on the opening date. Each opening credit debits the equity account and credits receivables control. Rows are stored as customer entries linked to the batch with no fulfillment; they carry the customer, a customer-name snapshot, the document date and, for invoices, the due date. Opening invoices appear in customer aging by due date, in the control-account reconciliation, and can be collected singly or in an allocated collection together with fulfillment invoices of the same customer. They can receive credit applications. They cannot be returned for stock because they have no dispatch.

An opening credit has an unapplied balance of its amount less active applications and refunds. It can fund a credit application onto any open invoice of the same customer, including opening invoices and invoices posted later, and a customer refund, each limited to the unapplied balance and, for applications, the destination balance. The source id in those requests may be an invoice carrying credit or an opening credit.

Reverse an opening invoice or credit through the normal reversal, but only after every active collection, refund and application that relies on it is reversed. The reversal is an append-only linked entry with the exact opposite journal; it does not reopen the batch, so no further opening rows can be added. PostgreSQL adds the `accounting_receivableopening` table (forced tenant policy, composite company, setup, equity-account and actor relationships) with immutable-batch and commit-time total guards (`acct_receivable_opening`, `acct_receivable_opening_commit`), and extends the receivable entry, journal and settlement guards to validate opening rows, customers, dates and balances. Django admin shows the batch read-only. There is no browser screen for this import yet; use the API or CSV endpoints.

## Access and integrity

Reads require finance and receivables access. Finance configurators can set accounts for their company. Separate grants control opening-balance import, invoice posting, collection, customer returns, refunds, credit applications and reversal. Production requires MFA for each. Customer returns also require inventory read access and an enabled Inventory module. Reversing a return and credit note requires inventory reversal access. Disabled finance preserves read and correction access.

Commands lock the company and bind retries to actor, source and content. PostgreSQL applies company and tenant relationships and forced row security to setup and documents. It validates source quantities and prices, locks collection balances, checks journal postings and blocks dispatch reversal while an invoice remains active.

Returns of damaged goods, returns without a positive credit, service credits, tax, invoice document delivery and foreign currency remain open. See [bank reconciliation](BANK_RECONCILIATION.md) for posted bank movements.
