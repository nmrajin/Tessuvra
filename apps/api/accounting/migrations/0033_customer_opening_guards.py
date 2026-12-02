from django.db import migrations

OPENING_ENTRY = """
CREATE FUNCTION public.acct_receivable_customer(e public.accounting_receivableentry)
RETURNS uuid LANGUAGE sql STABLE AS $$
 SELECT coalesce(e.customer_id,(
  SELECT o.customer_id FROM public.sales_salesfulfillment f
  JOIN public.sales_salesorder o ON o.id=f.order_id WHERE f.id=e.fulfillment_id
 ))
$$;

CREATE FUNCTION public.acct_receivable_opening_entry(
 n public.accounting_receivableentry, j public.accounting_journalentry, places integer
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE source public.accounting_receivableentry%ROWTYPE; refs uuid[];
BEGIN
 IF j.status<>'draft' OR j.origin<>'receivable' OR j.company_id<>n.company_id
    OR j.created_by_id<>n.created_by_id OR j.reference<>n.reference OR j.independent_posting
    OR n.amount::text='NaN' OR n.amount<>round(n.amount,places) OR btrim(n.reference)=''
    OR n.customer_id IS NULL OR NOT EXISTS (
     SELECT 1 FROM public.accounting_ledgersetup l
     JOIN public.foundation_company c ON c.id=n.company_id AND c.currency=l.currency
     WHERE l.id=j.ledger_id
    ) THEN RAISE EXCEPTION 'Invalid customer journal, amount or customer' USING ERRCODE='23514'; END IF;
 refs := ARRAY[n.invoice_id,n.target_invoice_id,
               CASE WHEN n.kind IN ('invoice','credit') THEN n.reverses_id END];
 IF EXISTS (
   SELECT 1 FROM public.accounting_receivableentry e
   JOIN public.accounting_journalentry x ON x.id=e.journal_id AND x.status='posted'
   WHERE e.company_id=n.company_id AND x.entry_date>j.entry_date
   AND (e.id=ANY(refs) OR e.invoice_id=ANY(refs) OR e.target_invoice_id=ANY(refs)
        OR e.reverses_id=ANY(refs))
 ) THEN RAISE EXCEPTION 'Customer posting dates cannot move backwards for these documents' USING ERRCODE='23514'; END IF;
 IF n.reverses_id IS NOT NULL THEN
  SELECT * INTO STRICT source FROM public.accounting_receivableentry WHERE id=n.reverses_id;
  IF source.reverses_id IS NOT NULL OR j.reverses_id IS DISTINCT FROM source.journal_id
     OR (n.kind,n.setup_id,n.fulfillment_id,n.opening_id,n.customer_id,n.customer_name,
         n.document_date,n.invoice_id,n.amount,n.reference,n.due_date,n.stock_return_id,
         n.target_invoice_id)
        IS DISTINCT FROM
        (source.kind,source.setup_id,source.fulfillment_id,source.opening_id,source.customer_id,
         source.customer_name,source.document_date,source.invoice_id,source.amount,
         source.reference,source.due_date,source.stock_return_id,source.target_invoice_id)
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry p
        WHERE (p.invoice_id=source.id OR p.target_invoice_id=source.id) AND p.reverses_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id))
  THEN RAISE EXCEPTION 'Invalid customer reversal or dependent settlements' USING ERRCODE='23514'; END IF;
  PERFORM public.acct_credit_settlement_check(n,j.entry_date);
  RETURN;
 END IF;
 IF j.reverses_id IS NOT NULL THEN
  RAISE EXCEPTION 'Invalid customer journal, amount or customer' USING ERRCODE='23514';
 END IF;
 IF n.kind IN ('invoice','credit') THEN
  IF n.document_date IS NULL OR n.document_date>j.entry_date
     OR (n.kind='invoice' AND n.due_date IS NULL)
     OR EXISTS (
      SELECT 1 FROM public.accounting_receivableentry e
      WHERE e.opening_id=n.opening_id AND e.kind=n.kind AND e.reference=n.reference
        AND e.reverses_id IS NULL
     ) OR NOT EXISTS (
      SELECT 1 FROM public.accounting_receivableopening b
      JOIN public.masters_partner mp ON mp.id=n.customer_id AND mp.company_id=n.company_id
      WHERE b.id=n.opening_id AND b.company_id=n.company_id AND b.setup_id=n.setup_id
        AND b.created_by_id=n.created_by_id AND b.entry_date=j.entry_date
        AND mp.is_active AND mp.is_customer AND mp.name=n.customer_name
        AND (SELECT count(*) FROM public.accounting_receivableentry e
             WHERE e.opening_id=b.id AND e.kind=n.kind AND e.reverses_id IS NULL)
            <CASE WHEN n.kind='invoice' THEN b.invoice_count ELSE b.credit_count END
     ) THEN RAISE EXCEPTION 'Invalid or completed customer opening batch' USING ERRCODE='23514'; END IF;
  RETURN;
 END IF;
 IF n.kind IN ('collection','refund') AND EXISTS (
    SELECT 1 FROM public.accounting_receivableentry p
    WHERE p.company_id=n.company_id AND p.kind=n.kind AND p.reverses_id IS NULL
      AND p.reference=n.reference
      AND (n.allocation_token IS NULL OR p.allocation_token IS DISTINCT FROM n.allocation_token)
      AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)
 ) THEN RAISE EXCEPTION 'Duplicate customer invoice or collection reference' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_credit_settlement_check(n,j.entry_date);
END $$;
"""

