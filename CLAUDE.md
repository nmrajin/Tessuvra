# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

**Read [AGENTS.md](AGENTS.md) first.** It holds the binding engineering invariants (tenant/company scope, RLS, service-layer mutations, per-domain command modules, CI pause / `[skip ci]`). This file does not repeat them. Each domain has a spec in `docs/` (e.g. `docs/PURCHASING.md`, `docs/ACCOUNTING.md`, `docs/TENANCY.md`); read the relevant one before changing that domain.

## Layout

- `apps/api` — Django 5.2 + DRF backend (Python 3.12, `uv`). Project package `erp/`; domain apps `foundation`, `masters`, `purchasing`, `accounting`, `sales`.
- `apps/web` — React Router 7 (framework mode) + Vite + TypeScript + Tailwind 4 + TanStack Query staff workspace.
- `contracts/` — OpenAPI JSON per domain (`foundation`, `master-data`, `purchasing`, `accounting`, `sales`), generated from the backend and consumed by the frontend.
- `infra/` — Nginx edge config; `scripts/` — check and e2e helpers; `compose.yaml` / `compose.standalone.yaml` — Docker integration and dedicated HTTPS install.

## Commands

Backend (from `apps/api`; SQLite needs `DJANGO_DEBUG=1 ERP_ALLOW_SQLITE=1`, already defaulted by `erp/test_settings.py` for pytest):

```bash
uv sync --frozen
uv run ruff check . && uv run ruff format --check .
uv run python manage.py makemigrations --check --dry-run
uv run pytest -q                                              # full suite
uv run pytest foundation/tests/test_sales.py -q               # one file
uv run pytest foundation/tests/test_sales.py::test_name -q    # one test
DATABASE_URL=postgresql://localhost/tessuvra_test uv run pytest foundation/tests/test_tenancy.py -q  # PostgreSQL (RLS/concurrency tests run)
uv run python manage.py export_<domain>_contract [--check]    # domain: master|purchasing|accounting|foundation|sales
DEMO_PASSWORD='…12+ chars…' uv run python manage.py seed_demo # dev only; login owner@example.test
uv run python manage.py runserver 127.0.0.1:8000
```

`DATABASE_URL` (PostgreSQL only) always wins over SQLite, so a `DATABASE_URL` already exported in the shell (e.g. from `.env`) is what plain `uv run pytest` will use.

Frontend (from `apps/web`):

```bash
npm ci
npm run dev                      # http://127.0.0.1:5173, proxies /api, /admin, /static to Django :8000
npm run typecheck                # react-router typegen + tsc
npm run format:check             # prettier (npm run format to fix)
npm run contract:generate        # regenerate app/lib/generated/*.ts from contracts/
npm run contract:check
npm run build
ERP_TEST_BUILD=1 npm run test:e2e                 # Playwright against built preview (run build first) + real API
npx playwright test tests/sales.spec.ts           # single spec (dev server)
```

Playwright starts its own servers (`scripts/e2e-api.sh` migrates + seeds `apps/api/.e2e.sqlite3` using `erp.browser_test_settings`) and needs ports 8000/5173 free. One-time: `npx playwright install chromium --only-shell`.

Full pre-push gate, from repo root (backend lint/migrations/OpenAPI validate/5 contract checks/pip-audit/pytest, frontend contract/audit/format/types/build/e2e, Nginx edge):

```bash
TESSUVRA_TEST_DATABASE_URL=postgresql://localhost/tessuvra_test bash scripts/check-local.sh
```

Without `TESSUVRA_TEST_DATABASE_URL` it runs on SQLite and **skips PostgreSQL-only tests** (RLS, runtime role, concurrency, numeric precision). Report those as unverified. The DB user must be able to create databases and roles. On a Docker host, `bash scripts/check_standalone.sh` exercises the dedicated HTTPS stack (see `docs/STANDALONE.md`, `docs/RECOVERY.md`).

## Architecture

