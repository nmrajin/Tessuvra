"""Supplier service credits: a credit note against one supplier bill with no stock return.

The entry stores the expense or revenue account it credits. The settlement check, entry and
journal guards are replaced from their current text; downgrade restores the previous ones.
"""

from importlib import import_module

from django.db import migrations

PREVIOUS = import_module("accounting.migrations.0036_settlement_bank_guards")

OLD_SETTLEMENT_CHECK = r"""
CREATE OR REPLACE FUNCTION public.acct_supplier_settlement_check(p accounting_payableentry, posting_date date)
 RETURNS void
 LANGUAGE plpgsql
AS $function$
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
   AND b.supplier_id=p.supplier_id AND b.receipt_id IS NOT DISTINCT FROM p.receipt_id
   AND (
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
END $function$
"""


def replace(text, old, new):
    assert text.count(old) == 1, old
    return text.replace(old, new)


SERVICE_CREDIT_CHECK = """ IF p.kind='service_credit' THEN
  IF btrim(p.note)='' OR p.service_account_id IS NULL OR NOT EXISTS (
   SELECT 1 FROM public.accounting_account a
   WHERE a.id=p.service_account_id AND a.company_id=p.company_id
     AND a.kind IN ('income','expense') AND a.is_active
     AND NOT EXISTS (SELECT 1 FROM public.accounting_payablesetup s WHERE s.company_id=p.company_id
                     AND a.id=s.payable_account_id)
     AND NOT EXISTS (SELECT 1 FROM public.accounting_receivablesetup r WHERE r.company_id=p.company_id
                     AND a.id=r.receivable_account_id)
     AND NOT EXISTS (SELECT 1 FROM public.accounting_stockvaluationsetup v WHERE v.company_id=p.company_id
                     AND a.id IN (v.inventory_account_id,v.clearing_account_id,v.issue_account_id,v.variance_account_id))
  ) THEN RAISE EXCEPTION 'Invalid service credit reason or account' USING ERRCODE='23514'; END IF;
  IF p.amount>amount_due
  THEN RAISE EXCEPTION 'Service credit exceeds outstanding supplier bill balance' USING ERRCODE='23514'; END IF;
 END IF;
 IF p.kind IN ('refund','apply_credit') AND p.amount> -amount_due"""


def new_settlement_check():
    text = replace(
        OLD_SETTLEMENT_CHECK,
        "WHEN p.kind IN ('credit','payment') THEN p.bill_id END;",
        "WHEN p.kind IN ('credit','payment','service_credit') THEN p.bill_id END;",
    )
    text = replace(
        text,
        "IF p.kind NOT IN ('payment','apply_credit','refund') THEN RETURN; END IF;",
        "IF p.kind NOT IN ('payment','apply_credit','refund','service_credit')\n"
        " THEN RETURN; END IF;",
    )
    text = replace(
        text,
        " IF p.kind IN ('refund','apply_credit') AND p.amount> -amount_due",
        SERVICE_CREDIT_CHECK,
    )
    return replace(
        text,
        "destination := CASE WHEN p.kind='payment' THEN p.bill_id ELSE p.target_bill_id END;",
        "destination := CASE WHEN p.kind IN ('payment','service_credit') THEN p.bill_id\n"
        "                     ELSE p.target_bill_id END;",
    )


JOURNAL_BLOCK = """ IF p.kind='service_credit' THEN
  IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
     OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      WHERE l.journal_id=NEW.id AND l.account_id=p.service_account_id
        AND l.credit=p.amount AND l.debit=0
     ) OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      WHERE l.journal_id=NEW.id AND l.account_id=s.payable_account_id
        AND l.debit=p.amount AND l.credit=0
     )
  THEN RAISE EXCEPTION 'Service credit journal requires its account and payable control' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
 IF p.kind='apply_credit' THEN"""


def new_entry():
    text = replace(
        PREVIOUS.NEW_PAYABLE_ENTRY,
        "NEW.expense_account_id,NEW.bank_account_id)",
        "NEW.expense_account_id,NEW.bank_account_id,NEW.service_account_id)",
    )
    return replace(
        text,
        "source.expense_account_id,source.bank_account_id)",
        "source.expense_account_id,source.bank_account_id,source.service_account_id)",
    )


def new_journal():
    return replace(PREVIOUS.NEW_PAYABLE_JOURNAL, " IF p.kind='apply_credit' THEN", JOURNAL_BLOCK)


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(
        "ALTER TABLE accounting_payableentry ADD CONSTRAINT payable_entry_service_fk "
        "FOREIGN KEY (service_account_id,company_id,tenant_id) "
        "REFERENCES accounting_account(id,company_id,tenant_id)"
    )
    for sql in (new_settlement_check(), new_entry(), new_journal()):
        editor.execute(sql, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in (PREVIOUS.NEW_PAYABLE_JOURNAL, PREVIOUS.NEW_PAYABLE_ENTRY, OLD_SETTLEMENT_CHECK):
        editor.execute(sql, params=None)
    editor.execute("ALTER TABLE accounting_payableentry DROP CONSTRAINT payable_entry_service_fk")


class Migration(migrations.Migration):
    dependencies = [("accounting", "0039_supplier_service_credits")]
    operations = [migrations.RunPython(protect, unprotect)]