OPENING_TABLE = """
CREATE FUNCTION public.acct_receivable_opening_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE places integer; control uuid;
BEGIN
 IF TG_OP<>'INSERT' THEN
  RAISE EXCEPTION 'Customer opening batches are immutable' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT s.receivable_account_id,l.decimal_places INTO control,places
 FROM public.accounting_receivablesetup s
 JOIN public.accounting_ledgersetup l ON l.company_id=s.company_id
 JOIN public.foundation_company c ON c.id=s.company_id AND c.currency=l.currency
 WHERE s.id=NEW.setup_id AND s.company_id=NEW.company_id
   AND NEW.entry_date<=(CURRENT_TIMESTAMP AT TIME ZONE c.timezone)::date;
 IF NOT FOUND OR NEW.control_total::text='NaN'
   OR NEW.control_total<>round(NEW.control_total,places)
   OR NOT EXISTS (
    SELECT 1 FROM public.accounting_account a
    WHERE a.id=NEW.offset_account_id AND a.company_id=NEW.company_id
      AND a.kind='equity' AND a.is_active
   ) OR NOT EXISTS (
    SELECT 1 FROM public.accounting_accountingperiod p
    WHERE p.company_id=NEW.company_id AND NOT p.is_closed
      AND NEW.entry_date BETWEEN p.starts_on AND p.ends_on
   ) THEN RAISE EXCEPTION 'Invalid customer opening date, total or equity offset' USING ERRCODE='23514'; END IF;
 IF EXISTS (
   SELECT 1 FROM public.accounting_receivableentry p WHERE p.company_id=NEW.company_id
  ) OR EXISTS (
   SELECT 1 FROM public.accounting_journalline l
   JOIN public.accounting_journalentry j ON j.id=l.journal_id AND j.status='posted'
   WHERE l.company_id=NEW.company_id AND l.account_id=control
  ) THEN RAISE EXCEPTION 'Customer opening requires a fresh receivable control account' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_receivable_opening_commit_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE previous text := current_setting('tessuvra.tenant_id',true);
BEGIN
 PERFORM set_config('tessuvra.tenant_id',NEW.tenant_id::text,true);
 IF (
   SELECT count(*) FILTER (WHERE p.kind='invoice')<>NEW.invoice_count
     OR count(*) FILTER (WHERE p.kind='credit')<>NEW.credit_count
     OR coalesce(sum(CASE WHEN p.kind='credit' THEN -p.amount ELSE p.amount END),0)
        <>NEW.control_total
   FROM public.accounting_receivableentry p
   JOIN public.accounting_journalentry j ON j.id=p.journal_id AND j.status='posted'
   WHERE p.opening_id=NEW.id AND p.reverses_id IS NULL
  ) THEN RAISE EXCEPTION 'Posted documents must match the customer opening batch totals' USING ERRCODE='23514'; END IF;
 PERFORM set_config('tessuvra.tenant_id',coalesce(previous,''),true);
 RETURN NEW;
END $$;

CREATE TRIGGER acct_receivable_opening BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_receivableopening
FOR EACH ROW EXECUTE FUNCTION public.acct_receivable_opening_fn();
CREATE CONSTRAINT TRIGGER acct_receivable_opening_commit AFTER INSERT ON public.accounting_receivableopening
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.acct_receivable_opening_commit_fn();
"""

