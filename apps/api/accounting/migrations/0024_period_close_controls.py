from importlib import import_module

from django.db import migrations

LEDGER = import_module("accounting.migrations.0002_ledger_guards")
SQL_TOOLS = import_module("accounting.migrations.0010_customer_return_guards")


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    old = SQL_TOOLS.definition(LEDGER, "acct_period_guard_fn")
    guard = SQL_TOOLS.replace_once(
        old,
        "  IF (OLD.starts_on,OLD.ends_on) IS DISTINCT FROM (NEW.starts_on,NEW.ends_on) AND EXISTS",
        """  IF OLD.is_closed AND (OLD.starts_on,OLD.ends_on) IS DISTINCT FROM (NEW.starts_on,NEW.ends_on)
  THEN RAISE EXCEPTION 'Reopen the period before changing its dates' USING ERRCODE='23514'; END IF;
  IF (OLD.starts_on,OLD.ends_on) IS DISTINCT FROM (NEW.starts_on,NEW.ends_on) AND EXISTS""",
    )
    guard = SQL_TOOLS.replace_once(
        guard,
        " RETURN NEW;",
        """ IF NEW.is_closed AND (TG_OP='INSERT' OR NOT OLD.is_closed) AND EXISTS (
  SELECT 1 FROM public.accounting_bankstatement s
  WHERE s.company_id=NEW.company_id AND s.tenant_id=NEW.tenant_id AND s.status='open'
    AND s.starts_on<=NEW.ends_on AND s.ends_on>=NEW.starts_on
 ) THEN RAISE EXCEPTION 'Reconcile or void overlapping open bank statements before closing' USING ERRCODE='23514'; END IF;
 RETURN NEW;""",
    )
    editor.execute(guard, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor == "postgresql":
        editor.execute(SQL_TOOLS.definition(LEDGER, "acct_period_guard_fn"), params=None)


class Migration(migrations.Migration):
    dependencies = [("accounting", "0023_bank_guards")]
    operations = [migrations.RunPython(protect, unprotect)]
