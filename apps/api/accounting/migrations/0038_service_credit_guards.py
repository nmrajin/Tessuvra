"""Customer service credits: a credit note against one invoice with no stock return.

The entry stores the income or expense account it debits. The settlement check, entry, opening
and journal guards are replaced from their current text; downgrade restores the previous ones.
"""

from importlib import import_module

from django.db import migrations

PREVIOUS = import_module("accounting.migrations.0036_settlement_bank_guards")

OLD_SETTLEMENT_CHECK = r"""
CREATE OR REPLACE FUNCTION public.acct_credit_settlement_check(p accounting_receivableentry, posting_date date)
 RETURNS void
 LANGUAGE plpgsql
AS $function$
DECLARE funded_invoice uuid;
BEGIN
 IF p.target_invoice_id IS NOT NULL AND EXISTS (
  SELECT 1 FROM public.accounting_receivableentry e
  JOIN public.accounting_receivableentry target ON target.id=p.target_invoice_id
  JOIN public.accounting_journalentry j ON j.id=e.journal_id
  WHERE (e.fulfillment_id=target.fulfillment_id OR e.id=target.id
         OR e.invoice_id=target.id OR e.target_invoice_id=target.id)
    AND j.entry_date>posting_date
 ) THEN RAISE EXCEPTION 'Credit application dates cannot move backwards' USING ERRCODE='23514'; END IF;
 IF p.reverses_id IS NOT NULL THEN
  IF (p.kind='invoice' OR (p.kind='credit' AND p.opening_id IS NOT NULL)) AND EXISTS (
   SELECT 1 FROM public.accounting_receivableentry e
   JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
   WHERE (e.invoice_id=p.reverses_id OR e.target_invoice_id=p.reverses_id)
    AND e.reverses_id IS NULL
    AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=e.id)
  ) THEN RAISE EXCEPTION 'Reverse customer settlements before reversing their invoice' USING ERRCODE='23514'; END IF;
  funded_invoice := CASE WHEN p.kind='apply_credit' THEN p.target_invoice_id
                         WHEN p.kind IN ('collection','credit') THEN p.invoice_id END;
  IF funded_invoice IS NOT NULL AND EXISTS (
   SELECT 1 FROM public.accounting_receivableentry e
   JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
   WHERE e.invoice_id=funded_invoice AND e.kind IN ('refund','apply_credit') AND e.reverses_id IS NULL
   AND NOT EXISTS (
    SELECT 1 FROM public.accounting_receivableentry r
    JOIN public.accounting_journalentry rj ON rj.id=r.journal_id AND rj.status='posted'
    WHERE r.reverses_id=e.id
   )
  ) AND public.acct_receivable_balance(funded_invoice)+p.amount>0 THEN
   RAISE EXCEPTION 'Reverse refunds or applied credit before reversing its funding' USING ERRCODE='23514';
  END IF;
  RETURN;
 END IF;
 IF p.kind NOT IN ('refund','apply_credit','collection') THEN RETURN; END IF;
 IF NOT EXISTS (
  SELECT 1 FROM public.accounting_receivableentry source
  JOIN public.accounting_journalentry sj ON sj.id=source.journal_id AND sj.status='posted'
  JOIN public.accounting_journalentry j ON j.id=p.journal_id AND j.ledger_id=sj.ledger_id
  WHERE source.id=p.invoice_id AND source.company_id=p.company_id
  AND (source.kind='invoice' OR (source.kind='credit' AND source.opening_id IS NOT NULL
       AND p.kind IN ('refund','apply_credit')))
  AND source.setup_id=p.setup_id AND source.fulfillment_id IS NOT DISTINCT FROM p.fulfillment_id
  AND source.customer_id IS NOT DISTINCT FROM p.customer_id
  AND source.reverses_id IS NULL
  AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=source.id)
 ) THEN RAISE EXCEPTION 'Settlement requires an active customer invoice' USING ERRCODE='23514'; END IF;
 IF p.kind='collection' THEN
  IF p.amount>public.acct_receivable_balance(p.invoice_id) THEN
   RAISE EXCEPTION 'Collection exceeds the invoice balance' USING ERRCODE='23514';
  END IF;
  RETURN;
 END IF;
 IF p.amount> -public.acct_receivable_balance(p.invoice_id) THEN
  RAISE EXCEPTION 'Settlement exceeds available invoice credit' USING ERRCODE='23514';
 END IF;
 IF p.kind='refund' AND EXISTS (
  SELECT 1 FROM public.accounting_receivableentry e
  JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
  WHERE e.id<>p.id AND e.company_id=p.company_id AND e.kind='refund'
    AND e.reference=p.reference AND e.reverses_id IS NULL
    AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=e.id)
 ) THEN RAISE EXCEPTION 'Duplicate customer refund reference' USING ERRCODE='23514'; END IF;
 IF p.kind='apply_credit' THEN
  IF NOT EXISTS (
   SELECT 1 FROM public.accounting_receivableentry target
   JOIN public.accounting_journalentry tj ON tj.id=target.journal_id AND tj.status='posted'
   JOIN public.accounting_journalentry j ON j.id=p.journal_id AND j.ledger_id=tj.ledger_id
   JOIN public.accounting_receivableentry funding ON funding.id=p.invoice_id
   WHERE public.acct_receivable_customer(target)=public.acct_receivable_customer(funding)
   AND target.id=p.target_invoice_id AND target.id<>p.invoice_id AND target.kind='invoice'
   AND target.reverses_id IS NULL AND target.company_id=p.company_id AND target.setup_id=p.setup_id
   AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=target.id)
  ) THEN RAISE EXCEPTION 'Credit target must be an active invoice for the same customer' USING ERRCODE='23514'; END IF;
  IF p.amount>public.acct_receivable_balance(p.target_invoice_id) THEN
   RAISE EXCEPTION 'Settlement exceeds destination invoice balance' USING ERRCODE='23514';
  END IF;
 END IF;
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
                     AND a.id IN (s.payable_account_id,s.service_account_id,s.variance_account_id))
     AND NOT EXISTS (SELECT 1 FROM public.accounting_receivablesetup r WHERE r.company_id=p.company_id
                     AND a.id=r.receivable_account_id)
     AND NOT EXISTS (SELECT 1 FROM public.accounting_stockvaluationsetup v WHERE v.company_id=p.company_id
                     AND a.id IN (v.inventory_account_id,v.clearing_account_id,v.issue_account_id,v.variance_account_id))
  ) THEN RAISE EXCEPTION 'Invalid service credit reason or account' USING ERRCODE='23514'; END IF;
  IF p.amount>public.acct_receivable_balance(p.invoice_id) THEN
   RAISE EXCEPTION 'Service credit exceeds the invoice balance' USING ERRCODE='23514';
  END IF;
  RETURN;
 END IF;
 IF p.kind='collection' THEN"""