ENTRY = "public.acct_receivable_entry_fn()"
JOURNAL = "public.acct_receivable_journal_fn()"
CHECK = "public.acct_credit_settlement_check(public.accounting_receivableentry,date)"
BALANCE = "public.acct_receivable_balance(uuid)"

PATCHES = {
    ENTRY: [
        (
            " SELECT (f.created_at AT TIME ZONE c.timezone)::date,o.currency INTO fulfilled_on,source_currency\n",
            " IF NEW.fulfillment_id IS NULL THEN\n"
            "  PERFORM public.acct_receivable_opening_entry(NEW,j,places);\n"
            "  RETURN NEW;\n"
            " END IF;\n"
            " SELECT (f.created_at AT TIME ZONE c.timezone)::date,o.currency INTO fulfilled_on,source_currency\n",
        )
    ],
    JOURNAL: [
        (
            " SELECT * INTO STRICT s FROM public.accounting_receivablesetup WHERE id=p.setup_id;\n",
            " SELECT * INTO STRICT s FROM public.accounting_receivablesetup WHERE id=p.setup_id;\n"
            " IF p.opening_id IS NOT NULL THEN\n"
            "  s.revenue_account_id := (SELECT offset_account_id\n"
            "   FROM public.accounting_receivableopening WHERE id=p.opening_id);\n"
            " END IF;\n",
        )
    ],
    BALANCE: [
        (
            " SELECT b.amount-coalesce((",
            " SELECT (CASE WHEN b.kind='credit' THEN -b.amount ELSE b.amount END)-coalesce((",
        )
    ],
    CHECK: [
        (
            "  WHERE (e.fulfillment_id=target.fulfillment_id OR e.target_invoice_id=target.id)\n",
            "  WHERE (e.fulfillment_id=target.fulfillment_id OR e.id=target.id\n"
            "         OR e.invoice_id=target.id OR e.target_invoice_id=target.id)\n",
        ),
        (
            "  IF p.kind='invoice' AND EXISTS (",
            "  IF (p.kind='invoice' OR (p.kind='credit' AND p.opening_id IS NOT NULL)) AND EXISTS (",
        ),
        (
            "  WHERE source.id=p.invoice_id AND source.kind='invoice' AND source.company_id=p.company_id\n"
            "  AND source.setup_id=p.setup_id AND source.fulfillment_id=p.fulfillment_id\n",
            "  WHERE source.id=p.invoice_id AND source.company_id=p.company_id\n"
            "  AND (source.kind='invoice' OR (source.kind='credit' AND source.opening_id IS NOT NULL\n"
            "       AND p.kind IN ('refund','apply_credit')))\n"
            "  AND source.setup_id=p.setup_id AND source.fulfillment_id IS NOT DISTINCT FROM p.fulfillment_id\n"
            "  AND source.customer_id IS NOT DISTINCT FROM p.customer_id\n",
        ),
        (
            "   JOIN public.sales_salesfulfillment tf ON tf.id=target.fulfillment_id\n"
            "   JOIN public.sales_salesorder tord ON tord.id=tf.order_id\n"
            "   JOIN public.sales_salesfulfillment sf ON sf.id=p.fulfillment_id\n"
            "   JOIN public.sales_salesorder sord ON sord.id=sf.order_id AND sord.customer_id=tord.customer_id\n"
            "   WHERE target.id=p.target_invoice_id",
            "   JOIN public.accounting_receivableentry funding ON funding.id=p.invoice_id\n"
            "   WHERE public.acct_receivable_customer(target)=public.acct_receivable_customer(funding)\n"
            "   AND target.id=p.target_invoice_id",
        ),
    ],
}

