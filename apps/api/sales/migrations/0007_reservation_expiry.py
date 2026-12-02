from importlib import import_module

from django.db import migrations, models

PRIOR = import_module("sales.migrations.0006_reservation_guards")


def function_sql(source, name, end):
    start = source.index(f"CREATE FUNCTION public.{name}(")
    stop = source.index(end, start) + len(end)
    return source[start:stop].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def replace_once(sql, old, new):
    assert sql.count(old) == 1
    return sql.replace(old, new)


def previous():
    return (
        function_sql(PRIOR.CALCULATIONS, "sales_hold_remaining", "$$;"),
        function_sql(PRIOR.GUARDS, "sales_guard_reservation", "END $$;"),
    )


def expiring():
    hold, guard = previous()
    hold = replace_once(
        hold,
        " SELECT r.quantity-coalesce((",
        " SELECT CASE WHEN r.expires_at IS NOT NULL AND r.expires_at<=now() THEN 0::numeric ELSE r.quantity-coalesce((",
    )
    hold = replace_once(hold, " ),0)\n FROM", " ),0) END\n FROM")
    guard = replace_once(
        guard,
        " SELECT coalesce(sum(public.sales_hold_remaining(r.id)),0) INTO held",
        " IF NEW.expires_at IS NOT NULL AND NEW.expires_at<=now() THEN\n"
        "  RAISE EXCEPTION 'Reservation expiry must be in the future' USING ERRCODE='23514';\n"
        " END IF;\n"
        " SELECT coalesce(sum(public.sales_hold_remaining(r.id)),0) INTO held",
    )
    return hold, guard


def install(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in expiring():
        editor.execute(sql, params=None)


def restore(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in previous():
        editor.execute(sql, params=None)


class Migration(migrations.Migration):
    dependencies = [("sales", "0006_reservation_guards")]
    operations = [
        migrations.AddField(
            model_name="salesreservation",
            name="expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(install, restore),
    ]
