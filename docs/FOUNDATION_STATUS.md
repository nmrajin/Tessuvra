# Tessuvra procurement, stock-control, ledger and valuation foundation — 24 November 2026

## Working

- Independent Django/DRF and React Router/Vite product with locked dependencies, migrations and real-backend browser tests. The legacy ERP and studio portfolio have no runtime dependency.
- Explicit customer accounts and company grants, scoped URLs/admin, current active memberships, customer/company switching and cache clearing, and standalone customer pinning through the same schema and permissions.
- Forty-six business tables with forced PostgreSQL tenant policies and composite company/actor/reference relationships. Production rejects privileged/owner runtime connections or missing forced policies. Global identity and Tenant/TenantMembership/UserSecurity/LoginBucket/PasswordResetRequest are explicitly authorized control-plane data.
- Company roles, revocable single-use invitations, last-administrator protection, encrypted TOTP, hashed single-use recovery codes, factor replay/lockouts and security-version session invalidation. Shared database password lockouts, absolute/idle session expiry and cross-tab logout/cache invalidation.
- Signed-in password changes check the current password and, for enrolled accounts, a fresh authenticator code. The current session keeps its expiry while older sessions and sign-in challenges expire.
- Optional SMTP delivery for company invitations and password resets. Reset requests are queued, links expire after 30 minutes, and password resets invalidate sessions while preserving MFA. See ACCESS.md.
- Versioned company configuration with draft/publication services, stale-base rejection and immutable publications. Terminology, validated branding and implemented modules are configurable. Production requires a different authorized reviewer to publish a draft. Delegated privileged grants also require production MFA enrollment.
- Scoped work references and transactional business audit.
- Unit/Item/customer-supplier Partner masters with shared API/admin commands, stable codes/unit semantics, version checks, archival, searchable paginated screens, filtered audited CSV downloads and generated OpenAPI/client contracts.
- Purchase-requisition drafts, retry-safe creation, active/scoped master validation, quantity precision, immutable submitted snapshots, per-company/year numbering, independent quorum/rejection, cancellation reasons and approval history. Company policy is configurable in the workspace and Django admin; submitted documents are read-only in admin and link to the operational workspace. New work is blocked when disabled; authorized history and pending decisions remain available.
- Purchase orders from approved requests, frozen prices/currency/supplier snapshots, partial stock/service receipts, warehouse administration, receipt reversals and on-hand/movement history. See FULFILLMENT.md.
- Stock transfers, company-use issues, supplier returns, opening balances and count adjustments with reasoned append-only reversals, nonnegative stock, retry tokens and receipt dependency checks. See STOCK_CONTROL.md.
- Single-currency manual ledger with fixed precision, scoped accounts/periods, all-preparer posting separation, immutable posted journals, exact dated reversals and cumulative trial balance. PostgreSQL enforces 48 financial and source guards. See ACCOUNTING.md.
- Opt-in per-warehouse moving-average stock valuation with receipt/issue/return accounting, cost-preserving transfers, exact dependent source reversals and dated inventory/ledger reconciliation. Existing quantities can enter valuation through a verified warehouse snapshot and a dated cutover. See STOCK_VALUATION.md.
- Supplier accounting covers a reconciled opening batch of unpaid invoices, whole-receipt bills, multi-receipt and partial-quantity invoice matching, physical return credit notes, partial payments, refunds received from suppliers, cross-bill credit applications, linked reversals, dated supplier aging and payable control-account reconciliation. See PAYABLES.md.
- Bank reconciliation imports balanced statements, matches each transaction to an eligible posted ledger line, carries outstanding movements forward and freezes closing figures. See BANK_RECONCILIATION.md.
- Period close shows linked draft journals and overlapping open bank statements and requires both to be resolved before closing. See ACCOUNTING.md.
- Financial statements show income and expenses by reporting range and the balance sheet at the end date. The balance sheet includes unclosed earnings and checks the accounting equation. See ACCOUNTING.md.
- Cash flow reconciles cash and bank balances to posted journal movements, grouped by operator-selected activities with unclassified journals linked for review. See ACCOUNTING.md.
- Sales orders preserve prices, quantities and cancellation history. Stock reservations hold quantities by warehouse and order line, feed dispatch and release on cancellation or manual correction. Partial warehouse dispatch and service fulfillment track delivered quantities, apply stock costing when configured and support linked reversals. Posted fulfillment supports customer invoicing and collections. Customer stock returns restock the original warehouse and post linked credit notes. Customer credits can be refunded or applied to another invoice for the same customer. See [sales orders](SALES_ORDERS.md) and [customer accounting](RECEIVABLES.md).
- Generated sales, accounting and purchasing OpenAPI/client contracts and drift checks alongside the master contract. A generated foundation contract covers sessions, authentication, MFA, access, configuration, work references and activity.
- A dedicated Compose installer separates the migration and runtime database roles, serves HTTPS and can bootstrap the selected customer. GitHub includes an isolated install smoke test. See STANDALONE.md.
- Separate process/readiness probes plus PostgreSQL archive and isolated restore tooling. The GitHub check rehearses restoration with the real schema and demo data. Live operational acceptance remains open.
- Production SPA CSP generated from bootstrap-script hashes, common security/no-store headers, Nginx IP limits, compressed immutable assets, readable branding/contrast, keyboard-safe mobile navigation and accessible error feedback. Dependency scans, axe, Lighthouse and an Nginx smoke check are included in CI.

