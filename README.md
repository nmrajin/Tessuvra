# Tessuvra ERP — foundation

**By Omilique IT** · One core. Every company. · Licensed under [Apache-2.0](LICENSE)

An independent Django/DRF backend and React Router/Vite staff workspace. The foundation has explicit customer accounts, company access, PostgreSQL row policies, company roles/invitations, authenticator MFA, shared item/unit/partner masters and Django-admin-driven configuration. Purchase requisitions now support versioned drafts, company numbering, independent approvals and historical snapshots. Purchase orders, partial stock/service receipts, warehouse balances and compensating receipt reversals now build on approved requests. Stock control adds warehouse transfers, company-use issues and physical supplier returns. A manual general ledger now supports scoped accounts, periods, independent posting, exact reversals and trial balance. Clean-history companies can opt into per-warehouse weighted-average stock valuation, linked receipt/issue/return journals and inventory/ledger reconciliation.

Omilique IT is building one complete ERP for both hosted SaaS and standalone/dedicated installation, using the same business code, APIs, schema and migrations. Customer tenancy and standalone account selection are implemented; a dedicated HTTPS installer is available, and commercial entitlements and additional ERP modules remain in development. Supplier accounting adds receipt-matched bills, credits and payment records. Sales fulfillment supports customer invoices, collections and ledger reconciliation. See [customer accounting](docs/RECEIVABLES.md). See [dedicated installation](docs/STANDALONE.md), [sales orders](docs/SALES_ORDERS.md), [recovery and readiness](docs/RECOVERY.md), [supplier accounting](docs/PAYABLES.md), [stock valuation](docs/STOCK_VALUATION.md), [manual accounting](docs/ACCOUNTING.md), [stock control](docs/STOCK_CONTROL.md), [orders and receipt stock](docs/FULFILLMENT.md), [purchase requisitions](docs/PURCHASING.md), [web audit](docs/WEB_AUDIT.md), [shared master data](docs/MASTER_DATA.md), [access management](docs/ACCESS.md), [tenancy and deployment modes](docs/TENANCY.md) and [product direction](docs/SAAS_DIRECTION.md). The studio portfolio repositories are separate from this product.

## Quick local development

Requirements: Python 3.12+, uv and Node 22+. Use two terminals from this directory.

Backend (explicit SQLite development convenience):

```bash
cd apps/api
uv sync --frozen
export DJANGO_DEBUG=1 ERP_ALLOW_SQLITE=1 ERP_DEPLOYMENT_MODE=saas
uv run python manage.py migrate
# Supply your own local-only password, at least 12 characters:
export DEMO_PASSWORD='your-local-development-password'
uv run python manage.py seed_demo
uv run python manage.py runserver 127.0.0.1:8000
```

Frontend:

```bash
cd apps/web
npm ci
npm run dev
```

Open http://127.0.0.1:5173 and sign in with **owner@example.test** and the supplied DEMO_PASSWORD. The seed command never automatically resets an existing password. On a fresh database it explicitly creates two customer accounts and three demo companies; it refuses production settings. Select a customer account, then a company. Older databases receive explicit migrated ownership mappings; see the tenancy notes before importing real data.

The frontend proxies API/admin/static requests to Django, keeping the browser on one origin. No browser access/refresh tokens or production seed fallbacks are used. Fonts are served locally.

## See company configuration work

1. Open Company settings, change the display name, terminology or accent and save a draft.
2. Check the preview. The published workspace remains unchanged.
3. Publish; the frontend reloads the backend configuration. Refresh the browser to verify persistence.
4. Switch to the second company and verify it is unchanged.
5. Alternatively open Django admin → Configuration revisions, add a revision using the current published base version, and use the Publish action. The frontend consumes that publication too.

Work references and purchase requisitions are implemented module entry points. Shared Units, Items and customer/supplier masters feed the requisition workflow. Purchase orders and receipt stock use the same masters; opt-in valuation and financial posting share those commands. Planned modules cannot be enabled until implemented. Company administrators cannot edit or delete published revisions or grant themselves global identity/platform permissions. Company roles can separately grant configuration drafting, publication, work and audit actions.

## Checks before pushing

Install `uv`, Node, Python, Nginx and the Playwright Chromium shell. For a fresh checkout, run `(cd apps/web && npm ci && npx playwright install chromium --only-shell)` once to install the browser.

Set `TESSUVRA_TEST_DATABASE_URL` to a fresh, disposable PostgreSQL database. The database user needs permission to create test databases and roles for the PostgreSQL security tests. The browser suite migrates and seeds the supplied database. Run from the repository root.

```bash
TESSUVRA_TEST_DATABASE_URL=postgresql://localhost/tessuvra_test bash scripts/check-local.sh
```

