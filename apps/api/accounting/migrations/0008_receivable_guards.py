from django.db import migrations

TABLES = ("accounting_receivablesetup", "accounting_receivableentry")
SETUP, ENTRY = TABLES
RELATIONS = (
    [
        (table, "co", "(company_id,tenant_id)", "foundation_company(id,tenant_id)")
        for table in TABLES
    ]
    + [
        (
            table,
            "actor",
            "(tenant_id,created_by_id)",
            "foundation_tenantmembership(tenant_id,user_id)",
        )
        for table in TABLES
    ]
    + [
        (table, field, f"({field}_id,company_id,tenant_id)", target + "(id,company_id,tenant_id)")
        for table, field, target in [
            *(
                (SETUP, field, "accounting_account")
                for field in ("receivable_account", "revenue_account", "bank_account")
            ),
            (ENTRY, "setup", SETUP),
            (ENTRY, "journal", "accounting_journalentry"),
            (ENTRY, "fulfillment", "sales_salesfulfillment"),
            (ENTRY, "invoice", ENTRY),
            (ENTRY, "reverses", ENTRY),
        ]
    ]
)

SQL = """
CREATE FUNCTION public.acct_receivable_setup_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP<>'INSERT' THEN
  RAISE EXCEPTION 'Customer account mappings are fixed' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF (SELECT count(*) FROM public.accounting_account WHERE company_id=NEW.company_id AND is_active
     AND ((kind='asset' AND id IN (NEW.receivable_account_id,NEW.bank_account_id))
          OR (kind='income' AND id=NEW.revenue_account_id)))<>3
    OR EXISTS (SELECT 1 FROM public.accounting_stockvaluationsetup WHERE company_id=NEW.company_id
               AND inventory_account_id IN (NEW.receivable_account_id,NEW.bank_account_id))
    OR EXISTS (SELECT 1 FROM public.accounting_payablesetup WHERE company_id=NEW.company_id
               AND bank_account_id=NEW.receivable_account_id) THEN
  RAISE EXCEPTION 'Invalid customer account mappings' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_receivable_entry_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE j public.accounting_journalentry%ROWTYPE;
 source public.accounting_receivableentry%ROWTYPE;
 places integer; currency text; fulfilled_on date; source_currency text; open_balance numeric;
BEGIN
 IF TG_OP<>'INSERT' THEN
  RAISE EXCEPTION 'Customer accounting records are immutable' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT * INTO STRICT j FROM public.accounting_journalentry WHERE id=NEW.journal_id;
 SELECT l.decimal_places,l.currency INTO places,currency
 FROM public.accounting_ledgersetup l WHERE l.id=j.ledger_id;
 SELECT (f.created_at AT TIME ZONE c.timezone)::date,o.currency INTO fulfilled_on,source_currency
 FROM public.sales_salesfulfillment f
 JOIN public.sales_salesorder o ON o.id=f.order_id
 JOIN public.foundation_company c ON c.id=f.company_id
 WHERE f.id=NEW.fulfillment_id AND f.company_id=NEW.company_id AND f.status='posted';
 IF j.status<>'draft' OR j.origin<>'receivable' OR j.company_id<>NEW.company_id
    OR j.created_by_id<>NEW.created_by_id OR j.reference<>NEW.reference OR j.independent_posting
    OR NEW.amount::text='NaN' OR NEW.amount<>round(NEW.amount,places)
    OR fulfilled_on IS NULL OR j.entry_date<fulfilled_on OR currency IS DISTINCT FROM source_currency
    OR EXISTS (
        SELECT 1 FROM public.accounting_receivableentry p
        JOIN public.accounting_journalentry x ON x.id=p.journal_id
        WHERE p.fulfillment_id=NEW.fulfillment_id AND x.entry_date>j.entry_date
    ) THEN
  RAISE EXCEPTION 'Invalid customer journal, amount or fulfillment' USING ERRCODE='23514';
 END IF;
 IF NEW.reverses_id IS NOT NULL THEN
  SELECT * INTO STRICT source FROM public.accounting_receivableentry WHERE id=NEW.reverses_id;
  IF source.reverses_id IS NOT NULL OR j.reverses_id IS DISTINCT FROM source.journal_id
     OR (NEW.kind,NEW.setup_id,NEW.fulfillment_id,NEW.invoice_id,NEW.amount,NEW.reference,NEW.due_date)
        IS DISTINCT FROM
        (source.kind,source.setup_id,source.fulfillment_id,source.invoice_id,source.amount,source.reference,source.due_date)
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry p
        WHERE p.invoice_id=source.id AND p.reverses_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)) THEN
   RAISE EXCEPTION 'Invalid customer reversal or dependent collections' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF j.reverses_id IS NOT NULL OR btrim(NEW.reference)='' OR EXISTS (
    SELECT 1 FROM public.accounting_receivableentry p
    WHERE p.company_id=NEW.company_id AND p.kind=NEW.kind AND p.reverses_id IS NULL
      AND ((NEW.kind='invoice' AND p.fulfillment_id=NEW.fulfillment_id)
           OR (NEW.kind='collection' AND p.reference=NEW.reference))
      AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)
 ) THEN RAISE EXCEPTION 'Duplicate customer invoice or collection reference' USING ERRCODE='23514'; END IF;
 IF NEW.kind='invoice' THEN
  IF NEW.due_date<j.entry_date OR NEW.amount IS DISTINCT FROM (
    SELECT sum(round(l.quantity*ol.unit_price,places))
    FROM public.sales_salesfulfillmentline l JOIN public.sales_salesorderline ol ON ol.id=l.order_line_id
    WHERE l.fulfillment_id=NEW.fulfillment_id
  ) THEN RAISE EXCEPTION 'Invoice does not match fulfilled quantities and prices' USING ERRCODE='23514'; END IF;
 ELSE
  SELECT * INTO STRICT source FROM public.accounting_receivableentry WHERE id=NEW.invoice_id;
  IF source.kind<>'invoice' OR source.reverses_id IS NOT NULL OR source.fulfillment_id<>NEW.fulfillment_id
     OR source.setup_id<>NEW.setup_id
     OR NOT EXISTS (SELECT 1 FROM public.accounting_journalentry WHERE id=source.journal_id AND status='posted')
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry WHERE reverses_id=source.id) THEN
   RAISE EXCEPTION 'Collection requires an active customer invoice' USING ERRCODE='23514';
  END IF;
  SELECT source.amount-COALESCE(sum(CASE WHEN reverses_id IS NULL THEN amount ELSE -amount END),0)
  INTO open_balance FROM public.accounting_receivableentry WHERE invoice_id=source.id;
  IF NEW.amount>open_balance THEN
   RAISE EXCEPTION 'Collection exceeds the invoice balance' USING ERRCODE='23514';
  END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_receivable_journal_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p public.accounting_receivableentry%ROWTYPE; s public.accounting_receivablesetup%ROWTYPE;
 debit_account uuid; credit_account uuid;
BEGIN
 IF NEW.origin<>'receivable' THEN RETURN NEW; END IF;
 IF TG_OP='INSERT' THEN
  IF NEW.independent_posting OR NEW.status<>'draft' THEN
   RAISE EXCEPTION 'Invalid customer source journal' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF OLD.status='draft' AND (
    NEW.status='cancelled' OR (NEW.entry_date,NEW.period_id,NEW.reference)
    IS DISTINCT FROM (OLD.entry_date,OLD.period_id,OLD.reference)
 ) THEN RAISE EXCEPTION 'Correct customer accounting through its source document' USING ERRCODE='23514'; END IF;
 IF NEW.status<>'posted' OR OLD.status='posted' THEN RETURN NEW; END IF;
 SELECT * INTO p FROM public.accounting_receivableentry WHERE journal_id=NEW.id AND company_id=NEW.company_id;
 IF NOT FOUND OR NEW.posted_by_id<>p.created_by_id THEN
  RAISE EXCEPTION 'Customer journal requires its source document' USING ERRCODE='23514';
 END IF;
 IF p.reverses_id IS NOT NULL THEN RETURN NEW; END IF;
 SELECT * INTO STRICT s FROM public.accounting_receivablesetup WHERE id=p.setup_id;
 debit_account=CASE WHEN p.kind='invoice' THEN s.receivable_account_id ELSE s.bank_account_id END;
 credit_account=CASE WHEN p.kind='invoice' THEN s.revenue_account_id ELSE s.receivable_account_id END;
 IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
    OR NOT EXISTS (SELECT 1 FROM public.accounting_journalline
                   WHERE journal_id=NEW.id AND account_id=debit_account AND debit=p.amount AND credit=0)
    OR NOT EXISTS (SELECT 1 FROM public.accounting_journalline
                   WHERE journal_id=NEW.id AND account_id=credit_account AND credit=p.amount AND debit=0) THEN
  RAISE EXCEPTION 'Customer journal does not match its source' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_receivable_account_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NOT NEW.is_active AND EXISTS (SELECT 1 FROM public.accounting_receivablesetup
     WHERE NEW.id IN (receivable_account_id,revenue_account_id,bank_account_id)) THEN
  RAISE EXCEPTION 'Customer posting accounts must remain active' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_receivable_other_setup_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM public.acct_company_lock(NEW.company_id);
 IF TG_TABLE_NAME='accounting_stockvaluationsetup' THEN
  IF EXISTS (SELECT 1 FROM public.accounting_receivablesetup WHERE company_id=NEW.company_id
             AND NEW.inventory_account_id IN (receivable_account_id,bank_account_id)) THEN
   RAISE EXCEPTION 'Inventory and customer control accounts must differ' USING ERRCODE='23514';
  END IF;
 ELSIF EXISTS (SELECT 1 FROM public.accounting_receivablesetup WHERE company_id=NEW.company_id
               AND receivable_account_id=NEW.bank_account_id) THEN
  RAISE EXCEPTION 'Receivables and settlement cash must differ' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_receivable_fulfillment_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM public.acct_company_lock(NEW.company_id);
 IF EXISTS (SELECT 1 FROM public.accounting_receivableentry p
    WHERE p.fulfillment_id=OLD.id AND p.kind='invoice' AND p.reverses_id IS NULL
    AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)) THEN
  RAISE EXCEPTION 'Reverse the customer invoice before reversing fulfillment' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE TRIGGER acct_receivable_setup BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_receivablesetup
FOR EACH ROW EXECUTE FUNCTION public.acct_receivable_setup_fn();
CREATE TRIGGER acct_receivable_entry BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_receivableentry
FOR EACH ROW EXECUTE FUNCTION public.acct_receivable_entry_fn();
CREATE TRIGGER acct_receivable_journal BEFORE INSERT OR UPDATE ON public.accounting_journalentry
FOR EACH ROW EXECUTE FUNCTION public.acct_receivable_journal_fn();
CREATE TRIGGER acct_receivable_account BEFORE UPDATE OF is_active ON public.accounting_account
FOR EACH ROW EXECUTE FUNCTION public.acct_receivable_account_fn();
CREATE TRIGGER acct_receivable_stock_setup BEFORE INSERT ON public.accounting_stockvaluationsetup
FOR EACH ROW EXECUTE FUNCTION public.acct_receivable_other_setup_fn();
CREATE TRIGGER acct_receivable_payable_setup BEFORE INSERT ON public.accounting_payablesetup
FOR EACH ROW EXECUTE FUNCTION public.acct_receivable_other_setup_fn();
CREATE TRIGGER acct_receivable_fulfillment BEFORE UPDATE ON public.sales_salesfulfillment
FOR EACH ROW WHEN (OLD.status='posted' AND NEW.status='reversed')
EXECUTE FUNCTION public.acct_receivable_fulfillment_fn();
"""


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for table, name, columns, target in RELATIONS:
        editor.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT ar_{table}_{name}_fk "
            f"FOREIGN KEY {columns} REFERENCES {target}"
        )
    for table in TABLES:
        editor.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        editor.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        predicate = "tenant_id = NULLIF(current_setting('tessuvra.tenant_id', true), '')::uuid"
        editor.execute(
            f"CREATE POLICY tenant_isolation ON {table} USING ({predicate}) WITH CHECK ({predicate})"
        )
    editor.execute(SQL, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for suffix, table in (
        ("setup", SETUP),
        ("entry", ENTRY),
        ("journal", "accounting_journalentry"),
        ("account", "accounting_account"),
        ("stock_setup", "accounting_stockvaluationsetup"),
        ("payable_setup", "accounting_payablesetup"),
        ("fulfillment", "sales_salesfulfillment"),
    ):
        editor.execute(f"DROP TRIGGER acct_receivable_{suffix} ON {table}")
    for function in ("setup", "entry", "journal", "account", "other_setup", "fulfillment"):
        editor.execute(f"DROP FUNCTION public.acct_receivable_{function}_fn()")
    for table, name, _, _ in reversed(RELATIONS):
        editor.execute(f"ALTER TABLE {table} DROP CONSTRAINT ar_{table}_{name}_fk")
    for table in TABLES:
        editor.execute(f"DROP POLICY tenant_isolation ON {table}")
        editor.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        editor.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0007_receivableentry_receivablesetup_and_more"),
        ("purchasing", "0011_remove_documentcounter_procurement_counter_kind_and_more"),
    ]
    operations = [migrations.RunPython(protect, unprotect)]