## Verification

- Local backend passes 259 tests against PostgreSQL. Coverage includes tenant restrictions, fulfillment and reservation concurrency, exact receipt and return cost allocation, concurrent customer and supplier credit settlement, supplier invoice matching and opening batches, bank reconciliation, period-close checks, financial statements, cash flow, stock corrections and historical valuation cutover. Both SaaS and standalone workflows are exercised.
- Browser suite: 25 Chromium scenarios against the real backend and production SPA. It covers access, MFA, password changes, emailed invitations and password resets, admin/configuration/master flows, independent requester-to-approver requisitions, warehouse transfers/issues/supplier returns and dependent reversals, independent ledger posting/period closure/trial balance, cash-flow reporting, supplier and customer accounting corrections, costed opening stock, count adjustments and historical valuation cutover, customer returns, refunds, cross-invoice credits, sales reservations, dispatch and reversal, filtered master CSV downloads, disabled-module history, axe scans, CSP injection blocking/no unexpected Chrome issues, mobile focus and multi-tab logout. Exact final runner results belong in the PR/MR.
- Production login Lighthouse after correction: 95 performance, 100 accessibility, 100 best practices in one local mobile lab run. This is not a field metric or certification of all ERP screens.
- Ruff, Prettier, TypeScript/build, Django system/migration checks and all five generated-contract checks pass locally. Installed Python and npm scans find zero known advisories following dependency upgrades.
- An isolated upgrade preserved a supplier bill and its partial payment from the prior release. Linked reversals then allowed split billing at the original receipt cost, and the upgraded database was backed up and restored locally.
- A second upgrade preserved a posted supplier credit and a line-matched bill. The existing credit could be applied and refunded after migration, and the database archive was restored locally.
- The supplier opening upgrade preserved a receipt-backed bill and its payment while enabling a separate company to import a valid opening batch. The upgraded database was backed up and restored locally.
- The bank reconciliation upgrade matched and closed a statement against a journal posted in the prior release. The upgraded database was backed up and restored locally.
- The period-close upgrade preserved a period closed under the prior release. After reopening, the new check required the overlapping bank statement to be reconciled before closing again.
- While hosted CI is paused, run `bash scripts/check-local.sh` on a disposable PostgreSQL database before pushing. The script checks PostgreSQL policies, the production SPA, Chromium and Nginx locally. Standalone Compose/TLS and PostgreSQL restore drills have separate commands. Live certificate and infrastructure acceptance remain environment-specific.

## Remaining full-product scope

This increment covers procurement, stock control, ledger, valuation, supplier accounting, sales order fulfillment, customer receivables, bank reconciliation, income statements, balance sheets and cash-flow reporting. Reservation expiry and automatic allocation, import of pre-existing supplier credits, advanced payables, tax localization, foreign currency, grouped bank matching and statutory reporting remain open. People, attendance, payroll, project costing, manufacturing, batches, serial tracking and quality control are also pending.

Customer signup, live SMTP acceptance, operator recovery for lost MFA, passkeys, and authentication-event reporting remain follow-ups. File storage, bulk imports, exports of additional modules, external workers/search and tenant quotas need scoped implementations.

Hosted subscriptions/entitlements, standalone offline distribution and live upgrade rollback, production TLS/proxy acceptance, monitoring/alerts, scheduled cleanup, live backup scheduling, off-host retention, and key recovery remain release gates. Core standalone operations do not require hosted billing; licensing and fully offline operation are not established.

## Next implementation sequence

1. Implement bulk imports and additional operational controls alongside the business work.
2. Add people, projects and payroll, manufacturing, and company configuration for supported rules, reports and industry presets.
3. Complete entitlements, SaaS billing and live hosted and dedicated installation, monitoring, upgrade and recovery acceptance.

See [requisition rules](PURCHASING.md), [web audit](WEB_AUDIT.md), [master data](MASTER_DATA.md), [access](ACCESS.md), [tenancy](TENANCY.md) and [product direction](SAAS_DIRECTION.md). Source belongs in the private [GitHub](https://github.com/nmrajin/Tessuvra) and [GitLab](https://gitlab.com/nmrajin/Tessuvra) repositories.