The script checks backend formatting, migrations, five API contracts, dependency advisories, the backend suite, frontend formatting and types, the production build, Chromium with the real API, and the Nginx edge. The browser suite listens on ports 8000 and 5173. Without a test database URL it uses SQLite and skips PostgreSQL-specific concurrency and row-level security checks.

Use `bash scripts/check_standalone.sh` on a Docker Compose host to exercise the dedicated HTTPS stack. For the database archive and restore rehearsal, see [recovery checks](docs/RECOVERY.md).

## PostgreSQL / Docker local integration

```bash
cp .env.example .env
# Set your local secrets; URL-encode special characters in DATABASE_URL credentials.
docker compose build
docker compose run --rm api uv run --no-dev python manage.py migrate
docker compose run --rm api uv run --no-dev python manage.py seed_demo
docker compose up
```

Open http://127.0.0.1:8080. For operator provisioning, create a platform superuser, add Tenant/TenantMembership records, then run the `provision_company` command documented in docs/ACCESS.md to create a company and its first administrator. Other teammates join through explicit invitations. Publish the initial configuration. Operating company configuration requires explicit customer and company memberships. For standalone, set ERP_DEPLOYMENT_MODE=standalone and ERP_STANDALONE_TENANT_ID to that explicit customer UUID. Both modes retain the same permissions.

Compose is development integration only and was not executed in the initial workspace (no Docker daemon). Production needs TLS/reverse-proxy validation, secrets management, security review, MFA-key provisioning/recovery, shared ingress throttling, observability and proven backup/restore before deployment.

## API surface

| Endpoint | Access |
|---|---|
| GET /api/v1/session/ | Session status, authorized customer/company lists, deployment mode + CSRF cookie |
| POST /api/v1/auth/login/, logout/ | CSRF-protected session operations |
| GET /api/v1/tenants/{tenant}/companies/{id}/bootstrap/ | Active customer and company members |
| GET/POST /api/v1/tenants/{tenant}/companies/{id}/configuration/ | Configuration read/draft grants |
| POST /api/v1/tenants/{tenant}/companies/{id}/configuration/{revision}/publish/ | Configuration publish grant; base-version conflict checks |
| GET/POST /api/v1/tenants/{tenant}/companies/{id}/work-references/ | Separate work read/create grants; module enablement checked on creation |
| GET /api/v1/tenants/{tenant}/companies/{id}/activity/ | Audit read grant |

| GET/POST /api/v1/auth/security/; POST confirm/, disable/ | Own authenticator MFA lifecycle; password/code checks |
| POST /api/v1/auth/mfa/verify/ | Completes a five-minute password-verified login challenge |
| GET/POST /api/v1/tenants/{tenant}/companies/{id}/roles/; PUT roles/{role}/ | Company administrators |
| GET /api/v1/tenants/{tenant}/companies/{id}/members/; PUT members/{member}/ | Company administrators; protects the last active administrator |
| GET/POST /api/v1/tenants/{tenant}/companies/{id}/invitations/; DELETE invitations/{invite}/ | Company administrators; one-time capability returned only at creation |
| POST /api/v1/auth/invitations/accept/ | Valid invitation capability, invited email and matching existing sign-in or new-account password |

| GET/POST /api/v1/tenants/{tenant}/companies/{id}/units/, items/, partners/ | Separate catalog/partner read and maintain grants |
| GET/PUT /api/v1/tenants/{tenant}/companies/{id}/units/{record}/, items/{record}/, partners/{record}/ | Scoped reads and version-checked updates; no deletion |

## Repository workflow

This project is a standalone repository. Its root contains `apps/`, `infra/`, `scripts/` and the CI configuration. All commands above run from this repository root.

The [GitHub](https://github.com/nmrajin/Tessuvra) and [GitLab](https://gitlab.com/nmrajin/Tessuvra) repositories hold the open-source product codebase. Keep changes in these repositories; the legacy DMA ERP repository is a requirements reference and has no runtime dependency on this application. Do not commit environment files, development databases or browser traces.

Hosted CI is paused on the review branch. GitHub push and pull request triggers are disabled, and the GitLab configuration prevents pipeline creation. Run the checks locally and include `[skip ci]` in the head commit while the pause is in effect. Keep the hosted job definitions available for resumption.

## Community & License

- **License:** [Apache License 2.0](LICENSE) — Copyright 2026 Omilique IT
- **Contributing:** See [CONTRIBUTING.md](CONTRIBUTING.md) for local setup, contract checks and pull request guidelines
- **Security:** See [SECURITY.md](SECURITY.md) for private vulnerability reporting
- **Code of Conduct:** See [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)

See [foundation status](docs/FOUNDATION_STATUS.md) and [agent conventions](AGENTS.md) for current limits and next steps.

Purchase-requisition endpoints and the setup/lifecycle rules are documented in [PURCHASING.md](docs/PURCHASING.md). Production browser/security/dependency checks and remaining deployment acceptance are documented in [WEB_AUDIT.md](docs/WEB_AUDIT.md).
