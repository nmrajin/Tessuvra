# Customer tenancy and deployment modes

Tessuvra now has an explicit customer-account boundary above legal companies. This is a foundation increment, not a hosted-SaaS release or a production installer.

## Ownership and authorization

- Tenant is the customer account; TenantMembership authorizes access to that account. It is separate from Membership, which grants company admin/member access.
- Company belongs to a tenant. Company slugs are unique within that tenant, so different customers can use the same local company slug.
- Company, Membership, CompanyRole, Invitation, ConfigurationRevision, WorkReference, AuditEvent, Unit, Item and Partner have mandatory tenant ownership. Their default ORM managers return no rows without explicit context and filter the current tenant when scoped.
- API paths are now /api/v1/tenants/{tenant_id}/companies/{company_id}/.... The previous company-only paths are removed. A selected path is not authorization: active tenant and company membership are checked separately.
- Session bootstrap lists only the caller's active customer memberships and authorized companies. Customer/company switching clears scoped browser caches; keys include both identifiers.
- Tenant membership alone never grants company access. Suspension or membership revocation blocks existing company grants. Customer accounts do not automatically acquire Django superuser privileges.

Tenant, TenantMembership, UserSecurity, LoginBucket, AccountEvent and PasswordResetRequest are control-plane tables (AccountEvent is a personal security history, global per user and outside the protected-table counts). Platform superusers administer Tenant/TenantMembership, and session discovery uses explicit user filters. They contain no ERP transaction payloads. UserSecurity contains encrypted MFA credentials and hashed recovery codes; it is accessible only through the own-identity security service and has no model admin. They are not protected by the tenant business-table row policies. Password reset requests contain encrypted addresses and are selected by deployment. The dedicated worker rechecks active membership in the pinned account before sending. Treat these queries as privileged application code and preserve the identity and deployment predicates.

## PostgreSQL protection

Migration 0003 adds forced row-level-security policies on the original five tenant-owned business tables; migration 0004 adds CompanyRole and Invitation, for seven protected tables. The masters app 0001 adds Unit, Item and Partner, for ten protected tables, including same-company unit references. Purchasing migrations add five protected requisition/policy/sequence/line/decision tables and matching composite relationships, bringing that stage to fifteen. Purchase-order/receipt/warehouse/stock migrations add seven more, bringing that stage to twenty-two. Stock-document/entry policies add two more, for that stage total of twenty-four. The manual ledger adds six more, bringing that stage to thirty. Stock valuation adds three more, supplier accounting adds two, sales orders and fulfillment add four, and customer accounting adds two. Sales stock reservations bring that stage to forty-two tables. Supplier invoice matching and opening balances add one table each. Bank reconciliation adds two and grouped bank matching one, and customer opening balances add one more (`accounting_receivableopening`), bringing the required total to **48**. The check also requires **51** enabled financial, stock and sales guards, including the two customer opening guards (`acct_receivable_opening`, `acct_receivable_opening_commit`). Policies require the transaction-local tessuvra.tenant_id to match each row. Missing/empty context is denied. Composite foreign keys also keep company links and actor/member references in the same tenant, including raw SQL writes.

Application code enters tenant_scope(actor, tenant_id), which verifies active membership and establishes a transaction scope. Nested scopes and rollback restore the previous context. Jobs/commands must explicitly enter the same scope; an ambient task or prior request cannot supply a default customer.

Use separate migration and runtime database roles. With production settings, tenant operations and manage.py check --deploy reject a superuser, BYPASSRLS role, table-owner membership, or missing forced policies. Tests create an unprivileged role and exercise unfiltered reads, forged writes, foreign relationships, actual API/admin requests and reused connections under that role. Development SQLite cannot prove these controls.

Runtime provisioning must grant database CONNECT, schema USAGE, required table SELECT/INSERT/UPDATE/DELETE and sequence USAGE/SELECT. It must not grant table ownership, schema creation, migration-role membership, superuser, BYPASSRLS or role-administration rights. Apply schema migrations as the separate owner role, grant any new object permissions, then run deployment checks using the runtime connection. The local Compose database user is intentionally a development owner and is not a production runtime example.

## SaaS and standalone

Set ERP_DEPLOYMENT_MODE explicitly to saas or standalone in production. Development defaults to saas only while DJANGO_DEBUG=1.

Standalone additionally requires ERP_STANDALONE_TENANT_ID to be an existing customer UUID. Discovery, API and admin reject other customers even if the signed-in user has other memberships. This restricts customer access using the same code and schema; it does not disable company permissions or depend on hosted billing. It is not a general production installer, licensing solution or offline certification.

For first provisioning, a platform operator creates Tenant and TenantMembership records explicitly, then uses provision_company for an initial company/admin. The platform operator also needs explicit tenant membership. Company administrators create scoped invitation links; acceptance verifies an unguessable, expiring, single-use capability before entering its ownership scope. This is the sole capability-authorized exception to pre-existing membership; see ACCESS.md. Company administrators can email a newly created invitation when SMTP is configured. Customer-account signup remains a follow-up.

## Django admin

Open /admin/?tenant={tenant_id}, or choose an authorized account in the admin account selector. Company data is unavailable without a selected account. Lists, related choices, object lookup and publication use the scoped models/services. Tenant context is carried through links and forms; conflicting URL and posted form contexts are rejected. A missing context fails closed rather than choosing a default customer. Recent global admin actions are hidden to avoid mixing account histories.

Global users and control-plane membership administration remain platform-superuser-only. Company roles and existing company memberships use shared access services and explicit company-administrator checks. Tenant-owned company choices are scoped even for platform operators. Form transport JavaScript improves navigation; it is not an authorization boundary.

## Existing databases

Migrations 0002 and 0003 add ownership without assuming old companies share a customer. Every pre-existing company gets its own explicit migrated customer account. Existing company members retain their active/inactive state. Former configuration/audit/work actors receive inactive customer memberships only to preserve attribution, without granting access. The migration test verifies this behavior.

Review ownership mappings before moving real data. Combining migrated accounts is a separately controlled migration because company, actor and membership relationships must remain consistent. A downgrade can conflict with company slugs that became valid under tenant-level uniqueness; rehearse a rollback against a copy and do not promise a blind database reversal.

On a fresh development database, seed_demo explicitly creates two demo customer accounts with three companies. It remains opt-in, requires DEBUG and a supplied local password, and never runs automatically in production.

## Boundaries and next steps

The current change protects existing company/configuration/work-reference/audit paths. Private file storage, exports, external workers/search infrastructure and tenant resource quotas do not exist yet; their isolation is a future acceptance gate, not something established by these tests. Company action grants, MFA and scoped invitations are now implemented; see ACCESS.md for limits. Support-access workflows, billing, production backup/restore and installer/upgrade packaging remain to implement.

Any new business model must extend tenant ownership, receive its PostgreSQL row policy and appropriate composite relationships, and add runtime-role tests. Update the runtime role/schema check when the protected table set grows.
