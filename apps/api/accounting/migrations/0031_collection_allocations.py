from django.conf import settings
from django.db import migrations, models

FUNCTION = "public.acct_receivable_entry_fn()"
PLAIN = "(NEW.kind IN ('collection','refund') AND p.reference=NEW.reference)"
GROUPED = (
    "(NEW.kind IN ('collection','refund') AND p.reference=NEW.reference AND "
    "(NEW.allocation_token IS NULL OR p.allocation_token IS DISTINCT FROM NEW.allocation_token))"
)


def patch(editor, old, new):
    """Rewrite the live receivable entry guard so one allocated payment shares its reference."""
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
        ("accounting", "0030_bank_split_matches"),
        ("foundation", "0008_accountevent"),
        ("purchasing", "0016_supplier_credit_settlement"),
        ("sales", "0008_reservation_allocation"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="receivableentry",
            name="allocation_token",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddIndex(
            model_name="receivableentry",
            index=models.Index(
                fields=["company", "allocation_token"], name="receivable_allocation"
            ),
        ),
        migrations.RunPython(allow_shared_reference, restore_unique_reference),
    ]