### Tenancy and request scope
- Hierarchy: `Tenant` (customer account) → `Company` → business rows. `TenantMembership` and `Membership` (company) are separate grants; company roles grant explicit action permissions.
- `foundation/tenancy.py`: `tenant_scope(user, tenant_id)` authorizes the actor, opens a transaction and sets the contextvar plus PostgreSQL `tessuvra.tenant_id` (`set_config(..., true)`), which RLS policies read. `_database_scope` is internal only. `runtime_role_is_safe()` checks the DB role is not owner/BYPASSRLS and that the expected forced-RLS tables and guard triggers exist (the trigger name list lives there; new guards must be added).
- `foundation/models.py`: `TenantOwned` base model. Its default manager filters by the current tenant and fails closed; `all_objects` is for migrations/operator inspection only.
- `foundation/middleware.py` (`TenantContextMiddleware`) wraps every request in an empty scope, then enters `tenant_scope` from the URL's `tenant_id` kwarg (`/api/v1/tenants/{tenant_id}/companies/{id}/...`) or, for Django admin, the `?tenant=` / `_tenant` form field. Deployment mode (`ERP_DEPLOYMENT_MODE=saas|standalone`, `ERP_STANDALONE_TENANT_ID`) changes account selection, not permissions.
- RLS policies and PL/pgSQL guard triggers are created in each app's migrations.

### Backend module pattern
Each domain app splits **models**, **service/command modules** (business logic: company row lock via `Company.objects.select_for_update()`, expected-version checks, idempotency/retry tokens, audit events), and thin **`*_api.py` / `api.py` DRF views** + `urls.py`. Django admin calls the same services. All URLs mount under `/api/v1/` in `erp/urls.py`. Command module per area (see AGENTS.md for invariants of each):
- `masters/services.py` (`save_master`), `purchasing/{services,fulfillment,inventory,stock_corrections}.py`
- `accounting/{services,valuation,valuation_cutover,payables,payables_opening,receivables,settlements,banking,aging}.py`
- `sales/{services,reservations}.py`

### Tests
All backend tests live in `apps/api/foundation/tests/` (one file per domain). `conftest.py` provides the `world` fixture (tenant, companies Alpha/Beta, admin/member/other users, published configs, logged-in `APIClient`) and `runtime_role` (creates a restricted non-BYPASSRLS PostgreSQL role; skips on SQLite). New tenant-owned models need restricted-role RLS tests using it.

### API contracts
drf-spectacular generates the schema; each domain has an `export_<domain>_contract` management command writing `contracts/*.openapi.json`. Frontend types in `apps/web/app/lib/generated/` are generated from those. After changing any serializer or endpoint: export the contract, run `npm run contract:generate`, and confirm the `--check` variants pass.

### Frontend
- Routes are declared in `app/routes.ts`; company-scoped pages nest under `routes/company.tsx` at `tenants/:tenantId/companies/:companyId/...`.
- `app/lib/api.ts` is the fetch wrapper (session cookie + CSRF, `ApiError`, `companyPath()`, query keys); domain clients in `app/lib/{masters,purchasing,accounting}.ts` use the generated types.
- Session-cookie auth through the same origin only; no tokens in the browser. Sensitive query cache is cleared on logout/company switch (`app/auth-sync.tsx`).
- Forms use react-hook-form + zod. `npm run build` also runs `scripts/security-headers.mjs`.

<!-- imported-from: codex:project:instructions -->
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
- Requisition mutations use purchasing.services: expected versions, immutable submitted snapshots, retry-safe creation, independent approvals and numbering under the company lock. Preserve disabled-module historical access, generated contracts and the 48-table runtime policy check. The CSV draft import (purchasing.imports) resolves item codes then calls save_requisition with the same grants and client token. See docs/PURCHASING.md.
- Business modules that are not implemented must remain unavailable, not fake working pages.
- Run `bash scripts/check-local.sh` before pushing. Use a disposable PostgreSQL database for concurrency, row-level security and full integration checks. Browser tests must use the real backend. Record any checks the local environment could not run.
- Hosted CI is paused to conserve runner minutes. Keep the GitHub workflow manual and the GitLab workflow disabled until the owner requests resumption. Include `[skip ci]` in the pushed commit while the pause is in effect.

- Purchase order and stock receipt commands use purchasing.fulfillment. Preserve approved-source commitment, decimal prices/snapshots, partial receipt limits, version/idempotency checks and compensating stock entries. See docs/FULFILLMENT.md; the receipt ledger is not valuation or a financial ledger.

- Stock transfer/issue/supplier-return commands use purchasing.inventory. Keep the company lock, nonnegative aggregate availability, immutable source/unit semantics, actor/content-bound retries and append-only reversals. Preserve receipt return limits/dependencies and the 48-table forced-policy guard. The transfer and issue CSV imports (up to 500 rows) validate cumulative availability per source warehouse and item, then post one document per warehouse pair or warehouse (50 lines each) through post_document, all-or-nothing, with tokens derived from the import token; see docs/STOCK_CONTROL.md.

