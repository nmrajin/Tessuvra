# Manual general ledger — 6 November 2026

The General ledger module provides company-scoped accounts, accounting periods, manual journal preparation, posting, exact reversals and a cumulative trial balance. Hosted SaaS and standalone installation use the same services, schema and controls. Clean-history companies can activate warehouse stock valuation and automatic source-linked journals (STOCK_VALUATION.md). PAYABLES.md covers receipt-matched supplier bills, credits and payment records. Customer invoices, collections and linked return credits are described in [customer accounting](RECEIVABLES.md). Historic stock can enter valuation through a verified cost cutover. Tax settlement remains open.

## Setup and configuration

A finance configurator initializes one ledger per company. It snapshots the company's three-letter currency and chooses **0–4 posting decimal places**. Currency and precision are fixed at setup, including through database guards. Company profile currency changes do not rewrite the ledger. This is a single-currency book without currency conversion or parallel books.

The **independent posting** policy is versioned and audited. Each new journal snapshots the current policy; later policy changes apply to new drafts. When enabled, every person who creates or edits the draft remains a recorded preparer and cannot post it. A different user with a posting grant must post. Smaller companies may explicitly configure preparer posting; the posting grant and production MFA requirement still apply.

Accounts have stable codes and classifications (asset, liability, equity, income, expense), editable names, version checks and archival. Archived accounts remain in reports. Manual posting requires active accounts; exact reversal may use an archived source account. Account maintenance and ledger policy share services between the workspace, API and scoped Django admin.

Periods have inclusive dates and cannot overlap in one company. Codes are fixed at creation. Correct an unused period's dates while it is open. Dates become fixed when any journal references the period. Closing and reopening require a current version and a reason. A journal date must fall in an open period when saving or posting.

Open **General ledger → Accounting periods** and select **Close** for the period to review. The checklist counts draft journals and open bank statements whose dates overlap the period, with links to the first five items of each kind. Post, move or cancel drafts and reconcile or void the listed statements before closing. The close command checks again under the company lock. A bank statement imported after close can still be reconciled, and its open status is checked if the period is reopened and closed again.

## Financial statements

Open **General ledger → Financial statements** and choose the inclusive start and end dates. The income statement shows income and expenses posted during the range and their net result. The balance sheet uses all postings through the end date. It includes accumulated income and expense balances that remain in those accounts as unclosed earnings within total equity. Earnings already transferred to equity appear in posted equity. The report checks that assets equal liabilities plus total equity.

Both reports use the ledger currency and precision and include posted reversals and archived accounts with reportable balances. Drafts and cancelled entries are excluded. The reports use current chart labels. Account activity includes manual earnings transfers dated within the selected income statement range. Closing an accounting period leaves its income and expense balances intact.

## Cash flow

Open **General ledger → Cash flow** and set the inclusive dates. Select the asset accounts you use for cash and bank balances. Assign the other accounts involved in cash transactions to operating, investing or financing activity. These selections apply to the report and are entered again on a new visit. You can include archived accounts for historical periods.

The report calculates opening cash before the start date and closing cash through the end date. A posted journal contributes the net movement across the selected cash accounts. Transfers between those accounts cancel out, and journals with no net movement are omitted. Receipts and payments group the positive and negative journal movements. Reversals contribute on their own posting dates.

A journal is assigned to an activity when all its nonzero counterpart account balances share that assignment. Journals with missing or mixed assignments contribute to **Unclassified**, with links to the latest 20 for review. Use a narrower date range to review earlier entries. The reconciliation difference compares all activity totals, including Unclassified, with the change in cash balances. A zero difference confirms arithmetic reconciliation. Compound journals may net opposing flows, and mixed journals require review before using the results for external reporting.

## Chart of accounts import

A finance accounts grant can load a whole chart from CSV. `GET accounts/csv/` returns the template (`code,name,kind`), and a multipart `POST accounts/csv/` previews up to 500 rows without writing. The preview reports per-row problems: invalid code format, name length, unknown kind, a code repeated in the file and a code that already exists in the company. Accounts have no hierarchy, so there is no parent column.

