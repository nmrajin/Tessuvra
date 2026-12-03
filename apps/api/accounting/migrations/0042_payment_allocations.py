from django.conf import settings
from django.db import migrations, models

FUNCTION = "public.acct_payable_entry_fn()"
PLAIN = "(p.supplier_id=NEW.supplier_id AND p.reference=NEW.reference)"
GROUPED = (
    "(p.supplier_id=NEW.supplier_id AND p.reference=NEW.reference AND "
    "(NEW.kind<>'payment' OR NEW.allocation_token IS NULL "
    "OR p.allocation_token IS DISTINCT FROM NEW.allocation_token))"
)


def patch(editor, old, new):
    """Rewrite the live payable entry guard so one allocated payment shares its reference."""
    if editor.connection.vendor != "postgresql":
        return
    with editor.connection.cursor() as cursor:
        cursor.execute("SELECT pg_get_functiondef(%s::regprocedure)", [FUNCTION])
        sql = cursor.fetchone()[0]
        assert sql.count(old) == 1, old
        cursor.execute(sql.replace(old, new, 1))


def allow_shared_reference(apps, editor):
    patch(editor, PLAIN, GROUPED)


def restore_unique_reference(apps, editor):
    patch(editor, GROUPED, PLAIN)


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0041_settlement_account_mapping_guards"),
        ("foundation", "0008_accountevent"),
        ("masters", "0002_item_item_scope_identity_and_more"),
        ("purchasing", "0017_stock_document_import_token"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="payableentry",
            name="allocation_token",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddIndex(
            model_name="payableentry",
            index=models.Index(fields=["company", "allocation_token"], name="payable_allocation"),
        ),
        migrations.RunPython(allow_shared_reference, restore_unique_reference),
    ]
