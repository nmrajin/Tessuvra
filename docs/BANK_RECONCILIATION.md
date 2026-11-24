# Bank reconciliation

Open **General ledger → Bank reconciliation**. Finance readers can review statements. Importing, changing matches, voiding an open statement and closing a reconciliation require the **Reconcile bank statements** company grant and an enabled finance module.

1. Select the active asset account used for this bank balance. Enter the statement reference, inclusive dates, opening balance and closing balance in the ledger currency. The first statement starts from the prior ledger balance. Each following statement begins the day after the previous reconciled statement ends, using its closing balance.
2. Paste up to 500 tab-separated transactions with date, bank reference and signed amount in that order. Start with the first transaction row and use YYYY-MM-DD dates. Deposits are positive and withdrawals are negative. The opening balance plus transaction amounts must equal the closing balance. For a statement with no transactions, enter equal opening and closing balances.
3. Match each transaction to an unused posted line in the selected ledger account with the same amount and direction. Eligible ledger dates run from the first statement opening date through the current statement end. This includes previously outstanding ledger lines. Choose the correct journal and line when amounts repeat. A match can be cleared while the statement is open.
4. Close when every line is matched and the ledger balance minus net outstanding movements equals the statement closing balance. Tessuvra saves the closing ledger and outstanding balances as reported at that point. Outstanding movements can be matched on a later statement.

A mistaken open import can be voided with a reason. Tessuvra retains the statement and releases its matches. Closed reconciliations retain their original matches and closing figures. Later ledger postings and period closure remain separate accounting actions. Record fees, interest and other missing ledger activity through the normal journal workflow before matching those statement transactions.

PostgreSQL protects both statement tables by tenant, enforces scoped relationships and verifies import totals and closing balances. Statement actions use the company lock and record audit events. Django admin provides a read-only statement view with a link to the reconciliation workspace.

This workflow supports one ledger line per bank transaction. Bank feeds, automatic matching, grouped matches and foreign-currency statements are follow-up work.
