from django.db import migrations

TABLES = ["approvalpolicy", "numbersequence", "requisition", "requisitionline", "approvaldecision"]


def relationships():
    for model in TABLES:
        yield (
            model,
            f"pr_{model}_company_fk",
            "(company_id, tenant_id)",
            "foundation_company (id, tenant_id)",
        )
    for model, fields in [
        ("approvalpolicy", ["updated_by_id"]),
        ("requisition", ["created_by_id", "updated_by_id", "submitted_by_id"]),
        ("approvaldecision", ["actor_id"]),
    ]:
        for field in fields:
            yield (
                model,
                f"pr_{model}_{field}_fk",
                f"(tenant_id, {field})",
                "foundation_tenantmembership (tenant_id, user_id)",
            )
    for field, target in [
        ("supplier_id", "masters_partner"),
        ("work_reference_id", "foundation_workreference"),
        ("policy_id", "purchasing_approvalpolicy"),
    ]:
        yield (
            "requisition",
            f"pr_{field}_scope_fk",
            f"({field}, company_id, tenant_id)",
            f"{target} (id, company_id, tenant_id)",
        )
    for model in ["requisitionline", "approvaldecision"]:
        yield (
            model,
            f"pr_{model}_document_fk",
            "(requisition_id, company_id, tenant_id)",
            "purchasing_requisition (id, company_id, tenant_id)",
        )
    yield (
        "requisitionline",
        "pr_line_item_unit_fk",
        "(item_id, unit_id, company_id, tenant_id)",
        "masters_item (id, base_unit_id, company_id, tenant_id)",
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
    dependencies = [("purchasing", "0001_initial")]
    operations = [migrations.RunPython(protect, unprotect)]
