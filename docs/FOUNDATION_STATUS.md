# Foundation milestone — 5 November 2026

## Working

- Separate Django/DRF backend and React Router/Vite frontend, with migrations and locked dependencies.
- Email identity, cookie sessions, CSRF-protected login/logout and authenticated writes.
- Company memberships with admin/member roles. Company IDs are explicit; unauthorized IDs return 404.
- Django admin company filtering and restricted company choices; membership/global-user administration is platform-superuser-only.
- Typed, allowlisted configuration payloads; immutable published revisions through supported interfaces, base-version conflict detection and transactional audit events.
- Real frontend preview, save-draft and publish flow; Django admin publication drives the same frontend without a rebuild.
- Company-scoped work references, server pagination/search, duplicate-code validation and module-disable enforcement.
- Responsive staff workspace and explicit, optional development demo profiles.

## Verification

- Backend: 22 tests pass locally on explicit development SQLite; two PostgreSQL concurrency tests skip locally and are required by the PostgreSQL CI job.
- Browser: four real-backend Chromium scenarios pass (login/scope/work/logout; draft/publish/reload; Django-admin-to-frontend publication; mobile overflow/navigation).
- Frontend type checking and production SPA build pass.
- Django system check and migration drift check pass; Ruff and Prettier checks pass.
- The foundation passed a GitLab runner pipeline on PostgreSQL: all 24 backend tests, including both concurrency tests, and all four browser scenarios passed. This ran before standalone-repository extraction; rerun CI in the new repositories after upload.
- Docker application image/Compose execution remains unverified.
- A GitHub Actions workflow runs the same checks from the standalone root; its results must be recorded against the actual Tessuvra commit.

## Boundaries

This is an initial foundation, not a complete ERP or a production-ready release. Financial, stock, purchasing, sales, HR and manufacturing workflows are not implemented; the API refuses to enable planned modules.

Company admin/member roles are deliberately coarse. MFA, invitation/password-reset flows, fine-grained role grants, configuration reviewer separation, distributed login throttling, full API/OpenAPI client generation, production auditing/retention, monitoring and tested recovery remain follow-up work.

The target is the full previously scoped ERP, delivered both as Omilique IT hosted SaaS and as a standalone/dedicated installation. Both modes use the same business code, APIs, schema and migrations. The implementation still has company scope only and has no customer Tenant, subscription, production installation package or PostgreSQL row-policy implementation. Verify tenant isolation before pooled customer onboarding and installation/upgrade/recovery before standalone release; see [product and delivery direction](SAAS_DIRECTION.md).

The first useful business master is WorkReference. It does not yet implement the legacy TDO/project/subtask/WBS hierarchy. No business rule or existing production data was inferred/imported from the old backends.

## Next implementation slice

1. Add customer Tenant ownership, memberships, authorized context and database isolation with two-tenant tests.
2. Add action grants, scoped customer onboarding/provisioning, MFA and generated API contracts.
3. Agree the first customer workflow/work hierarchy, then add shared Item/Party masters, numbering and requisitions with approvals for both delivery modes.
4. Add commercial entitlement interfaces, hosted subscription lifecycle and standalone packaging/upgrade tooling alongside the full ERP module roadmap.

The product repositories are [GitHub](https://github.com/nmrajin/Tessuvra) and [GitLab](https://gitlab.com/nmrajin/Tessuvra). Both are private. CI runs from the repository root; record runner results against the commit being reviewed. Further product changes belong in these repositories.
