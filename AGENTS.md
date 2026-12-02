# Tessuvra ERP foundation

This repository is an independent React Router/Vite + Django/DRF product. The legacy DMA ERP repository is a requirements reference only.

- Work only in this standalone repository. Do not push new product changes into the legacy DMA ERP repository.

- Product owner: Omilique IT. Build the full ERP for hosted SaaS and standalone/dedicated installation using one business codebase, API contract, schema and migration path. Customer/tenant ownership now scopes the existing foundation; see docs/TENANCY.md and docs/SAAS_DIRECTION.md. New models and infrastructure need their own tenant policies/tests before use. Standalone retains authorization and does not couple normal operations to hosted billing.
- The nmrajin/omilique_it repositories contain the studio portfolio. Do not treat them as empty ERP repositories or upload ERP source into them without an explicit repository-placement instruction.

- Keep business mutations in backend services shared by the API and Django admin.
- Company scope is mandatory. Do not introduce fallback company IDs, client-trusted role flags, local production seed stores, or customer-specific branches.
- Tenant scope is mandatory too. Use tenant_scope(actor, id) for commands/jobs. Default model managers fail closed; all_objects is reserved for migrations/operator inspection and is still subject to PostgreSQL RLS. New owned models need row policies, matching tenant relationships and restricted-role tests. Never run production tenant traffic as a database owner or BYPASSRLS/privileged role.
- Published configuration revisions are immutable through supported interfaces. Drafts have a base revision and publishing must reject stale drafts.
- Company roles grant explicit action permissions; access management remains built-in-administrator-only. API/admin writes share access services. Never reintroduce password-only native admin login, expose MFA/invitation secrets, revive revoked memberships through invitations, or bypass MFA session version checks. Production publication requires a different authorized reviewer from the draft author, including in Django admin.
- Work-reference reads retain historical access when a module is disabled; creation is blocked server-side.
- Frontend route boundaries use React Router; TanStack Query owns remote-data caching. Clear sensitive cache on logout/company switching.
- Master-data writes use masters.services.save_master; preserve tenant/company scope, stable codes/unit semantics, expected versions and audit events. New routes must update the generated master OpenAPI/client types and pass all five contract drift checks. See docs/MASTER_DATA.md.
- Requisition mutations use purchasing.services: expected versions, immutable submitted snapshots, retry-safe creation, independent approvals and numbering under the company lock. Preserve disabled-module historical access, generated contracts and the 48-table runtime policy check. See docs/PURCHASING.md.
- Business modules that are not implemented must remain unavailable, not fake working pages.
- Run `bash scripts/check-local.sh` before pushing. Use a disposable PostgreSQL database for concurrency, row-level security and full integration checks. Browser tests must use the real backend. Record any checks the local environment could not run.
- Hosted CI is paused to conserve runner minutes. Keep the GitHub workflow manual and the GitLab workflow disabled until the owner requests resumption. Include `[skip ci]` in the pushed commit while the pause is in effect.

- Purchase order and stock receipt commands use purchasing.fulfillment. Preserve approved-source commitment, decimal prices/snapshots, partial receipt limits, version/idempotency checks and compensating stock entries. See docs/FULFILLMENT.md; the receipt ledger is not valuation or a financial ledger.

- Stock transfer/issue/supplier-return commands use purchasing.inventory. Keep the company lock, nonnegative aggregate availability, immutable source/unit semantics, actor/content-bound retries and append-only reversals. Preserve receipt return limits/dependencies and the 48-table forced-policy guard; see docs/STOCK_CONTROL.md.

- Ledger commands use accounting.services. Keep company locks, fixed currency/precision, all-preparer separation, immutable posted/cancelled rows, exact linked reversals and period controls. Chart-of-accounts and draft-journal CSV imports (accounting.imports) reuse the single-record account and draft commands, are all-or-nothing and token-bound, and never post. Require the 48-table RLS and fifty-one-trigger runtime guard and generated accounting contract. SQLite cannot prove numeric precision or PostgreSQL safeguards; see docs/ACCOUNTING.md.

- Opt-in stock valuation uses accounting.valuation within the company-locked stock command. Preserve standard activation for clean history, complete and immutable historical cutover, fixed account mappings, per-warehouse average costs, cumulative return clearing, exact source reversals and atomic stock/value/journal rollback. Require 48 forced-policy tables and fifty-one enabled guards. See docs/STOCK_VALUATION.md.

- Opening stock and count adjustments use purchasing.stock_corrections. Preserve the last-movement check, reserved quantities, explicit opening equity and cost, and linked quantity and value reversals. The bulk CSV import (up to 500 rows) posts each row through the same command in one all-or-nothing transaction with retry tokens derived from the import token. See docs/STOCK_CONTROL.md.

- Supplier accounting uses accounting.payables. Unmatched supplier bills need their own payables.post_unmatched grant and an active expense account. Keep company locking, source matching, actor-bound retries, controlled journals, positive payment limits, append-only reversals and linked-document correction order. Opening supplier credits share the single opening batch and its net control total, fund applications and refunds up to their unapplied balance, and reverse only after those settlements. Payments and refunds may name another active asset account that is not a mapped control account; store it on the entry, copy it to reversals and bind it into retry fingerprints. See docs/PAYABLES.md.

- Sales order confirmation, fulfillment, reversal and cancellation use sales.services. Preserve company locking, remaining order quantities, stock and valuation atomicity, retry tokens, immutable snapshots and disabled-module history. See docs/SALES_ORDERS.md.

- Sales stock reservations use sales.reservations. Preserve held quantities through partial dispatch and reversal until explicit release or expiry (expired holds lapse and are formally released on the next release or re-reserve), stock availability, cancellation cleanup and company-locked overbooking checks. See docs/SALES_ORDERS.md.

- Customer accounting uses accounting.receivables. Invoice only posted fulfillment at its frozen prices. Preserve company locking, actor-bound retries, ledger balance checks, cumulative return allocations, same-customer credit application, allocated collections (2–50 invoices of one customer, atomic, retry-bound), one reconciled opening batch of customer invoices and credits before customer posting (receivables.import_opening, net control total, exact linked reversals only after their settlements, opening credits fund applications and refunds up to their unapplied balance), funded-settlement reversal checks and the correction order from settlements to invoice to fulfillment. Collections, allocated collections and refunds may name another active asset account that is not a mapped control account; store it on the entry, copy it to reversals and bind it into retry fingerprints. See docs/RECEIVABLES.md.

- Bank reconciliation uses accounting.banking. Keep company locks, statement versions, exact single, grouped (2–50 ledger lines) or split (2–50 bank lines) matches with exact sums, one use per ledger line across all shapes, and open-statement-only changes. See docs/BANK_RECONCILIATION.md.

- Account security events are global per user (no tenant scope), recorded in identity services without secrets or account-enumeration changes, visible only to the account owner and platform operators.
