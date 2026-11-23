# Customer accounting

Enable General ledger and configure three distinct active accounts in **Customer accounting** or Django admin. Select an asset account for customer receivables, an income account for sales, and an asset account for bank or cash. Supplier and customer settlement may use the same bank account. Keep the receivable control account separate from bank and inventory. The company mappings stay fixed after setup.

## Invoice and collect

1. Open a posted fulfillment from Sales orders or choose **New customer invoice** from Customer accounting. One active invoice can cover each fulfillment, so separate partial deliveries can be billed separately.
2. Review the delivered quantities and frozen sales prices. Each line rounds half up to the ledger precision before summing. Enter a due date on or after the company posting date. Posting allocates a company-local `CI-` number and debits receivables with an offsetting sales revenue credit.
3. Record a settled collection against the invoice using the bank or cash reference. A collection debits the configured settlement account and credits receivables. Partial collections are supported and the outstanding amount caps the next collection.
4. Correct a mistake with a reasoned reversal. Reverse active collections before reversing their invoice, and reverse the invoice before reversing fulfillment. Corrections retain the original documents and append exact opposite journal entries. A corrected fulfillment can be invoiced again under a new invoice number if it remains posted.

Posting uses the company's current business date and an open accounting period. The ledger and sales order must use the same currency. These invoices use the agreed prices before tax. Fulfillment with a zero invoice total remains visible in order history. Collections record external settlement.

Customer accounting lists open and historical documents, links invoices to sales orders and journals, and shows outstanding and overdue balances. Its reconciliation compares all posted invoice and collection activity against the receivables control account. Manual adjustments to that account appear as differences.

## Access and integrity

Reads require finance and receivables access. Finance configurators can set accounts for their company. Separate grants control invoice posting, collection and reversal, with production MFA for each. Disabled finance preserves read and correction access.

Commands lock the company and bind retries to actor, source and content. PostgreSQL applies company and tenant relationships and forced row security to setup and documents. It validates source quantities and prices, locks collection balances, checks journal postings and blocks dispatch reversal while an invoice remains active.

Tax, credit notes for customer returns, invoice document delivery, multi-invoice payment allocation, foreign currency and bank reconciliation remain separate work.
