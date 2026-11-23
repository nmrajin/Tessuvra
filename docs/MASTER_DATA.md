# Shared master data

Tessuvra now has company-scoped unit, item and business-partner masters in the shared SaaS/standalone product. These catalog records feed the implemented purchase-requisition workflow; purchase orders and receipt stock now use them (see FULFILLMENT.md). STOCK_VALUATION.md adds opt-in warehouse costing and linked financial posting.

## Working behavior

| Record | Fields and rules |
|---|---|
| Unit | Code, name, decimal places (0–6), active state. Code and precision are fixed after creation. |
| Item | Code, name, stock/service type, base unit, description, active state. Code, type and base unit are fixed after creation. New/active items require an active unit from the same company. |
| Partner | Code, name, customer/supplier flags, email, phone, address, active state. At least one role is required; one entity can have both roles. Code is fixed after creation. |

Codes are trimmed, converted to uppercase and unique without regard to case **within a company**. They use letters, digits, dots, underscores and hyphens. Names and descriptive/contact fields remain editable. Records have creation/update timestamps and a version counter. Archiving retains identifiers and references; supported API/admin interfaces do not delete records. A unit cannot be archived while an active item uses it. Archived items can still be read, but cannot be reactivated while their unit is archived.

The frontend provides Units, Items and customer/supplier screens with search, active/archive filters and server pagination. Item forms search and paginate active unit choices rather than silently choosing a default or fetching an unbounded list. Partner labels follow published company terminology. Sidebar navigation scrolls independently as modules grow.

Every update supplies the version it read. Services lock the company, recheck access and compare versions before applying the update/audit event. Stale edits return HTTP 409 with master_conflict; the frontend retains the unsaved form and offers an explicit reload. Django admin carries the same version in its form and reports conflicts without overwriting another editor's changes. Codes/precision/base-unit/type changes are rejected server-side through the shared command service.

## Permissions and isolation

| Grant | Access |
|---|---|
| catalog.read | Item/unit API and frontend reads |
| catalog.manage | Item/unit mutations and scoped Django administration |
| partners.read | Partner API and frontend reads |
| partners.manage | Partner mutations and scoped Django administration |

Company administrators receive these actions. Existing built-in members and custom roles do not automatically acquire them. Assign both read and manage actions to a custom role that needs the corresponding frontend maintenance screens. Customer membership never substitutes for company access. These core masters are available independently of transaction-module enablement; enabling them does not expose an unfinished purchasing/inventory module.

All writes use masters.services.save_master from both the API and Django admin. It owns actor attribution, validation, versioning and transactional AuditEvent entries. Payloads cannot set company, tenant, actors, timestamps or version on creation. Update version is an expected counter, not a client-selected stored value. Tenant scope remains mandatory for background/CLI calls too.

The masters app's 0001 migration depends on foundation 0004 and adds forced PostgreSQL tenant policies to Unit, Item and Partner. Composite foreign keys keep company and actor relationships within the tenant, and item base units within the **same company and tenant**. Purchasing adds five more protected tables. The current runtime-role check requires thirty-five tables and seventeen enabled financial/stock guards and rejects ownership of protected business tables.

Apply the migration as the owner/migration connection, grant the restricted runtime role access to the new tables, then run deployment checks with that runtime connection. SQLite supports local development but does not establish PostgreSQL policy/row-lock correctness. CI tests use the restricted role and real PostgreSQL concurrency for lost updates and competing item creation/unit archival.

## API and generated contract

The existing tenant/company prefix is /api/v1/tenants/{tenant_id}/companies/{company_id}/.

| Route suffix | Methods |
|---|---|
| units/, items/, partners/ | GET paginated list, POST create |
| units/{id}/, items/{id}/, partners/{id}/ | GET record, PUT version-checked update |

List filters: search (code/name), active (true/false, omitted means both), page; items additionally accept kind=stock/service, and partners role=customer/supplier/both. Unsupported filter/payload fields fail validation. DELETE/PATCH are unavailable. Writes retain session authentication and CSRF checks. Error fields are consistently an object; non-field errors use non_field_errors.

The checked-in contracts/master-data.openapi.json is generated from these runtime routes/serializers and validated as OpenAPI. The frontend imports its generated request/response types from app/lib/generated/master-data.ts; no customer data or live database is required for generation. CI checks both artifacts for drift:

```bash
cd apps/api
uv run python manage.py export_master_contract
uv run python manage.py export_master_contract --check
cd ../web
npm run contract:generate
npm run contract:check
```

Generated TypeScript is excluded from manual Prettier formatting because the generator owns its output. Runtime response tests validate master responses against the checked-in schema. The contract currently covers the six master route patterns (twelve operations); older foundation/auth/access endpoints still have manually maintained frontend types. Their conversion remains follow-up work.

## Next workflow

Requisitions/approvals can now reference explicit items, units and suppliers instead of free-text substitutes. Requisition numbering, document snapshots, quantity/precision validation and independent approval policies are implemented in PURCHASING.md. STOCK_CONTROL.md adds quantity transfers/issues and physical returns. Unit conversion, tax rules, historical valuation migration, imports/exports and further customer-specific fields/workflow policies remain separate increments. Before documents use these records, their services and relationships must retain the same scope, immutable meaning, audit and concurrency rules. Production recovery/email/operations gates from ACCESS.md and FOUNDATION_STATUS.md also remain open.
