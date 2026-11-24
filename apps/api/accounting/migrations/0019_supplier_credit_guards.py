from importlib import import_module

from django.db import migrations

MATCHING = import_module("accounting.migrations.0017_supplier_match_guards")
replace = MATCHING.RETURNS.replace_once

BALANCE = """
CREATE FUNCTION public.acct_payable_balance(bill uuid) RETURNS numeric LANGUAGE sql STABLE AS $$
 SELECT b.amount-coalesce((
  SELECT sum((CASE WHEN e.reverses_id IS NULL THEN e.amount ELSE -e.amount END)
         * (CASE WHEN e.bill_id=b.id AND e.kind IN ('refund','apply_credit') THEN -1 ELSE 1 END))
  FROM public.accounting_payableentry e
  JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
  WHERE e.bill_id=b.id OR e.target_bill_id=b.id
 ),0)
 FROM public.accounting_payableentry b WHERE b.id=bill
$$;
"""

SETTLEMENT = """
CREATE FUNCTION public.acct_supplier_settlement_check(
 p public.accounting_payableentry, posting_date date
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE funded uuid; destination uuid; amount_due numeric;
BEGIN
 IF p.target_bill_id IS NOT NULL AND EXISTS (
  SELECT 1 FROM public.accounting_payableentry e
  JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
  WHERE e.company_id=p.company_id AND j.entry_date>posting_date
   AND (p.target_bill_id IN (e.id,e.bill_id,e.target_bill_id,e.reverses_id)
    OR EXISTS (
      SELECT public.acct_supplier_bill_receipts(p.target_bill_id)
      INTERSECT
      (SELECT public.acct_supplier_bill_receipts(coalesce(e.bill_id,e.reverses_id,e.id))
       UNION SELECT public.acct_supplier_bill_receipts(e.target_bill_id))
    )
   )
 ) THEN RAISE EXCEPTION 'Supplier credit application dates cannot move backwards' USING ERRCODE='23514'; END IF;

 IF p.reverses_id IS NOT NULL THEN
  IF p.kind='bill' AND EXISTS (
   SELECT 1 FROM public.accounting_payableentry e
   JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
   WHERE (e.bill_id=p.reverses_id OR e.target_bill_id=p.reverses_id)
    AND e.reverses_id IS NULL AND NOT EXISTS (
     SELECT 1 FROM public.accounting_payableentry r
     JOIN public.accounting_journalentry rj ON rj.id=r.journal_id AND rj.status='posted'
     WHERE r.reverses_id=e.id
    )
  ) THEN RAISE EXCEPTION 'Reverse linked supplier settlements first' USING ERRCODE='23514'; END IF;
  funded := CASE WHEN p.kind='apply_credit' THEN p.target_bill_id
                 WHEN p.kind IN ('credit','payment') THEN p.bill_id END;
  IF funded IS NOT NULL AND EXISTS (
   SELECT 1 FROM public.accounting_payableentry e
   JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
   WHERE e.bill_id=funded AND e.kind IN ('refund','apply_credit') AND e.reverses_id IS NULL
    AND NOT EXISTS (
     SELECT 1 FROM public.accounting_payableentry r
     JOIN public.accounting_journalentry rj ON rj.id=r.journal_id AND rj.status='posted'
     WHERE r.reverses_id=e.id
    )
  ) AND public.acct_payable_balance(funded)+p.amount>0
  THEN RAISE EXCEPTION 'Reverse supplier credit settlements before reversing their funding' USING ERRCODE='23514'; END IF;
  RETURN;
 END IF;

 IF p.kind NOT IN ('payment','apply_credit','refund') THEN RETURN; END IF;
 IF p.accrual<>0 OR p.service_cost<>0 OR NOT EXISTS (
  SELECT 1 FROM public.accounting_payableentry b
  JOIN public.accounting_journalentry sj ON sj.id=b.journal_id
  JOIN public.accounting_journalentry j ON j.id=p.journal_id AND j.ledger_id=sj.ledger_id
  WHERE b.id=p.bill_id AND b.company_id=p.company_id AND b.setup_id=p.setup_id
   AND b.supplier_id=p.supplier_id AND b.receipt_id=p.receipt_id
   AND public.acct_active_supplier_bill(b)
 ) THEN RAISE EXCEPTION 'Settlement requires an active supplier bill' USING ERRCODE='23514'; END IF;
 amount_due := public.acct_payable_balance(p.bill_id);
 IF p.kind='payment' AND p.amount>amount_due
 THEN RAISE EXCEPTION 'Payment exceeds outstanding supplier bill balance' USING ERRCODE='23514'; END IF;
 IF p.kind IN ('refund','apply_credit') AND p.amount> -amount_due
 THEN RAISE EXCEPTION 'Settlement exceeds available supplier credit' USING ERRCODE='23514'; END IF;

 IF p.kind='refund' AND EXISTS (
  SELECT 1 FROM public.accounting_payableentry e
  JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
  WHERE e.id<>p.id AND e.company_id=p.company_id AND e.supplier_id=p.supplier_id
   AND e.kind='refund' AND e.reference=p.reference AND e.reverses_id IS NULL
   AND NOT EXISTS (
    SELECT 1 FROM public.accounting_payableentry r
    JOIN public.accounting_journalentry rj ON rj.id=r.journal_id AND rj.status='posted'
    WHERE r.reverses_id=e.id
   )
 ) THEN RAISE EXCEPTION 'Duplicate supplier refund reference' USING ERRCODE='23514'; END IF;
 IF p.kind='apply_credit' AND (
  NOT EXISTS (
   SELECT 1 FROM public.accounting_payableentry b
   JOIN public.accounting_journalentry sj ON sj.id=b.journal_id
   JOIN public.accounting_journalentry j ON j.id=p.journal_id AND j.ledger_id=sj.ledger_id
   WHERE b.id=p.target_bill_id AND b.id<>p.bill_id AND b.company_id=p.company_id
    AND b.setup_id=p.setup_id AND b.supplier_id=p.supplier_id
    AND public.acct_active_supplier_bill(b)
  ) OR p.amount>public.acct_payable_balance(p.target_bill_id)
 ) THEN RAISE EXCEPTION 'Credit must fit an active bill for the same supplier' USING ERRCODE='23514'; END IF;

 destination := CASE WHEN p.kind='payment' THEN p.bill_id ELSE p.target_bill_id END;
 IF destination IS NOT NULL AND EXISTS (
  SELECT 1 FROM public.purchasing_stockdocument d
  WHERE d.receipt_id IN (SELECT public.acct_supplier_bill_receipts(destination))
    AND d.kind='supplier_return' AND d.reversed_at IS NULL
    AND NOT EXISTS (
     SELECT 1 FROM public.accounting_payableentry c
     JOIN public.accounting_journalentry j ON j.id=c.journal_id AND j.status='posted'
     WHERE c.stock_return_id=d.id AND c.bill_id=destination AND c.kind='credit'
      AND c.reverses_id IS NULL AND NOT EXISTS (
       SELECT 1 FROM public.accounting_payableentry r
       JOIN public.accounting_journalentry rj ON rj.id=r.journal_id AND rj.status='posted'
       WHERE r.reverses_id=c.id
      )
    )
 ) THEN RAISE EXCEPTION 'Supplier return credit is pending for the destination bill' USING ERRCODE='23514'; END IF;
END $$;
"""

