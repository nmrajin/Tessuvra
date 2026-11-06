from django.db import migrations

TABLES = ["stockdocument", "stockdocumentline"]
RELATIONSHIPS = [
    (
        "stockdocument",
        "sd_company_fk",
        "(company_id, tenant_id)",
        "foundation_company (id, tenant_id)",
    ),
    (
        "stockdocument",
        "sd_actor_fk",
        "(tenant_id, created_by_id)",
        "foundation_tenantmembership (tenant_id, user_id)",
    ),
    (
        "stockdocument",
        "sd_reverser_fk",
        "(tenant_id, reversed_by_id)",
        "foundation_tenantmembership (tenant_id, user_id)",
    ),
    (
        "stockdocument",
        "sd_receipt_fk",
        "(receipt_id, company_id, tenant_id)",
        "purchasing_goodsreceipt (id, company_id, tenant_id)",
    ),
    (
        "stockdocumentline",
        "sdl_company_fk",
        "(company_id, tenant_id)",
        "foundation_company (id, tenant_id)",
    ),
    (
        "stockdocumentline",
        "sdl_document_fk",
        "(document_id, company_id, tenant_id)",
        "purchasing_stockdocument (id, company_id, tenant_id)",
    ),
    (
        "stockdocumentline",
        "sdl_document_kind_fk",
        "(document_id, document_kind, company_id, tenant_id)",
        "purchasing_stockdocument (id, kind, company_id, tenant_id)",
    ),
    (
        "stockdocumentline",
        "sdl_warehouse_fk",
        "(warehouse_id, company_id, tenant_id)",
        "purchasing_warehouse (id, company_id, tenant_id)",
    ),
    (
        "stockdocumentline",
        "sdl_item_unit_fk",
        "(item_id, unit_id, company_id, tenant_id)",
        "masters_item (id, base_unit_id, company_id, tenant_id)",
    ),
    (
        "stockdocumentline",
        "sdl_receipt_fk",
        "(document_id, receipt_id, company_id, tenant_id)",
        "purchasing_stockdocument (id, receipt_id, company_id, tenant_id)",
    ),
    (
        "stockdocumentline",
        "sdl_source_fk",
        "(receipt_line_id, receipt_id, warehouse_id, item_id, unit_id, company_id, tenant_id)",
        "purchasing_receiptline (id, receipt_id, warehouse_id, item_id, unit_id, company_id, tenant_id)",
    ),
    (
        "stockmovement",
        "stock_document_line_fk",
        "(document_line_id, warehouse_id, item_id, unit_id, company_id, tenant_id)",
        "purchasing_stockdocumentline (id, warehouse_id, item_id, unit_id, company_id, tenant_id)",
    ),
]


def protect(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for table, name, columns, target in RELATIONSHIPS:
        schema_editor.execute(
            f"ALTER TABLE purchasing_{table} ADD CONSTRAINT {name} FOREIGN KEY {columns} REFERENCES {target} DEFERRABLE INITIALLY IMMEDIATE"
        )
    for model in TABLES:
        table = f"purchasing_{model}"
        schema_editor.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        schema_editor.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        predicate = "tenant_id = NULLIF(current_setting('tessuvra.tenant_id', true), '')::uuid"
        schema_editor.execute(
            f"CREATE POLICY tenant_isolation ON {table} USING ({predicate}) WITH CHECK ({predicate})"
        )


def unprotect(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for table, name, _, _ in reversed(RELATIONSHIPS):
        schema_editor.execute(f"ALTER TABLE purchasing_{table} DROP CONSTRAINT {name}")
    for model in TABLES:
        table = f"purchasing_{model}"
        schema_editor.execute(f"DROP POLICY tenant_isolation ON {table}")
        schema_editor.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        schema_editor.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [("purchasing", "0006_stockdocument_stockdocumentline_and_more")]
    operations = [migrations.RunPython(protect, unprotect)]
