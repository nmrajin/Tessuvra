# Tessuvra ERP by Omilique IT — SaaS and standalone delivery

Date: 5 November 2026 (Asia/Dhaka)
Status: Product direction and implementation plan. The existing code is a foundation; the full ERP and delivery capabilities below remain implementation work.

## Product and repository boundaries

Omilique IT is building one complete, configurable ERP product with both a hosted SaaS service and a standalone/dedicated installation option. The full business scope from the earlier implementation blueprint is retained. SaaS adds a delivery and commercial layer; it does not replace or reduce the ERP scope. The product is a fresh codebase. The old DMA ERP remains a source of business requirements only.

The supplied GitHub and GitLab repositories at nmrajin/omilique_it both contain the studio's existing bilingual Astro portfolio and storefront demos. Their README and studio configuration identify the owner as Omilique IT. Treat these repositories as studio/marketing context. Keep the ERP source in a separate product repository on both hosts; avoid mixing a customer business application into the portfolio.

The product is named Tessuvra ERP, by Omilique IT. Product repositories are https://github.com/nmrajin/Tessuvra and https://gitlab.com/nmrajin/Tessuvra. No domain, pricing, payment provider, production infrastructure or deployment has been selected by this brief. The studio's current contact values are placeholders and are not customer contact details.

Both delivery modes are architecture requirements from the foundation onward. Use the same business modules, APIs, database schema and migrations in each mode. Hosting, provisioning, commercial entitlement policy and operating responsibility can differ. Keep SaaS billing integrations out of the business kernel so a standalone installation does not require an active connection to Omilique IT's hosted billing service for ordinary ERP operations.

## Full ERP scope remains in place

| Area | Retained product scope |
|---|---|
| Shared platform | Companies, branches, roles/actions, audit, versioned configuration, approvals, numbering, files, imports/exports and integrations |
| Purchasing | Requisitions, approvals, supplier quotations, purchase orders, receipt/QC, supplier invoices and payment allocations |
| Sales | Customer orders, reservations, dispatch/challans, invoices, payment allocations, returns and credit notes |
| Inventory | Warehouses, stock and valuation movements, reservations, transfers, stocktakes, batches and serials |
| Finance | Chart of accounts, journals, AR/AP, fiscal controls, bank reconciliation and financial reporting; supported tax/localization requirements |
| People and projects | Employees, attendance, calendars, work hierarchy/WBS, tasks, timecards, approvals and project costing; controlled payroll and EVMS milestones as previously scoped |
| Manufacturing | BOM versions, production orders, material usage/returns, WIP, batch completion, per-serial QC and finished goods |
| Reporting and customization | Operational and financial reports, company branding, supported labels/fields, document templates and workflow policies |

Modules are built in milestones, not represented by placeholder working screens. A company can enable the modules its business needs. Configuration uses supported capabilities; it cannot invent a missing accounting or manufacturing rule.

## Two delivery modes, one product

| Concern | Omilique IT hosted SaaS | Standalone/dedicated installation |
|---|---|---|
| Hosting | Operated centrally by Omilique IT | Customer server/cloud or an isolated managed installation |
| Customer boundary | Multiple isolated customer tenants | One customer tenant per installation by default, with multiple companies |
| Database | Shared PostgreSQL proposed, subject to isolation tests | Dedicated PostgreSQL using the same schema and migrations |
| ERP functionality | Common module implementations, subject to selected package and configuration | The same implementations, subject to the agreed package and configuration |
| Commercial administration | Subscription plans, seats/usage, renewals and billing adapters | Deployment/licensing/support policy to be agreed; no hosted checkout dependency in core workflows |
| Updates and operations | Omilique IT manages upgrades, backups and monitoring | Versioned release/upgrade tooling and an explicit customer/operator responsibility agreement |
| Configuration | Scoped company and customer administration | The same scoped administration and published configuration |
| Portability | Customer-scoped export/migration | Import/export using the same documented data model |

Deployment mode is explicit and validated. It is not a customer-specific branch or a reason to disable permission checks. Installation does not imply that licensing, source ownership, support terms, fully offline operation or every localization requirement has been agreed.

## Customer hierarchy

| Level | Meaning | Scope |
|---|---|---|
| Studio operator | Omilique IT | Platform operations, product releases and subscriptions |
| Tenant | One customer account in either delivery mode | Customer administrators, allowed companies, entitlements and commercial status where applicable |
| Company | One legal/operating company inside a tenant | Accounting, stock, documents, configuration and company access |
| Branch, warehouse, department | Units inside a company | Operational permissions and reporting |
| User | One sign-in identity with explicit memberships | Tenant access and separately granted company actions |

An individual may be invited into more than one tenant in the hosted service. Membership in one tenant never authorizes another. A customer can manage multiple companies within one deployment/account according to its package. A standalone installation creates its customer tenant explicitly during provisioning; it never assumes a fallback tenant or company ID.

