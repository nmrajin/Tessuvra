from importlib import import_module

from django.db import migrations

CREDITS = import_module("accounting.migrations.0019_supplier_credit_guards")
OPENING = import_module("accounting.migrations.0021_supplier_opening_guards")
UNMATCHED = import_module("accounting.migrations.0026_unmatched_supplier_guards")
replace = OPENING.replace

BALANCE = CREDITS.BALANCE.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)

NEW_BALANCE = """
CREATE OR REPLACE FUNCTION public.acct_payable_balance(bill uuid) RETURNS numeric LANGUAGE sql STABLE AS $$
 SELECT CASE WHEN b.kind='credit' AND b.opening_id IS NOT NULL THEN
  coalesce((
   SELECT sum(CASE WHEN e.reverses_id IS NULL THEN e.amount ELSE -e.amount END)
   FROM public.accounting_payableentry e
   JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
   WHERE e.bill_id=b.id
  ),0)-b.amount
 ELSE b.amount-coalesce((
  SELECT sum((CASE WHEN e.reverses_id IS NULL THEN e.amount ELSE -e.amount END)
         * (CASE WHEN e.bill_id=b.id AND e.kind IN ('refund','apply_credit') THEN -1 ELSE 1 END))
  FROM public.accounting_payableentry e
  JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
  WHERE e.bill_id=b.id OR e.target_bill_id=b.id
 ),0) END
 FROM public.accounting_payableentry b WHERE b.id=bill
$$;
"""

NEW_OPENING_ENTRY = replace(
    OPENING.OPENING_ENTRY,
    "WHERE e.opening_id=b.id AND e.reverses_id IS NULL)<b.invoice_count",
    "WHERE e.opening_id=b.id AND e.kind='bill' AND e.reverses_id IS NULL)<b.invoice_count",
)

CREDIT_ENTRY = """
 IF NEW.kind='credit' AND NEW.opening_id IS NOT NULL THEN
  IF NEW.receipt_id IS NOT NULL OR NEW.bill_id IS NOT NULL OR NEW.target_bill_id IS NOT NULL
     OR NEW.stock_return_id IS NOT NULL OR NEW.expense_account_id IS NOT NULL OR NEW.has_matches
     OR NEW.accrual<>0 OR NEW.service_cost<>0 OR NEW.due_date IS NOT NULL
     OR NOT EXISTS (
      SELECT 1 FROM public.accounting_payableopening b
      JOIN public.masters_partner mp ON mp.id=NEW.supplier_id AND mp.company_id=NEW.company_id
      WHERE b.id=NEW.opening_id AND b.company_id=NEW.company_id AND b.setup_id=NEW.setup_id
        AND b.created_by_id=NEW.created_by_id AND b.entry_date=j.entry_date
        AND mp.is_active AND mp.is_supplier AND mp.name=NEW.supplier_name
        AND (SELECT count(*) FROM public.accounting_payableentry e
             WHERE e.opening_id=b.id AND e.kind='credit' AND e.reverses_id IS NULL)<b.credit_count
     ) THEN RAISE EXCEPTION 'Invalid or completed supplier opening credit' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
"""

NEW_OPENING_JOURNAL = replace(
    OPENING.OPENING_JOURNAL,
    "AND l.debit=p.amount AND l.credit=0 AND b.entry_date=NEW.entry_date",
    "AND l.debit=CASE WHEN p.kind='credit' THEN 0 ELSE p.amount END\n"
    "        AND l.credit=CASE WHEN p.kind='credit' THEN p.amount ELSE 0 END\n"
    "        AND b.entry_date=NEW.entry_date",
)
NEW_OPENING_JOURNAL = replace(
    NEW_OPENING_JOURNAL,
    "WHERE l.journal_id=NEW.id AND l.account_id=s.payable_account_id AND l.credit=p.amount AND l.debit=0\n"
    "     )\n  THEN RAISE EXCEPTION 'Supplier opening journal",
    "WHERE l.journal_id=NEW.id AND l.account_id=s.payable_account_id\n"
    "        AND l.credit=CASE WHEN p.kind='credit' THEN 0 ELSE p.amount END\n"
    "        AND l.debit=CASE WHEN p.kind='credit' THEN p.amount ELSE 0 END\n"
    "     )\n  THEN RAISE EXCEPTION 'Supplier opening journal",
)

OPENING_SOURCE = """AND public.acct_active_supplier_bill(b)
 ) THEN RAISE EXCEPTION 'Settlement requires an active supplier bill'"""

CREDIT_SOURCE = """AND (
    public.acct_active_supplier_bill(b)
    OR (p.kind IN ('refund','apply_credit') AND b.kind='credit' AND b.opening_id IS NOT NULL
     AND b.reverses_id IS NULL
     AND EXISTS (SELECT 1 FROM public.accounting_journalentry WHERE id=b.journal_id AND status='posted')
     AND NOT EXISTS (
      SELECT 1 FROM public.accounting_payableentry r
      JOIN public.accounting_journalentry rj ON rj.id=r.journal_id AND rj.status='posted'
      WHERE r.reverses_id=b.id
     ))
   )
 ) THEN RAISE EXCEPTION 'Settlement requires an active supplier bill'"""

COMMIT_OLD = OPENING.OPENING[
    OPENING.OPENING.index(
        "CREATE FUNCTION public.acct_payable_opening_commit_fn()"
    ) : OPENING.OPENING.index("END $$;", OPENING.OPENING.index("acct_payable_opening_commit_fn()"))
    + len("END $$;")
].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)

OLD_COUNT = "SELECT count(*)<>NEW.invoice_count OR coalesce(sum(p.amount),0)<>NEW.control_total"
NEW_COUNT = (
    "SELECT count(*) FILTER (WHERE p.kind='bill')<>NEW.invoice_count\n"
    "     OR count(*) FILTER (WHERE p.kind='credit')<>NEW.credit_count\n"
    "     OR coalesce(sum(CASE WHEN p.kind='credit' THEN -p.amount ELSE p.amount END),0)"
    "<>NEW.control_total"
)
COMMIT_NEW = replace(COMMIT_OLD, OLD_COUNT, NEW_COUNT)


def guards():
    entry, journal = UNMATCHED.guards()
    settlement = OPENING.guards(True)[2]
    entry = replace(entry, OPENING.OPENING_ENTRY, NEW_OPENING_ENTRY)
    entry = replace(entry, " IF NEW.kind<>'bill' THEN", CREDIT_ENTRY + " IF NEW.kind<>'bill' THEN")
    entry = replace(
        entry,
        "IF source.kind<>'bill' OR source.reverses_id IS NOT NULL",
        "IF (source.kind<>'bill' AND NOT (source.kind='credit' AND source.opening_id IS NOT NULL"
        " AND NEW.kind IN ('refund','apply_credit')))\n"
        "     OR source.reverses_id IS NOT NULL",
    )
    journal = replace(journal, OPENING.OPENING_JOURNAL, NEW_OPENING_JOURNAL)
    settlement = replace(settlement, OPENING_SOURCE, CREDIT_SOURCE)
    return entry, journal, settlement


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    entry, journal, settlement = guards()
    for sql in (NEW_BALANCE, COMMIT_NEW, settlement, entry, journal):
        editor.execute(sql, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    entry, journal = UNMATCHED.guards()
    for sql in (OPENING.guards(True)[2], entry, journal, COMMIT_OLD, BALANCE):
        editor.execute(sql, params=None)


class Migration(migrations.Migration):
    dependencies = [("accounting", "0027_opening_supplier_credits")]
    operations = [migrations.RunPython(protect, unprotect)]