RELATIONS = """
ALTER TABLE accounting_receivableopening ENABLE ROW LEVEL SECURITY;
ALTER TABLE accounting_receivableopening FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON accounting_receivableopening
 USING (tenant_id=NULLIF(current_setting('tessuvra.tenant_id',true),'')::uuid)
 WITH CHECK (tenant_id=NULLIF(current_setting('tessuvra.tenant_id',true),'')::uuid);
ALTER TABLE accounting_receivableopening
 ADD CONSTRAINT receivable_opening_company_fk FOREIGN KEY (company_id,tenant_id)
  REFERENCES foundation_company(id,tenant_id),
 ADD CONSTRAINT receivable_opening_setup_fk FOREIGN KEY (setup_id,company_id,tenant_id)
  REFERENCES accounting_receivablesetup(id,company_id,tenant_id),
 ADD CONSTRAINT receivable_opening_equity_fk FOREIGN KEY (offset_account_id,company_id,tenant_id)
  REFERENCES accounting_account(id,company_id,tenant_id),
 ADD CONSTRAINT receivable_opening_actor_fk FOREIGN KEY (tenant_id,created_by_id)
  REFERENCES foundation_tenantmembership(tenant_id,user_id);
ALTER TABLE accounting_receivableentry
 ADD CONSTRAINT receivable_entry_opening_fk FOREIGN KEY (opening_id,company_id,tenant_id)
  REFERENCES accounting_receivableopening(id,company_id,tenant_id),
 ADD CONSTRAINT receivable_entry_customer_fk FOREIGN KEY (customer_id,company_id,tenant_id)
  REFERENCES masters_partner(id,company_id,tenant_id);
"""

DROP_RELATIONS = """
ALTER TABLE accounting_receivableentry DROP CONSTRAINT receivable_entry_customer_fk,
 DROP CONSTRAINT receivable_entry_opening_fk;
ALTER TABLE accounting_receivableopening DROP CONSTRAINT receivable_opening_actor_fk,
 DROP CONSTRAINT receivable_opening_equity_fk, DROP CONSTRAINT receivable_opening_setup_fk,
 DROP CONSTRAINT receivable_opening_company_fk;
DROP POLICY tenant_isolation ON accounting_receivableopening;
ALTER TABLE accounting_receivableopening NO FORCE ROW LEVEL SECURITY;
ALTER TABLE accounting_receivableopening DISABLE ROW LEVEL SECURITY;
"""

DROP_TRIGGERS = """
DROP TRIGGER acct_receivable_opening_commit ON accounting_receivableopening;
DROP TRIGGER acct_receivable_opening ON accounting_receivableopening;
DROP FUNCTION public.acct_receivable_opening_commit_fn();
DROP FUNCTION public.acct_receivable_opening_fn();
"""

DROP_ENTRY = """
DROP FUNCTION public.acct_receivable_opening_entry(
 public.accounting_receivableentry,public.accounting_journalentry,integer);
DROP FUNCTION public.acct_receivable_customer(public.accounting_receivableentry);
"""


def patch(editor, backwards):
    with editor.connection.cursor() as cursor:
        for signature, pairs in PATCHES.items():
            cursor.execute("SELECT pg_get_functiondef(%s::regprocedure)", [signature])
            sql = cursor.fetchone()[0]
            for old, new in pairs:
                old, new = (new, old) if backwards else (old, new)
                assert sql.count(old) == 1, old
                sql = sql.replace(old, new, 1)
            cursor.execute(sql)


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(RELATIONS, params=None)
    editor.execute(OPENING_ENTRY, params=None)
    patch(editor, False)
    editor.execute(OPENING_TABLE, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(DROP_TRIGGERS, params=None)
    patch(editor, True)
    editor.execute(DROP_ENTRY, params=None)
    editor.execute(DROP_RELATIONS, params=None)


class Migration(migrations.Migration):
    dependencies = [("accounting", "0032_customer_opening_balances")]
    operations = [migrations.RunPython(protect, unprotect)]