def new_settlement_check():
    text = replace(
        OLD_SETTLEMENT_CHECK,
        "WHEN p.kind IN ('collection','credit') THEN p.invoice_id END;",
        "WHEN p.kind IN ('collection','credit','service_credit') THEN p.invoice_id END;",
    )
    text = replace(
        text,
        "IF p.kind NOT IN ('refund','apply_credit','collection') THEN RETURN; END IF;",
        "IF p.kind NOT IN ('refund','apply_credit','collection','service_credit')\n"
        " THEN RETURN; END IF;",
    )
    return replace(text, " IF p.kind='collection' THEN", SERVICE_CREDIT_CHECK)


def new_entry():
    text = replace(
        PREVIOUS.NEW_RECEIVABLE_ENTRY,
        "NEW.target_invoice_id,NEW.bank_account_id)",
        "NEW.target_invoice_id,NEW.bank_account_id,NEW.service_account_id)",
    )
    return replace(
        text,
        "source.target_invoice_id,source.bank_account_id)",
        "source.target_invoice_id,source.bank_account_id,source.service_account_id)",
    )


def new_opening():
    text = replace(
        PREVIOUS.NEW_RECEIVABLE_OPENING,
        "n.target_invoice_id,n.bank_account_id)",
        "n.target_invoice_id,n.bank_account_id,n.service_account_id)",
    )
    return replace(
        text,
        "source.target_invoice_id,source.bank_account_id)",
        "source.target_invoice_id,source.bank_account_id,source.service_account_id)",
    )


def new_journal():
    return replace(
        PREVIOUS.NEW_RECEIVABLE_JOURNAL,
        "WHEN p.kind='credit' THEN s.revenue_account_id ELSE cash_account END;",
        "WHEN p.kind='credit' THEN s.revenue_account_id\n"
        "                    WHEN p.kind='service_credit' THEN p.service_account_id\n"
        "                    ELSE cash_account END;",
    )


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(
        "ALTER TABLE accounting_receivableentry ADD CONSTRAINT receivable_entry_service_fk "
        "FOREIGN KEY (service_account_id,company_id,tenant_id) "
        "REFERENCES accounting_account(id,company_id,tenant_id)"
    )
    for sql in (new_settlement_check(), new_entry(), new_opening(), new_journal()):
        editor.execute(sql, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in (
        PREVIOUS.NEW_RECEIVABLE_JOURNAL,
        PREVIOUS.NEW_RECEIVABLE_OPENING,
        PREVIOUS.NEW_RECEIVABLE_ENTRY,
        OLD_SETTLEMENT_CHECK,
    ):
        editor.execute(sql, params=None)
    editor.execute(
        "ALTER TABLE accounting_receivableentry DROP CONSTRAINT receivable_entry_service_fk"
    )


class Migration(migrations.Migration):
    dependencies = [("accounting", "0037_service_credits")]
    operations = [migrations.RunPython(protect, unprotect)]
