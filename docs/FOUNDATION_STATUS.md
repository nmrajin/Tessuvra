# Tessuvra access-management foundation — 6 November 2026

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
- Company roles with separate configuration read/draft/publish, work read/create and audit grants; shared API/admin access services and last-administrator protection.
- Revocable three-day single-use invitation links, existing-identity sign-in checks and no automatic privilege/reactivation grants.
- Encrypted authenticator MFA, hashed one-use recovery codes, replay/lockout controls, pending login challenges and security-version session invalidation. Native admin login uses the same MFA-aware flow.
- Operator-only initial company/admin provisioning command.
- Migration of pre-existing companies into separate customer accounts; historical actor attribution does not grant access.

## Verification

- Local backend: 51 tests pass on explicit development SQLite; seven PostgreSQL-only cases skip (concurrency and restricted-role/RLS scenarios, including invitations, roles and recovery-code single consumption).
- Local browser: seven Chromium scenarios pass against the real backend, covering login/company isolation, configuration persistence, Django-admin publication, mobile navigation and cross-customer switching/forged URLs, invitation acceptance/delegated roles/revocation and MFA enrollment/recovery sign-in.
- Schema/data backfill is tested by migrating actual legacy-schema rows forward.
- Ruff, Prettier, TypeScript, production SPA build, Django system checks and migration-drift checks pass.
- PostgreSQL CI on both hosts must verify the actual review commit; local SQLite does not establish row-policy correctness. Record observed runner results on the PR/MR.
- Desktop, mobile and scoped-admin pages were visually reviewed. Docker application-image/Compose execution remains unverified.

## Boundaries

This is a foundation increment for the full ERP product, not a complete or production-ready release. Purchasing, sales, stock, finance, people and manufacturing transactions remain planned and cannot be enabled as fake operational modules.

Customer-account signup, emailed invitation delivery, password reset, recovery-code regeneration/operator recovery, authentication-event auditing, passkeys, mandatory configuration reviewer separation, distributed password/IP throttling and generated API contracts remain follow-up work. Invitation creation returns a link for explicit private sharing and does not send an email. MFA uses a manual authenticator setup key; production requires independent encryption keys and administrator enrollment. See ACCESS.md.

Current policies protect company, membership, role, invitation, configuration, work-reference and business audit records. Global identity, UserSecurity and Tenant/TenantMembership control-plane tables use explicit service/admin authorization; they are not covered by those business-table row policies. File storage, exports, external queues/search and resource quotas are not implemented yet and need their own isolation proof.

Hosted subscriptions/billing, production backup/recovery/monitoring, support access, installer/upgrade packaging and full SaaS release acceptance remain incomplete. Standalone mode currently selects one explicit customer; it does not establish licensing terms, fully offline operation or production installation readiness.

## Next slice

1. Generate and validate API/client contracts for the tenant-aware access and business routes.
2. Complete password recovery/email delivery and deployment security procedures before release.
3. Agree the first customer workflow/work hierarchy; add Item/Party masters, numbering and requisitions with approvals for both modes.
4. Add commercial entitlements, hosted subscriptions and standalone installation/upgrade/recovery tooling alongside the complete ERP roadmap.

See [tenancy details](TENANCY.md) and [product direction](SAAS_DIRECTION.md). Product source belongs in the private [GitHub](https://github.com/nmrajin/Tessuvra) and [GitLab](https://gitlab.com/nmrajin/Tessuvra) repositories; the old ERP and studio portfolio are separate.