- Ledger commands use accounting.services. Keep company locks, fixed currency/precision, all-preparer separation, immutable posted/cancelled rows, exact linked reversals and period controls. Chart-of-accounts and draft-journal CSV imports (accounting.imports) reuse the single-record account and draft commands, are all-or-nothing and token-bound, and never post. Require the 48-table RLS and fifty-one-trigger runtime guard and generated accounting contract. SQLite cannot prove numeric precision or PostgreSQL safeguards; see docs/ACCOUNTING.md.

- Opt-in stock valuation uses accounting.valuation within the company-locked stock command. Preserve standard activation for clean history, complete and immutable historical cutover, fixed account mappings, per-warehouse average costs, cumulative return clearing, exact source reversals and atomic stock/value/journal rollback. Require 48 forced-policy tables and fifty-one enabled guards. See docs/STOCK_VALUATION.md.

- Opening stock and count adjustments use purchasing.stock_corrections. Preserve the last-movement check, reserved quantities, explicit opening equity and cost, and linked quantity and value reversals. The bulk CSV import (up to 500 rows) posts each row through the same command in one all-or-nothing transaction with retry tokens derived from the import token. The physical count sheet import validates every row (including the last-movement check and reserved quantities), skips unchanged rows and posts one count document per warehouse (50 lines each) under the same all-or-nothing rules. See docs/STOCK_CONTROL.md.

- Supplier accounting uses accounting.payables. Unmatched supplier bills need their own payables.post_unmatched grant and an active expense account. Keep company locking, source matching, actor-bound retries, controlled journals, positive payment limits, append-only reversals and linked-document correction order. Opening supplier credits share the single opening batch and its net control total, fund applications and refunds up to their unapplied balance, and reverse only after those settlements. Payments and refunds may name another active asset account that is not a mapped control account; store it on the entry, copy it to reversals and bind it into retry fingerprints. Allocated payments (2–50 open bills of one supplier, atomic, retry-bound by allocation token) reuse the single payment path and may share a payment reference only within one allocation. Service credits post a supplier credit note against one open bill (receipt, line-matched, unmatched or opening) with the separate payables.service_credit grant: active revenue or expense account that is not a payable, receivable or stock control mapping, amount limited to the bill outstanding balance, account stored on the entry and copied to reversals, bound into retry fingerprints with the supplier reference unique per kind, with the exact credit-account and payable-control journal guarded in PostgreSQL; the bill cannot be reversed while one is active. See docs/PAYABLES.md.

- Sales order confirmation, fulfillment, reversal and cancellation use sales.services. Preserve company locking, remaining order quantities, stock and valuation atomicity, retry tokens, immutable snapshots and disabled-module history. The CSV order import (sales.imports) resolves item codes then calls confirm with the same grants and client token. See docs/SALES_ORDERS.md.

- Sales stock reservations use sales.reservations. Preserve held quantities through partial dispatch and reversal until explicit release or expiry (expired holds lapse and are formally released on the next release or re-reserve), stock availability, cancellation cleanup and company-locked overbooking checks. See docs/SALES_ORDERS.md.

- Customer accounting uses accounting.receivables. Invoice only posted fulfillment at its frozen prices. Preserve company locking, actor-bound retries, ledger balance checks, cumulative return allocations, same-customer credit application, allocated collections (2–50 invoices of one customer, atomic, retry-bound), one reconciled opening batch of customer invoices and credits before customer posting (receivables.import_opening, net control total, exact linked reversals only after their settlements, opening credits fund applications and refunds up to their unapplied balance), funded-settlement reversal checks and the correction order from settlements to invoice to fulfillment. Collections, allocated collections and refunds may name another active asset account that is not a mapped control account; store it on the entry, copy it to reversals and bind it into retry fingerprints. Service credits post a credit note against one open invoice with the separate receivables.service_credit grant: active revenue or expense account that is not a payable, receivable or stock control mapping (the receivables revenue mapping is allowed), amount limited to the invoice outstanding balance, account stored on the entry and copied to reversals, bound into retry fingerprints, with the exact debit-account and receivables-control journal guarded in PostgreSQL; the invoice cannot be reversed while one is active. See docs/RECEIVABLES.md.

- Bank reconciliation uses accounting.banking. Keep company locks, statement versions, exact single, grouped (2–50 ledger lines) or split (2–50 bank lines) matches with exact sums, one use per ledger line across all shapes, and open-statement-only changes. See docs/BANK_RECONCILIATION.md.

- Account security events are global per user (no tenant scope), recorded in identity services without secrets or account-enumeration changes, visible only to the account owner and platform operators.