## Preserve the selected application stack

Keep the independent React/TypeScript staff application, React Router/Vite, TanStack Query and Django/DRF backend, with PostgreSQL and Django-admin-driven configuration.

Django owns tenant authorization, entitlements, configuration publication and business commands. The browser receives authorized context and capabilities. One customer does not receive its own source branch, hardcoded approvers or executable configuration scripts.

The studio portfolio can later advertise the product and link to sign-up or a separate demo environment. It does not need to contain ERP code or customer sessions.

## First change: make customer identity explicit

Tenant, TenantMembership, mandatory company ownership and verified tenant/company context are now implemented in the foundation. PostgreSQL policies now protect forty-eight business tables, including shared masters and transactional stock/accounting; company action grants, invitations and account MFA are implemented. See TENANCY.md for migration, runtime-role and deployment details before adding transaction modules.

The API must authorize the selected tenant and then the selected company, including active membership, tenant status and the requested action. URL, host or header values select context but never grant access.

Global identity and platform subscription records need deliberately scoped control-plane access. Business records, configuration revisions and business audit events need an enforceable tenant/company ownership boundary. The database should reject references that join a record in one tenant to a company or record in another. Tenant ownership is not editable through customer forms.

The tenant administrator manages invitations and authorized company access. Company administrators manage their allowed companies and configuration. Platform administration is a separate privilege; customer users do not become Django superusers. Any support access to customer data needs an explicit grant, expiry, reason and audit trail.

## Isolation design and acceptance gate

For hosted SaaS, propose shared PostgreSQL tables with explicit tenant scope and company scope where relevant. Standalone uses a dedicated database with the same ownership fields and authorization model. Add database row-level security as a second control alongside service authorization. Use a runtime role without table ownership, superuser or BYPASSRLS privileges, with a separate migration role. Test policies under the actual runtime role, including missing context and reused connections. PostgreSQL documents the owner/superuser bypass behavior and default-deny policy behavior [1].

Use transaction-scoped tenant context, rather than a connection setting that can survive into the next customer's request. Background work must establish its own authorized context.

Cache entries, private files, searches, exports, jobs and tenant resource limits must retain the relevant verified customer scope; authorization happens before returning protected data. Tenant switching clears sensitive client caches [2].

Before pooled customer data is accepted, prove:

1. Two tenants, each with multiple companies, cannot read, mutate, export, attach files to, or publish configuration for one another.
2. A user belonging to both tenants receives only the companies and actions allowed in the currently selected tenant.
3. Missing, forged, revoked and suspended contexts fail through both API and Django admin, including related choices, history and bulk actions.
4. Cross-tenant relationships fail at the database boundary. Runtime-role tests demonstrate that missing application filters cannot return another tenant's records.
5. Reused database connections, workers and browser caches cannot carry tenant A's context into tenant B.
6. Recovery and export of one customer produce only that customer's data; platform support actions are attributable.

For standalone acceptance, also prove installation/provisioning, configuration publication, upgrade/rollback rehearsal, backup/restore, and an agreed core ERP workflow without a live hosted billing connection. Run the same core business tests in both modes. Demonstrate customer-scoped export/import between modes on a known dataset and reconcile its records and balances before promising portability.

These are release criteria to implement and test, not current guarantees.

## Subscription and commercial layer

For hosted SaaS, use Plan, PlanVersion, Subscription, Entitlement and Usage records. Keep product capability, commercial entitlement, company configuration and user permission as separate decisions. Resolve commercial entitlements through a defined interface so standalone can use its agreed local package/licensing policy. An operation is available only when all applicable gates allow it; standalone mode never bypasses authorization.

A proposed commercial structure is a base subscription with included seats/companies, optional supported modules, and clearly defined usage limits. Exact prices, billing cycles, trial duration and limits remain product decisions. Do not bill for modules that are still roadmap entries.

Start the pilot with operator-assisted onboarding and recorded billing status if necessary. Manual billing does not remove tenant authorization or plan enforcement. Self-service checkout can follow with a payment adapter, verified/idempotent payment events and server-owned subscription state.

Plan changes, cancellations and failed payments need explicit access and grace policies. Account suspension must not silently delete business records. Export, retention and deletion behavior require a documented product policy before customer onboarding.

## Customer and operator experiences

| Surface | Initial responsibility |
|---|---|
| Customer onboarding | Create tenant, administrator, first company and a published configuration |
| Customer settings | Branding, supported terminology, memberships, configuration history and company settings |
| Tenant subscription screen | Current plan, usage, renewal/billing status and allowed upgrades |
| ERP workspace | Authorized companies and available business modules |
| Omilique IT operator console | Tenant lifecycle, subscriptions, controlled support and service health |
| Django admin | Restricted operational configuration using the same backend services |

