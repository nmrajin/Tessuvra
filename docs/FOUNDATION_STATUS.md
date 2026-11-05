# Tessuvra customer-tenancy foundation — 5 November 2026

## Working

- Independent Django/DRF backend and React Router/Vite frontend, locked dependencies and migrations.
- Email identity, cookie sessions and CSRF-protected authentication/writes.
- Customer Tenant and TenantMembership above companies, with separate company admin/member grants.
- Explicit tenant/company URLs, current-membership checks, customer suspension/revocation enforcement and customer-scoped session discovery.
- Default business-model managers fail closed without context; PostgreSQL migrations add forced row policies and same-tenant relationship constraints for the five current business tables.
- Production tenant traffic and deployment checks reject a database owner/privileged runtime role or missing forced policies.
- Frontend customer/company switching with separate cache keys and cleared form state; scoped Django admin links, related choices and conflicting-form-context rejection.
- Versioned configuration, shared API/admin publication services, stale-base conflict checks and transactional audit events.
- Scoped work references with server pagination/search and module-disable enforcement.
- Explicit standalone account selection using the same permissions and schema, with no hosted-billing dependency in existing ERP operations.
- Migration of pre-existing companies into separate customer accounts; historical actor attribution does not grant access.

## Verification

- Local backend: 32 tests pass on explicit development SQLite; five PostgreSQL-only checks skip (two concurrency and three restricted-role/RLS scenarios).
- Local browser: five Chromium scenarios pass against the real backend, covering login/company isolation, configuration persistence, Django-admin publication, mobile navigation and cross-customer switching/forged URLs.
- Schema/data backfill is tested by migrating actual legacy-schema rows forward.
- Ruff, Prettier, TypeScript, production SPA build, Django system checks and migration-drift checks pass.
- PostgreSQL CI on both hosts must verify the actual review commit; local SQLite does not establish row-policy correctness. Record observed runner results on the PR/MR.
- Desktop, mobile and scoped-admin pages were visually reviewed. Docker application-image/Compose execution remains unverified.

## Boundaries

This is a foundation increment for the full ERP product, not a complete or production-ready release. Purchasing, sales, stock, finance, people and manufacturing transactions remain planned and cannot be enabled as fake operational modules.

Roles remain coarse. Customer invitations/self-service onboarding, granular action grants, MFA/password reset, configuration reviewer separation, distributed throttling and generated API contracts remain follow-up work.

Current policies protect company, membership, configuration, work-reference and business audit records. Global identity and Tenant/TenantMembership control-plane tables use explicit service/admin authorization; they are not covered by those business-table row policies. File storage, exports, external queues/search and resource quotas are not implemented yet and need their own isolation proof.

Hosted subscriptions/billing, production backup/recovery/monitoring, support access, installer/upgrade packaging and full SaaS release acceptance remain incomplete. Standalone mode currently selects one explicit customer; it does not establish licensing terms, fully offline operation or production installation readiness.

## Next slice

1. Add scoped onboarding/invitations, granular action grants and administrator MFA.
2. Generate and validate API/client contracts for the tenant-aware routes.
3. Agree the first customer workflow/work hierarchy; add Item/Party masters, numbering and requisitions with approvals for both modes.
4. Add commercial entitlements, hosted subscriptions and standalone installation/upgrade/recovery tooling alongside the complete ERP roadmap.

See [tenancy details](TENANCY.md) and [product direction](SAAS_DIRECTION.md). Product source belongs in the private [GitHub](https://github.com/nmrajin/Tessuvra) and [GitLab](https://gitlab.com/nmrajin/Tessuvra) repositories; the old ERP and studio portfolio are separate.
