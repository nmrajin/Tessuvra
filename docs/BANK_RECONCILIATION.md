# Bank reconciliation

Open **General ledger → Bank reconciliation**. Finance readers can review statements. Importing, changing matches, voiding an open statement and closing a reconciliation require the **Reconcile bank statements** company grant and an enabled finance module.

1. Select the active asset account used for this bank balance. Enter the statement reference, inclusive dates, opening balance and closing balance in the ledger currency. The first statement starts from the prior ledger balance. Each following statement begins the day after the previous reconciled statement ends, using its closing balance.
2. Choose **Upload CSV** to download a template with `entry_date`, `reference` and `amount` columns. Preview up to 500 transactions in a UTF-8 CSV file up to 512 KiB. The preview checks dates and ledger precision, shows errors by line and totals the signed movements. You can also paste tab-separated transactions in the same column order, starting with the first transaction. Use YYYY-MM-DD dates, positive amounts for deposits and negative amounts for withdrawals. The opening balance plus transaction amounts must equal the closing balance. For a statement with no transactions, use the paste option with equal opening and closing balances and a blank transaction field.
3. Match each transaction to an unused posted line in the selected ledger account with the same amount and direction. Eligible ledger dates run from the first statement opening date through the current statement end. This includes previously outstanding ledger lines. Choose the correct journal and line when amounts repeat. A match can be cleared while the statement is open.
4. Close when every line is matched and the ledger balance minus net outstanding movements equals the statement closing balance. Tessuvra saves the closing ledger and outstanding balances as reported at that point. Outstanding movements can be matched on a later statement.

Use **Match exact transactions** to match currently unmatched transactions with the same date, journal reference and signed amount. Tessuvra records a match when exactly one bank transaction and one eligible ledger line share those details. Review remaining transactions using the individual match control.

A mistaken open import can be voided with a reason. Tessuvra retains the statement and releases its matches. Closed reconciliations retain their original matches and closing figures. Later ledger postings and period closure remain separate accounting actions. Record fees, interest and other missing ledger activity through the normal journal workflow before matching those statement transactions.

PostgreSQL protects both statement tables by tenant, enforces scoped relationships and verifies import totals and closing balances. Statement actions use the company lock and record audit events. Django admin provides a read-only statement view with a link to the reconciliation workspace.

This workflow supports one ledger line per bank transaction. Bank feeds, grouped matches and foreign-currency statements are follow-up work.