`POST accounts/import/` takes `{client_token, rows}` and creates every row, or none, as new active accounts under one company lock with the same validation as creating one account (`accounting.services.account_fields`). Any bad row returns 400 with `fields.rows` messages such as "Row 3: �" (at most 100). Imports only create accounts: an existing code is an error and never an update. The token is bound to the actor and the exact content; repeating it returns the created accounts with 200 and a changed file conflicts with 409. Accounts record the token in a nullable indexed `import_token`, and one `accounting.accounts_imported` audit event stores the count, token and content digest.

## Draft journal import

A draft preparer (finance read and draft grants, module enabled) can turn one CSV file into one draft journal. `GET journals/csv/` returns the template (`account_code,debit,credit,memo`). A multipart `POST journals/csv/` carries the file plus optional `entry_date`, `description` and `reference` form fields and previews without writing: it resolves each code to an active company account, validates amounts at the ledger's precision (exactly one positive side per line), checks the date falls in an open period, and reports the debit and credit totals and whether they balance. An unbalanced file is reported, not rejected, because drafts may be unbalanced.

`POST journals/import/` takes `{client_token, entry_date, description, reference?, lines:[{account_code, debit, credit, memo}]}` (2�100 lines) and creates the draft through the same `save_journal` command as normal creation. The client token is the draft creation token, so retries return the same draft (200), changed content conflicts (409), and the importer is recorded as a preparer. Importing never posts: posting remains the separate step with independent-poster rules, so the importer cannot post the draft when independent posting is enabled.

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

`GET trial-balance/export/?as_of=YYYY-MM-DD` downloads the same trial balance as CSV (`tessuvra-trial-balance-{company}-{date}.csv`). Rows carry as-of date, currency, account code, name, type, active flag and the four amount columns at ledger precision, followed by a `Total` row with the full-report totals; it takes no `page`. The attachment is UTF-8, quotes every field, prefixes spreadsheet formula starters in text cells, is limited to 5,000 rows (a larger result asks the user to narrow the filters) and records the report name and filters, not row data, in company activity as `accounting.report_exported`. It needs the same grants as the on-screen report plus `finance.export`, and like the report stays readable when the module is later disabled.

## Account activity

`GET accounts/{account_id}/activity/?from=YYYY-MM-DD&to=YYYY-MM-DD` (`account_activity`) lists every posted journal line of one account between two dates, in ledger currency and precision. The opening balance is the signed debit-minus-credit total of posted lines dated before `from`; `normal_balance` (`debit` for asset and expense accounts, `credit` otherwise) tells a client which side a positive or negative balance favours. Lines are ordered by entry date, journal number and line position and carry the journal id and number, entry date, origin (manual, stock, payable or receivable), reference, description, line memo, debit, credit, running `balance` and the linked `reverses_id` / `reversal_id`. The response also returns `total_debits`, `total_credits` and the `closing_balance`. Only posted journals appear, so a posted reversal is its own line and drafts and cancelled journals are excluded. The closing balance equals the account's trial balance net (balance debit minus balance credit) for `to`, and the opening balance equals the closing balance of a report ending the day before `from`. Archived accounts remain reportable. `from` and `to` are required, `from` cannot be after `to`, and the account must belong to the company (404 otherwise). A range is limited to 5,000 lines; a larger one returns 400 asking for narrower dates. It needs the same grants as the trial balance, stays readable when the module is later disabled and has no migration or stored state.

`GET accounts/{account_id}/activity/export/` takes the same parameters, needs `finance.export` in addition to `finance.read` and downloads `tessuvra-account-{account code}-{to}.csv`: an `Opening balance` row, one row per line and a `Closing balance` row (carrying the range debit and credit totals), each with the account code, name and currency. The attachment is UTF-8, quotes every field, prefixes spreadsheet formula starters in text cells and records the report name, account id, dates and row count, not row data, in company activity as `accounting.report_exported`.

