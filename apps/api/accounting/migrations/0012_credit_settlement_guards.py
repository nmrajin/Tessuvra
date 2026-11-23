from importlib import import_module

from django.db import migrations

RETURNS = import_module("accounting.migrations.0010_customer_return_guards")

BALANCE = """
CREATE FUNCTION public.acct_receivable_balance(invoice uuid) RETURNS numeric LANGUAGE sql STABLE AS $$
 SELECT b.amount-coalesce((
  SELECT sum(
   (CASE WHEN p.reverses_id IS NULL THEN p.amount ELSE -p.amount END) *
   (CASE WHEN p.invoice_id=b.id AND p.kind IN ('refund','apply_credit') THEN -1 ELSE 1 END)
  )
  FROM public.accounting_receivableentry p
  JOIN public.accounting_journalentry j ON j.id=p.journal_id AND j.status='posted'
  WHERE p.invoice_id=b.id OR p.target_invoice_id=b.id
 ),0)
 FROM public.accounting_receivableentry b WHERE b.id=invoice
$$;
"""

CREDIT_CHECK = """
CREATE FUNCTION public.acct_credit_settlement_check(
  p public.accounting_receivableentry, posting_date date
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE funded_invoice uuid;
BEGIN
 IF p.target_invoice_id IS NOT NULL AND EXISTS (
  SELECT 1 FROM public.accounting_receivableentry e
  JOIN public.accounting_receivableentry target ON target.id=p.target_invoice_id
  JOIN public.accounting_journalentry j ON j.id=e.journal_id
  WHERE (e.fulfillment_id=target.fulfillment_id OR e.target_invoice_id=target.id)
    AND j.entry_date>posting_date
 ) THEN RAISE EXCEPTION 'Credit application dates cannot move backwards' USING ERRCODE='23514'; END IF;
 IF p.reverses_id IS NOT NULL THEN
  IF p.kind='invoice' AND EXISTS (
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
  WHERE source.id=p.invoice_id AND source.kind='invoice' AND source.company_id=p.company_id
  AND source.setup_id=p.setup_id AND source.fulfillment_id=p.fulfillment_id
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
   JOIN public.sales_salesfulfillment tf ON tf.id=target.fulfillment_id
   JOIN public.sales_salesorder tord ON tord.id=tf.order_id
   JOIN public.sales_salesfulfillment sf ON sf.id=p.fulfillment_id
   JOIN public.sales_salesorder sord ON sord.id=sf.order_id AND sord.customer_id=tord.customer_id
   WHERE target.id=p.target_invoice_id AND target.id<>p.invoice_id AND target.kind='invoice'
   AND target.reverses_id IS NULL AND target.company_id=p.company_id AND target.setup_id=p.setup_id
   AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=target.id)
  ) THEN RAISE EXCEPTION 'Credit target must be an active invoice for the same customer' USING ERRCODE='23514'; END IF;
  IF p.amount>public.acct_receivable_balance(p.target_invoice_id) THEN
   RAISE EXCEPTION 'Settlement exceeds destination invoice balance' USING ERRCODE='23514';
  END IF;
 END IF;
END $$;
"""

POSTING_CHECK = """
 PERFORM public.acct_company_lock(NEW.company_id);
 PERFORM public.acct_credit_settlement_check(p,NEW.entry_date);
 IF p.reverses_id IS NOT NULL THEN RETURN NEW; END IF;
"""

ACCOUNT_MAPPING = """
 debit_account=CASE WHEN p.kind IN ('invoice','refund','apply_credit') THEN s.receivable_account_id
                    WHEN p.kind='credit' THEN s.revenue_account_id ELSE s.bank_account_id END;
 credit_account=CASE WHEN p.kind='invoice' THEN s.revenue_account_id
                     WHEN p.kind='refund' THEN s.bank_account_id ELSE s.receivable_account_id END;"""


def guards(updated):
    _, _, entry, journal = RETURNS.functions(True)
    if not updated:
        return entry, journal
    replace = RETURNS.replace_once
    entry = replace(
        entry,
        "WHERE p.fulfillment_id=NEW.fulfillment_id AND x.entry_date>j.entry_date",
        """LEFT JOIN public.accounting_receivableentry dest ON dest.id=p.target_invoice_id
        WHERE (p.fulfillment_id=NEW.fulfillment_id OR dest.fulfillment_id=NEW.fulfillment_id)
          AND x.entry_date>j.entry_date""",
    )
    for subject in ("NEW", "source"):
        entry = replace(
            entry,
            f"{subject}.due_date,{subject}.stock_return_id)",
            f"{subject}.due_date,{subject}.stock_return_id,{subject}.target_invoice_id)",
        )
    entry = replace(
        entry,
        "WHERE p.invoice_id=source.id AND p.reverses_id IS NULL",
        "WHERE (p.invoice_id=source.id OR p.target_invoice_id=source.id) AND p.reverses_id IS NULL",
    )
    entry = replace(
        entry,
        """  RETURN NEW;
 END IF;
 IF j.reverses_id""",
        """  PERFORM public.acct_credit_settlement_check(NEW,j.entry_date);
  RETURN NEW;
 END IF;
 IF j.reverses_id""",
    )
    entry = replace(
        entry,
        "(NEW.kind='collection' AND p.reference=NEW.reference)",
        "(NEW.kind IN ('collection','refund') AND p.reference=NEW.reference)",
    )
    start = entry.index("  SELECT source.amount-COALESCE")
    end = entry.index("\n END IF;", start)
    entry = (
        entry[:start]
        + "  PERFORM public.acct_credit_settlement_check(NEW,j.entry_date);"
        + entry[end:]
    )
    journal = replace(
        journal,
        " IF p.reverses_id IS NOT NULL THEN RETURN NEW; END IF;",
        POSTING_CHECK,
    )
    start = journal.index(" debit_account=CASE")
    end = journal.index("\n IF (SELECT count", start)
    journal = journal[:start] + ACCOUNT_MAPPING + journal[end:]
    return entry, journal


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute("""
        ALTER TABLE accounting_receivableentry ADD CONSTRAINT receivable_credit_target_scope_fk
        FOREIGN KEY (target_invoice_id,company_id,tenant_id)
        REFERENCES accounting_receivableentry(id,company_id,tenant_id)
    """)
    editor.execute(BALANCE, params=None)
    editor.execute(CREDIT_CHECK, params=None)
    for sql in guards(True):
        editor.execute(sql, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in guards(False):
        editor.execute(sql, params=None)
    editor.execute("""
        DROP FUNCTION public.acct_credit_settlement_check(public.accounting_receivableentry,date);
        DROP FUNCTION public.acct_receivable_balance(uuid);
        ALTER TABLE accounting_receivableentry DROP CONSTRAINT receivable_credit_target_scope_fk
    """)


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0011_customer_credit_settlement"),
        ("purchasing", "0013_customer_credit_settlement"),
    ]
    operations = [migrations.RunPython(protect, unprotect)]
