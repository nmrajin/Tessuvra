from django.db import migrations

TABLES = [
    "documentcounter",
    "warehouse",
    "purchaseorder",
    "purchaseorderline",
    "goodsreceipt",
    "receiptline",
    "stockmovement",
]


def relationships():
    for model in TABLES:
        yield (
            model,
            f"{model}_company_fk",
            "(company_id, tenant_id)",
            "foundation_company (id, tenant_id)",
        )
    for model, fields in [
        ("warehouse", ["updated_by_id"]),
        ("purchaseorder", ["created_by_id"]),
        ("goodsreceipt", ["created_by_id", "reversed_by_id"]),
        ("stockmovement", ["actor_id"]),
    ]:
        for field in fields:
            yield (
                model,
                f"{model}_{field}_fk",
                f"(tenant_id, {field})",
                "foundation_tenantmembership (tenant_id, user_id)",
            )
    for model, field, target in [
        ("purchaseorder", "supplier_id", "masters_partner"),
        ("purchaseorder", "requisition_id", "purchasing_requisition"),
        ("goodsreceipt", "order_id", "purchasing_purchaseorder"),
        ("goodsreceipt", "warehouse_id", "purchasing_warehouse"),
        ("receiptline", "order_id", "purchasing_purchaseorder"),
        ("receiptline", "warehouse_id", "purchasing_warehouse"),
        ("stockmovement", "warehouse_id", "purchasing_warehouse"),
    ]:
        yield (
            model,
            f"{model}_{field}_scope_fk",
            f"({field}, company_id, tenant_id)",
            f"{target} (id, company_id, tenant_id)",
        )
    yield (
        "purchaseorderline",
        "pol_order_req_fk",
        "(order_id, requisition_id, company_id, tenant_id)",
        "purchasing_purchaseorder (id, requisition_id, company_id, tenant_id)",
    )
    yield (
        "purchaseorderline",
        "pol_source_line_fk",
        "(requisition_line_id, requisition_id, item_id, unit_id, company_id, tenant_id)",
        "purchasing_requisitionline (id, requisition_id, item_id, unit_id, company_id, tenant_id)",
    )
    yield (
        "receiptline",
        "grl_order_line_fk",
        "(order_line_id, order_id, item_id, unit_id, company_id, tenant_id)",
        "purchasing_purchaseorderline (id, order_id, item_id, unit_id, company_id, tenant_id)",
    )
    yield (
        "receiptline",
        "grl_receipt_order_fk",
        "(receipt_id, order_id, company_id, tenant_id)",
        "purchasing_goodsreceipt (id, order_id, company_id, tenant_id)",
    )
    yield (
        "receiptline",
        "grl_receipt_warehouse_fk",
        "(receipt_id, warehouse_id, company_id, tenant_id)",
        "purchasing_goodsreceipt (id, warehouse_id, company_id, tenant_id)",
    )
    yield (
        "stockmovement",
        "stock_receipt_line_fk",
        "(receipt_line_id, warehouse_id, item_id, unit_id, company_id, tenant_id)",
        "purchasing_receiptline (id, warehouse_id, item_id, unit_id, company_id, tenant_id)",
    )


def protect(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for model, name, columns, target in relationships():
        schema_editor.execute(
            f"ALTER TABLE purchasing_{model} ADD CONSTRAINT {name} FOREIGN KEY {columns} REFERENCES {target} DEFERRABLE INITIALLY IMMEDIATE"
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
    for model, name, _, _ in relationships():
        schema_editor.execute(f"ALTER TABLE purchasing_{model} DROP CONSTRAINT {name}")
    for model in TABLES:
        table = f"purchasing_{model}"
        schema_editor.execute(f"DROP POLICY tenant_isolation ON {table}")
        schema_editor.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        schema_editor.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [("purchasing", "0004_documentcounter_goodsreceipt_purchaseorder_and_more")]
    operations = [migrations.RunPython(protect, unprotect)]
