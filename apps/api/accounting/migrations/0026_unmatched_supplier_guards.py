from importlib import import_module

from django.db import migrations

OPENING = import_module("accounting.migrations.0021_supplier_opening_guards")
replace = OPENING.replace

UNMATCHED_ENTRY = """
  IF NEW.expense_account_id IS NOT NULL THEN
   IF NEW.receipt_id IS NOT NULL OR NEW.has_matches OR NEW.accrual<>0 OR NEW.service_cost<>0
      OR NOT EXISTS (
       SELECT 1 FROM public.accounting_account a
       JOIN public.accounting_payablesetup s ON s.id=NEW.setup_id AND s.company_id=NEW.company_id
       JOIN public.masters_partner mp ON mp.id=NEW.supplier_id AND mp.company_id=NEW.company_id
       WHERE a.id=NEW.expense_account_id AND a.company_id=NEW.company_id
         AND a.kind='expense' AND a.is_active
         AND a.id NOT IN (s.payable_account_id,s.bank_account_id)
         AND mp.is_active AND mp.is_supplier AND mp.name=NEW.supplier_name
      ) THEN RAISE EXCEPTION 'Invalid unmatched supplier bill account or supplier' USING ERRCODE='23514'; END IF;
   RETURN NEW;
  END IF;"""

UNMATCHED_JOURNAL = """
 IF p.expense_account_id IS NOT NULL THEN
  IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
     OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      JOIN public.accounting_account a ON a.id=p.expense_account_id AND a.kind='expense' AND a.is_active
      WHERE l.journal_id=NEW.id AND l.account_id=p.expense_account_id
        AND l.debit=p.amount AND l.credit=0
     ) OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      WHERE l.journal_id=NEW.id AND l.account_id=s.payable_account_id AND l.credit=p.amount AND l.debit=0
     )
  THEN RAISE EXCEPTION 'Unmatched supplier bill journal requires its expense and payable accounts' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
"""


def guards():
    entry, journal, _ = OPENING.guards(True)
    for row in ("NEW", "source"):
        entry = replace(
            entry,
            f"{row}.target_bill_id,{row}.opening_id)",
            f"{row}.target_bill_id,{row}.opening_id,{row}.expense_account_id)",
        )
    entry = replace(
        entry,
        "  IF NEW.has_matches THEN RETURN NEW; END IF;",
        UNMATCHED_ENTRY + "\n  IF NEW.has_matches THEN RETURN NEW; END IF;",
    )
    journal = replace(
        journal,
        " IF p.kind='apply_credit' THEN",
        UNMATCHED_JOURNAL + " IF p.kind='apply_credit' THEN",
    )
    return entry, journal


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute("""
        ALTER TABLE accounting_payableentry ADD CONSTRAINT payable_entry_expense_fk
         FOREIGN KEY (expense_account_id,company_id,tenant_id)
          REFERENCES accounting_account(id,company_id,tenant_id)
    """)
    for sql in guards():
        editor.execute(sql, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in OPENING.guards(True)[:2]:
        editor.execute(sql, params=None)
    editor.execute("ALTER TABLE accounting_payableentry DROP CONSTRAINT payable_entry_expense_fk")


class Migration(migrations.Migration):
    dependencies = [("accounting", "0025_unmatched_supplier_bills")]
    operations = [migrations.RunPython(protect, unprotect)]