A customer changes supported settings and published templates through scoped administration. Deeper industry behavior is a supported module or extension point, with one common release process.

## Current foundation and next implementation order

The 23 November 2026 foundation includes customer accounts, company memberships, tenant-aware API and admin access, PostgreSQL row policies and dedicated customer selection. Procurement, receipt stock, warehouse stock control, valuation, the manual ledger, supplier accounting, sales order fulfillment and customer receivables are usable in both modes. The dedicated HTTPS installer packages a customer database and restricted runtime role. The source reviews record CI evidence for installation, TLS, migrations and isolated archive restoration. Live install, upgrade, restore and monitoring acceptance remain open for each target. Hosted subscriptions, file and queue infrastructure and the remaining ERP workflows are in development. See [foundation status](FOUNDATION_STATUS.md) and [dedicated installation](STANDALONE.md).

| Milestone | Concrete result | Exit evidence |
|---|---|---|
| S0 — shared foundation | Tenant model, membership, company ownership, context, database isolation and explicit delivery mode | Two-tenant isolation tests and standalone provisioning tests pass |
| S1 — administration | Invitations, action grants, administrator MFA, onboarding and operator access controls | Customer cannot gain platform privileges; scoped admin and support audit verified |
| S2 — first ERP workflow | Item/Party masters, requisitions, approvals and purchasing, then inventory/finance integration | The same business flow and exception cases work in both delivery modes |
| S3 — delivery and commercial layer | Hosted plans, entitlements and billing; standalone packaging, installation and upgrade path | Subscription lifecycle tests plus reproducible standalone install/upgrade/restore |
| S4 — commercial core and pilots | Complete sales, inventory, AR/AP and reports; hosted and dedicated pilot operations | Reconciled business outputs, customer isolation, recovery and customer acceptance |
| S5 — full scoped completion | People/projects, manufacturing, supported payroll/localization and advanced costing/reporting in their agreed milestones | Domain-specific business acceptance across the previously scoped ERP modules |

Do S0 before expanding the ERP transaction surface. Commercial/delivery tasks can run alongside business-module work when capacity permits; SaaS checkout is not a prerequisite for building the ERP business kernel. The first purchasing pilot is an incremental release, not completion of the full ERP scope. Avoid estimating a launch date until team capacity, the first customer workflow and the commercial scope are agreed.

## Evidence and references

Studio context checked through the connected apps:
- [GitHub studio README](https://github.com/nmrajin/omilique_it/blob/main/README.md)
- [GitHub studio configuration](https://github.com/nmrajin/omilique_it/blob/main/src/config/site.json)
- [GitLab studio repository](https://gitlab.com/nmrajin/omilique_it)
- Existing project blueprint: DMA_ERP_Implementation_Blueprint_2026-11-05.md. Its full ERP business scope is retained. This direction adds SaaS and standalone delivery as first-class requirements and updates delivery sequencing.

Technical references:
1. [PostgreSQL row security](https://www.postgresql.org/docs/18/ddl-rowsecurity.html)
2. [OWASP multi-tenant security guidance](https://cheatsheetseries.owasp.org/cheatsheets/Multi_Tenant_Security_Cheat_Sheet.html)


The access-management increment now implements company-scoped action roles, revocable invitation capabilities and account authenticator MFA for both delivery modes. See ACCESS.md for current behavior, independent MFA encryption keys and remaining recovery/email/production gates. Full ERP modules remain on the product roadmap.

Shared Unit/Item/Partner masters now support both delivery modes, with version-checked shared services, scoped admin/frontend screens, forced policies/composite relationships and generated master API/client contracts. See MASTER_DATA.md. Requisitions, independent approvals and per-company/year numbering are now implemented; see PURCHASING.md. Purchase orders and receipt quantity tracking/reversals are implemented in FULFILLMENT.md. Quantity transfers/issues/returns are implemented in STOCK_CONTROL.md. The manual ledger, independent posting, period controls, reversals and trial balance are implemented in ACCOUNTING.md. STOCK_VALUATION.md implements opt-in costing and automatic stock journals; historical/opening stock migration remains a follow-up. PAYABLES.md covers the receipt-matched supplier subledger.

Quantity stock control now includes same-company warehouse transfers, company-use issues and physical supplier returns with shared services and compensating reversals in both deployment modes (STOCK_CONTROL.md). STOCK_VALUATION.md adds opt-in moving-average costs and linked financial postings. Opening balances and historical valuation cutover are available in both delivery modes.

The General ledger module now exposes the implemented single-currency manual ledger in both delivery modes. It includes automatic stock posting and receipt-matched supplier accounting. Service credits, hosted subscription billing, statutory tax and financial statement workflows remain open.