`GET journals/export/` downloads the journals list as CSV (`tessuvra-journals-{company}-{date}.csv`) with one row per journal line: journal number, date, status, origin, period, reference, description, reversal links, account, debit, credit and line memo. It accepts the list's `status` and `search` filters and needs `finance.read` plus `finance.export`; the 5,000-row limit counts lines, and the activity record is `accounting.report_exported`.

Accounts, periods and journal histories use server search/pagination. Journal list totals are aggregated only for the selected page; detail loads at most 100 lines. Reports use company-scoped exact PostgreSQL NUMERIC sums. A shared company lock keeps totals, labels and page rows consistent during a report; other reports can read concurrently and writers wait until the report transaction completes. Display formatting trims validated trailing decimal places without converting monetary values to JavaScript numbers. SQLite is an explicit development convenience and cannot establish high-value financial numeric correctness, concurrency or RLS.

## Grants and administration

| Action | Required grants |
| --- | --- |
| Read ledger, chart, journals and financial reports | `finance.read` |
| Initialize ledger / change new-journal policy | `finance.read`, `finance.configure` |
| Maintain accounts | `finance.read`, `finance.accounts` |
| Maintain, close or reopen periods | `finance.read`, `finance.periods` |
| Create/edit/cancel company drafts | `finance.read`, `finance.draft` |
| Post a journal | `finance.read`, `finance.post`, plus independent-preparer separation when required |
| Reverse an original posted journal | `finance.read`, `finance.reverse` |

Configure/accounts/periods/post/reverse grants require MFA enrollment under the production privileged-action policy, including delegated roles. Reversal is a narrowly defined privileged operation that creates an exact inverse, rather than another arbitrary manual posting. Native admin uses shared setup/account/period commands; journal admin is read-only and links to the operational workspace.

## PostgreSQL controls

Six accounting tables add forced tenant policies and composite company/ledger/period/account/actor/reversal relationships. The runtime guard requires **48 protected business tables and fifty-one enabled financial, stock and sales triggers**, alongside its non-owner/non-privileged checks.

Invoking-role triggers lock the company row and enforce fixed account/currency semantics, non-overlapping periods, draft-only line mutation, retained preparers, balanced/precision-valid posting, exact reversal money and immutable posted/cancelled records. They are not SECURITY DEFINER functions. Journal validation runs at the transition to posted while the verified tenant transaction is active; no deferred trigger depends on a tenant setting that has already been reset.

Run accounting migrations with the migration connection, grant the restricted runtime role access to the new tables/sequences, then run deployment checks. If function execution is restricted by your deployment, grant execution on the named accounting guard functions, including `public.acct_company_lock(uuid)`, to the runtime role. Do not grant schema ownership, ALTER/TRUNCATE capability, BYPASSRLS or privileged-role membership to tenant traffic.

CI covers exact high-value amounts, PostgreSQL guards against raw unbalanced/tampered entries, missing/wrong tenant contexts, foreign company/account relationships, concurrent posting and retry-safe reversal. API lifecycle tests exercise SaaS and standalone settings. Browser coverage uses two real users, period closure, rejected backdating into a closed period, posting/reversal reports, accessibility scans and mobile layout.

## Remaining accounting scope

Historical supplier balance migration, advanced payable matching and settlement, bank reconciliation, allocations, cost centers, alternate currencies/books, recurring/accrual entries, tax localization, account hierarchies, year-end close and formal financial statements remain open. Opening stock and physical count adjustments support linked cost and journal records. Opt-in stock valuation and automatic source posting are implemented in STOCK_VALUATION.md. The trial balance verifies arithmetic balance and does not certify classification or completeness of accounting records. This increment does not establish a completed ERP or production release; recovery/email, commercial/installer and operational acceptance gates still apply.

Automatic stock journals are a separate source-authorized path, identified by origin and bound to checked valuation postings. They use their configured fixed accounts and cannot be manually reversed. Normal manual-journal independent-preparer controls remain in force. See [stock valuation](STOCK_VALUATION.md).
