# Manual general ledger — 6 November 2026

The General ledger module provides company-scoped accounts, accounting periods, manual journal preparation, posting, exact reversals and a cumulative trial balance. Hosted SaaS and standalone installation use the same services, schema and controls. Clean-history companies can activate warehouse stock valuation and automatic source-linked journals (STOCK_VALUATION.md). PAYABLES.md covers receipt-matched supplier bills, credits and payment records. Customer invoices, collections and linked return credits are described in [customer accounting](RECEIVABLES.md). Historical stock migration and tax settlement remain open.

## Setup and configuration

A finance configurator initializes one ledger per company. It snapshots the company's three-letter currency and chooses **0–4 posting decimal places**. Currency and precision are fixed at setup, including through database guards. Company profile currency changes do not rewrite the ledger. This is a single-currency book without currency conversion or parallel books.

The **independent posting** policy is versioned and audited. Each new journal snapshots the current policy; later policy changes apply to new drafts. When enabled, every person who creates or edits the draft remains a recorded preparer and cannot post it. A different user with a posting grant must post. Smaller companies may explicitly configure preparer posting; the posting grant and production MFA requirement still apply.

Accounts have stable codes and classifications (asset, liability, equity, income, expense), editable names, version checks and archival. Archived accounts remain in reports. Manual posting requires active accounts; exact reversal may use an archived source account. Account maintenance and ledger policy share services between the workspace, API and scoped Django admin.

Periods have explicit inclusive dates and cannot overlap in one company. Unused period dates can be corrected; codes are fixed after creation and dates are fixed once any journal references the period. Closing/reopening requires a current version and a reason. Move or cancel draft journals before closing. A journal date must fall in an open period when saving or posting. Closing controls do not delete existing entries.

## Journal workflow

1. Enable **General ledger** in published Company settings. Configure the ledger, chart and periods.
2. Prepare a draft with an explicit date, description, optional reference and 2–100 lines. Each line selects one company account and supplies one positive debit or credit, with zero on the other side. Amounts must be finite, nonnegative and exactly representable at the ledger's precision; excess precision is rejected rather than silently rounded. Each amount is below 10^20 currency units.
3. Drafts may be unbalanced while being prepared. Editing requires the version opened in the form; background refresh retains typed data. Every editor is retained in the preparer set. A UUID token and canonical actor/content hash make creation retry-safe; changed content using the same token conflicts.
4. An authorized independent poster (when required) posts only when positive total debits exactly equal credits. Submitted lines freeze account labels and preserve exact decimal amounts. Posting allocates `JV-{journal-date-calendar-year}-{counter:06d}` under the company lock, with poster/time attribution and audit.
5. Posted journals and lines have no edit/delete interface and are protected by PostgreSQL triggers. A cancelled draft is also retained with its reason and frozen labels. Number allocation rolls back with failed posting.
6. A privileged reverser chooses an open posting date and a reason. The original entry remains posted; a linked new posted entry copies the original accounts/positions/labels and swaps every debit and credit. The source may belong to a closed period. The reversal's target period must be open.
7. One original journal has at most one reversal. Repeating the same actor/date/reason returns that reversal; different content conflicts. A reversal cannot itself be reversed in this increment; use a new reviewed manual correcting journal if needed. Original and reversal both remain in reports, so their effects cancel only from the reversal's posting date onward.

Normal draft creation/editing and posting require the module enabled. Authorized history, draft cancellation, period maintenance and reversal remain available when the module is disabled. Completed-operation retries do not create new effects or revive documents.

## Reports and bounded reads

The trial balance includes **all posted journal lines through an explicit as-of date**, including original and reversal entries and archived accounts. It is cumulative from ledger inception; it does not automatically close income/expense accounts at year end or produce financial statements. Debit/credit turnover and net debit/credit balance totals cover the entire report, even when its account rows span multiple pages. No account-search filter silently changes the totals.

Accounts, periods and journal histories use server search/pagination. Journal list totals are aggregated only for the selected page; detail loads at most 100 lines. Reports use company-scoped exact PostgreSQL NUMERIC sums. A shared company lock keeps totals, labels and page rows consistent during a report; other reports can read concurrently and writers wait until the report transaction completes. Display formatting trims validated trailing decimal places without converting monetary values to JavaScript numbers. SQLite is an explicit development convenience and cannot establish high-value financial numeric correctness, concurrency or RLS.

## Grants and administration

| Action | Required grants |
| --- | --- |
| Read ledger, chart, journals and trial balance | `finance.read` |
| Initialize ledger / change new-journal policy | `finance.read`, `finance.configure` |
| Maintain accounts | `finance.read`, `finance.accounts` |
| Maintain, close or reopen periods | `finance.read`, `finance.periods` |
| Create/edit/cancel company drafts | `finance.read`, `finance.draft` |
| Post a journal | `finance.read`, `finance.post`, plus independent-preparer separation when required |
| Reverse an original posted journal | `finance.read`, `finance.reverse` |

Configure/accounts/periods/post/reverse grants require MFA enrollment under the production privileged-action policy, including delegated roles. Reversal is a narrowly defined privileged operation that creates an exact inverse, rather than another arbitrary manual posting. Native admin uses shared setup/account/period commands; journal admin is read-only and links to the operational workspace.

## PostgreSQL controls

Six accounting tables add forced tenant policies and composite company/ledger/period/account/actor/reversal relationships. The runtime guard requires **42 protected business tables and thirty-five enabled financial, stock and sales triggers**, alongside its non-owner/non-privileged checks.

Invoking-role triggers lock the company row and enforce fixed account/currency semantics, non-overlapping periods, draft-only line mutation, retained preparers, balanced/precision-valid posting, exact reversal money and immutable posted/cancelled records. They are not SECURITY DEFINER functions. Journal validation runs at the transition to posted while the verified tenant transaction is active; no deferred trigger depends on a tenant setting that has already been reset.

Run accounting migrations with the migration connection, grant the restricted runtime role access to the new tables/sequences, then run deployment checks. If function execution is restricted by your deployment, grant execution on the named accounting guard functions, including `public.acct_company_lock(uuid)`, to the runtime role. Do not grant schema ownership, ALTER/TRUNCATE capability, BYPASSRLS or privileged-role membership to tenant traffic.

CI covers exact high-value amounts, PostgreSQL guards against raw unbalanced/tampered entries, missing/wrong tenant contexts, foreign company/account relationships, concurrent posting and retry-safe reversal. API lifecycle tests exercise SaaS and standalone settings. Browser coverage uses two real users, period closure, rejected backdating into a closed period, posting/reversal reports, accessibility scans and mobile layout.

## Remaining accounting scope

Opening/historical stock migration, customer refunds and cross-invoice credit allocation, advanced payable matching and settlement, bank reconciliation, allocations, cost centers, alternate currencies/books, recurring/accrual entries, tax localization, account hierarchies, year-end close and formal financial statements remain open. Opening/count adjustments and other inventory accounting adjustments remain open. Opt-in stock valuation and automatic source posting are implemented in STOCK_VALUATION.md. The trial balance verifies arithmetic balance and does not certify classification or completeness of accounting records. This increment does not establish a completed ERP or production release; recovery/email, commercial/installer and operational acceptance gates still apply.

Automatic stock journals are a separate source-authorized path, identified by origin and bound to checked valuation postings. They use their configured fixed accounts and cannot be manually reversed. Normal manual-journal independent-preparer controls remain in force. See [stock valuation](STOCK_VALUATION.md).