APPLICATION_JOURNAL = """
 IF p.kind='apply_credit' THEN
  IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
    OR NOT EXISTS (
     SELECT 1 FROM public.accounting_journalline
     WHERE journal_id=NEW.id AND account_id=s.payable_account_id AND debit=p.amount AND credit=0
    ) OR NOT EXISTS (
     SELECT 1 FROM public.accounting_journalline
     WHERE journal_id=NEW.id AND account_id=s.payable_account_id AND credit=p.amount AND debit=0
    )
  THEN RAISE EXCEPTION 'Credit application requires equal payable control entries' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
"""


def guards(updated):
    entry, journal, _ = MATCHING.guards(True)
    if not updated:
        return entry, journal
    for row in ("NEW", "source"):
        entry = replace(
            entry,
            f"{row}.due_date,{row}.has_matches)",
            f"{row}.due_date,{row}.has_matches,{row}.target_bill_id)",
        )
    entry = replace(
        entry,
        "WHERE p.bill_id=source.id\n              AND p.reverses_id IS NULL",
        "WHERE (p.bill_id=source.id OR p.target_bill_id=source.id)\n              AND p.reverses_id IS NULL",
    )
    entry = replace(
        entry,
        "(NEW.kind='payment' AND source.receipt_id<>NEW.receipt_id)",
        "(NEW.kind<>'credit' AND source.receipt_id<>NEW.receipt_id)",
    )
    start = entry.index("  SELECT source.amount-coalesce")
    end = entry.index("\n END IF;", start)
    entry = (
        entry[:start]
        + "  PERFORM public.acct_supplier_settlement_check(NEW,j.entry_date);"
        + entry[end:]
    )
    journal = replace(
        journal,
        " PERFORM public.acct_company_lock(p.company_id);",
        " PERFORM public.acct_company_lock(p.company_id);\n"
        " PERFORM public.acct_supplier_settlement_check(p,NEW.entry_date);",
    )
    journal = replace(
        journal,
        " SELECT stock.clearing_account_id",
        APPLICATION_JOURNAL + " SELECT stock.clearing_account_id",
    )
    journal = replace(
        journal,
        "WHEN p.kind='bill' THEN -p.amount",
        "WHEN p.kind IN ('bill','refund') THEN -p.amount",
    )
    journal = replace(
        journal,
        "CASE WHEN p.kind='payment' THEN -p.amount ELSE 0 END",
        "CASE WHEN p.kind='payment' THEN -p.amount WHEN p.kind='refund' THEN p.amount ELSE 0 END",
    )
    return entry, journal


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute("""
        ALTER TABLE accounting_payableentry ADD CONSTRAINT supplier_credit_target_scope_fk
        FOREIGN KEY (target_bill_id,company_id,tenant_id)
        REFERENCES accounting_payableentry(id,company_id,tenant_id)
    """)
    editor.execute(BALANCE, params=None)
    editor.execute(SETTLEMENT, params=None)
    for sql in guards(True):
        editor.execute(sql, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in guards(False):
        editor.execute(sql, params=None)
    editor.execute("""
        DROP FUNCTION public.acct_supplier_settlement_check(public.accounting_payableentry,date);
        DROP FUNCTION public.acct_payable_balance(uuid);
        ALTER TABLE accounting_payableentry DROP CONSTRAINT supplier_credit_target_scope_fk
    """)


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0018_supplier_credit_settlement"),
        ("purchasing", "0016_supplier_credit_settlement"),
    ]
    operations = [migrations.RunPython(protect, unprotect)]
