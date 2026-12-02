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

Download filtered CSV uses the filters on the current screen and includes all matching rows up to 5,000. A larger result asks the user to narrow the filters. The UTF-8 attachment quotes all fields and prefixes common spreadsheet formula starters in text cells. Each export records its collection and row count in company activity.

Use **Import CSV** on Units, Items or Partners to download a header template and preview up to 200 new records from a UTF-8 file up to 512 KiB. The preview reports errors by source line. A confirmed import validates the file again, takes the company lock, and saves the entire batch with per-record audit events and an import summary in company activity. Any row error rolls back the batch. Codes that already exist, including archived records, are reported as conflicts.

All files require `code` and `name`. Item files also require `base_unit_code` for an active unit in the same company, so load units before items. Optional columns can be left empty or omitted. Use `true` or `false` for boolean fields. New records default to active. Units default to zero decimal places, items to stock, and partners to supplier.

Every update supplies the version it read. Services lock the company, recheck access and compare versions before applying the update/audit event. Stale edits return HTTP 409 with master_conflict; the frontend retains the unsaved form and offers an explicit reload. Django admin carries the same version in its form and reports conflicts without overwriting another editor's changes. Codes/precision/base-unit/type changes are rejected server-side through the shared command service.

## Permissions and isolation

| Grant | Access |
|---|---|
| catalog.read | Item/unit API and frontend reads |
| catalog.manage | Item/unit mutations and scoped Django administration |
| catalog.export | Filtered item/unit CSV with catalog.read |
| catalog.import | Preview and import item/unit CSV with catalog.read and catalog.manage |
| partners.read | Partner API and frontend reads |
| partners.manage | Partner mutations and scoped Django administration |
| partners.export | Filtered partner CSV with partners.read |
| partners.import | Preview and import partner CSV with partners.read and partners.manage |

Company administrators receive these actions. Assign the relevant read, manage, import and export grants when configuring a custom role. Production import and export access also require MFA. Customer membership never substitutes for company access. Core masters are available independently of transaction-module enablement.

All writes use masters.services.save_master from both the API and Django admin. It owns actor attribution, validation, versioning and transactional AuditEvent entries. Payloads cannot set company, tenant, actors, timestamps or version on creation. Update version is an expected counter, not a client-selected stored value. Tenant scope remains mandatory for background/CLI calls too.

The masters app's 0001 migration depends on foundation 0004 and adds forced PostgreSQL tenant policies to Unit, Item and Partner. Composite foreign keys keep company and actor relationships within the tenant, and item base units within the **same company and tenant**. Purchasing adds five more protected tables. The current runtime-role check requires forty-seven tables and forty-nine enabled financial, stock and sales guards and rejects ownership of protected business tables.

Apply the migration as the owner/migration connection, grant the restricted runtime role access to the new tables, then run deployment checks with that runtime connection. SQLite supports local development but does not establish PostgreSQL policy/row-lock correctness. CI tests use the restricted role and real PostgreSQL concurrency for lost updates and competing item creation/unit archival.

## API and generated contract

The existing tenant/company prefix is /api/v1/tenants/{tenant_id}/companies/{company_id}/.

| Route suffix | Methods |
|---|---|
| units/, items/, partners/ | GET paginated list, POST create |
| units/{id}/, items/{id}/, partners/{id}/ | GET record, PUT version-checked update |
| master-data/export/{collection}/ | GET filtered CSV for units, items or partners |
| master-data/import/{collection}/ | GET header template, POST multipart `file` and `mode` (`preview` or `import`) |

List and export filters include search (code/name) and active (true/false, omitted means both). Items additionally accept kind=stock/service, and partners role=customer/supplier/both. Lists accept page. Unsupported filter or payload fields fail validation. Writes retain session authentication and CSRF checks. Error fields are consistently an object, with general validation errors under non_field_errors.

CSV upload responses report the input row count, the committed row count, and row validation messages in `issues`. File-level errors use the standard validation envelope. Row issues always produce a committed count of zero.

The checked-in contracts/master-data.openapi.json is generated from these runtime routes/serializers and validated as OpenAPI. The frontend imports its generated request/response types from app/lib/generated/master-data.ts; no customer data or live database is required for generation. CI checks both artifacts for drift:

```bash
cd apps/api
uv run python manage.py export_master_contract
uv run python manage.py export_master_contract --check
cd ../web
npm run contract:generate
npm run contract:check
```

Generated TypeScript is excluded from manual Prettier formatting because the generator owns its output. Runtime response tests validate master responses against the checked-in schema. The contract covers lists, details, create/update and CSV import/export. Foundation, purchasing, accounting and sales each have a separate generated contract.

## Next workflow

Requisitions and approvals reference explicit items, units and suppliers. Requisition numbering, document snapshots, quantity precision and independent approval policies are implemented in PURCHASING.md. STOCK_CONTROL.md adds transfers, issues and physical returns. Unit conversion, tax rules, imports for other modules, and additional customer-specific fields and workflow policies remain open.
