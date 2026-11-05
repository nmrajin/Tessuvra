# Tessuvra ERP foundation

This repository is an independent React Router/Vite + Django/DRF product. The legacy DMA ERP repository is a requirements reference only.

- Work only in this standalone repository. Do not push new product changes into the legacy DMA ERP repository.

- Product owner: Omilique IT. Build the full previously scoped ERP for both hosted SaaS and standalone/dedicated installation using one business codebase, API contract, schema and migration path. The current build remains company-scoped; see docs/SAAS_DIRECTION.md. Tenant isolation must precede pooled customer onboarding. Standalone mode retains authorization and does not couple normal ERP operations to the hosted billing service.
- The nmrajin/omilique_it repositories contain the studio portfolio. Do not treat them as empty ERP repositories or upload ERP source into them without an explicit repository-placement instruction.

- Keep business mutations in backend services shared by the API and Django admin.
- Company scope is mandatory. Do not introduce fallback company IDs, client-trusted role flags, local production seed stores, or customer-specific branches.
- Published configuration revisions are immutable through supported interfaces. Drafts have a base revision and publishing must reject stale drafts.
- Roles are intentionally limited to company admin/member in this milestone. Fine-grained permissions, MFA and approval review are follow-up work.
- Work-reference reads retain historical access when a module is disabled; creation is blocked server-side.
- Frontend route boundaries use React Router; TanStack Query owns remote-data caching. Clear sensitive cache on logout/company switching.
- Business modules that are not implemented must remain unavailable, not fake working pages.
- Run API checks/tests and frontend typecheck/build. Browser tests must use the real backend; do not replace them with mocked response tests.
- PostgreSQL concurrency tests must run in CI. SQLite development checks cannot establish row-lock correctness.
