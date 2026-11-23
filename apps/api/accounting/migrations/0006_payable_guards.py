from django.db import migrations

TABLES = ("payablesetup", "payableentry")
RELATIONS = [
    (table, "company", "(company_id, tenant_id)", "foundation_company(id, tenant_id)")
    for table in TABLES
] + [
    (
        table,
        "actor",
        "(tenant_id, created_by_id)",
        "foundation_tenantmembership(tenant_id, user_id)",
    )
    for table in TABLES
]
for table, field, target in [
    *[
        ("payablesetup", field, "accounting_account")
        for field in ("payable_account", "service_account", "variance_account", "bank_account")
    ],
    ("payableentry", "setup", "accounting_payablesetup"),
    ("payableentry", "journal", "accounting_journalentry"),
    ("payableentry", "supplier", "masters_partner"),
    ("payableentry", "receipt", "purchasing_goodsreceipt"),
    ("payableentry", "stock_return", "purchasing_stockdocument"),
    ("payableentry", "bill", "accounting_payableentry"),
    ("payableentry", "reverses", "accounting_payableentry"),
]:
    RELATIONS.append(
        (
            table,
            field,
            f"({field}_id, company_id, tenant_id)",
            f"{target}(id, company_id, tenant_id)",
        )
    )

SQL = """
CREATE FUNCTION public.acct_payable_setup_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP <> 'INSERT' THEN
  RAISE EXCEPTION 'Supplier account mappings are fixed' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF EXISTS (SELECT 1 FROM public.accounting_stockvaluationsetup s WHERE s.company_id=NEW.company_id
     AND (s.clearing_account_id=NEW.payable_account_id OR s.inventory_account_id=NEW.bank_account_id)) THEN
  RAISE EXCEPTION 'Supplier and stock control accounts must differ' USING ERRCODE='23514';
 END IF;
 IF (SELECT count(*) FROM public.accounting_account
     WHERE company_id=NEW.company_id AND is_active
      AND ((id=NEW.payable_account_id AND kind='liability')
           OR (id=NEW.bank_account_id AND kind='asset')
           OR (id IN (NEW.service_account_id,NEW.variance_account_id) AND kind='expense'))) <> 4 THEN
  RAISE EXCEPTION 'Invalid supplier account mappings' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_payable_entry_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE j public.accounting_journalentry%ROWTYPE; source public.accounting_payableentry%ROWTYPE;
 supplier uuid; receipt_currency text; current_balance numeric; places integer;
BEGIN
 IF TG_OP <> 'INSERT' THEN
  RAISE EXCEPTION 'Supplier accounting records are immutable' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT * INTO STRICT j FROM public.accounting_journalentry WHERE id=NEW.journal_id;
 SELECT decimal_places INTO places FROM public.accounting_ledgersetup WHERE id=j.ledger_id;
 IF j.status<>'draft' OR j.origin<>'payable' OR j.created_by_id<>NEW.created_by_id
    OR j.company_id<>NEW.company_id OR j.reference<>NEW.reference
    OR NEW.amount::text='NaN' OR NEW.accrual::text='NaN' OR NEW.service_cost::text='NaN'
    OR NEW.amount<>round(NEW.amount,places) OR NEW.accrual<>round(NEW.accrual,places)
    OR NEW.service_cost<>round(NEW.service_cost,places) THEN
  RAISE EXCEPTION 'Invalid supplier journal or amount' USING ERRCODE='23514';
 END IF;
 SELECT o.supplier_id,o.currency INTO supplier,receipt_currency
 FROM public.purchasing_goodsreceipt r JOIN public.purchasing_purchaseorder o ON o.id=r.order_id
 WHERE r.id=NEW.receipt_id AND r.reversed_at IS NULL;
 IF supplier IS DISTINCT FROM NEW.supplier_id
    OR receipt_currency IS DISTINCT FROM (SELECT currency FROM public.accounting_ledgersetup WHERE id=j.ledger_id) THEN
  RAISE EXCEPTION 'Invalid supplier receipt or currency' USING ERRCODE='23514';
 END IF;
 IF EXISTS (SELECT 1 FROM public.accounting_payableentry p JOIN public.accounting_journalentry x
            ON x.id=p.journal_id WHERE p.receipt_id=NEW.receipt_id AND x.entry_date>j.entry_date) THEN
  RAISE EXCEPTION 'Supplier document dates cannot move backwards' USING ERRCODE='23514';
 END IF;
 IF NEW.reverses_id IS NOT NULL THEN
  SELECT * INTO STRICT source FROM public.accounting_payableentry WHERE id=NEW.reverses_id;
  IF source.reverses_id IS NOT NULL OR j.reverses_id IS DISTINCT FROM source.journal_id
    OR (NEW.kind,NEW.setup_id,NEW.supplier_id,NEW.supplier_name,NEW.receipt_id,NEW.bill_id,
        NEW.stock_return_id,NEW.reference,NEW.amount,NEW.accrual,NEW.service_cost,NEW.due_date)
    IS DISTINCT FROM (source.kind,source.setup_id,source.supplier_id,source.supplier_name,source.receipt_id,
        source.bill_id,source.stock_return_id,source.reference,source.amount,source.accrual,source.service_cost,source.due_date)
    OR EXISTS (SELECT 1 FROM public.accounting_payableentry p WHERE p.bill_id=source.id
              AND p.reverses_id IS NULL AND NOT EXISTS
              (SELECT 1 FROM public.accounting_payableentry r WHERE r.reverses_id=p.id)) THEN
   RAISE EXCEPTION 'Invalid supplier transaction reversal' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF j.reverses_id IS NOT NULL OR EXISTS (
  SELECT 1 FROM public.accounting_payableentry p
  WHERE p.company_id=NEW.company_id AND p.kind=NEW.kind AND p.reverses_id IS NULL
   AND ((p.supplier_id=NEW.supplier_id AND p.reference=NEW.reference)
    OR (NEW.kind='bill' AND p.receipt_id=NEW.receipt_id)
    OR (NEW.kind='credit' AND p.stock_return_id=NEW.stock_return_id))
   AND NOT EXISTS (SELECT 1 FROM public.accounting_payableentry r WHERE r.reverses_id=p.id)
 ) THEN RAISE EXCEPTION 'Supplier document is already posted' USING ERRCODE='23514'; END IF;
 IF NEW.kind<>'bill' THEN
  SELECT * INTO STRICT source FROM public.accounting_payableentry WHERE id=NEW.bill_id;
  IF source.kind<>'bill' OR source.reverses_id IS NOT NULL OR source.receipt_id<>NEW.receipt_id
     OR EXISTS (SELECT 1 FROM public.accounting_payableentry p WHERE p.reverses_id=source.id)
     OR NEW.service_cost<>0 THEN
   RAISE EXCEPTION 'Invalid active supplier bill' USING ERRCODE='23514';
  END IF;
 END IF;
 IF NEW.kind='bill' THEN
  IF NEW.accrual IS DISTINCT FROM coalesce((SELECT clearing_delta FROM public.accounting_stockposting
    WHERE receipt_id=NEW.receipt_id AND NOT is_reversal AND finalized),0)
    OR EXISTS (SELECT 1 FROM public.purchasing_receiptline r JOIN public.masters_item i ON i.id=r.item_id
       WHERE r.receipt_id=NEW.receipt_id AND i.kind='stock') AND NOT EXISTS (
       SELECT 1 FROM public.accounting_stockposting WHERE receipt_id=NEW.receipt_id AND NOT is_reversal AND finalized)
    OR NEW.service_cost IS DISTINCT FROM (SELECT coalesce(sum(round(r.quantity*l.unit_price,places)),0)
       FROM public.purchasing_receiptline r JOIN public.masters_item i ON i.id=r.item_id
       JOIN public.purchasing_purchaseorderline l ON l.id=r.order_line_id
       WHERE r.receipt_id=NEW.receipt_id AND i.kind='service') THEN
   RAISE EXCEPTION 'Supplier bill does not match receipt costs' USING ERRCODE='23514';
  END IF;
 ELSIF NEW.kind='credit' THEN
  IF NEW.accrual IS DISTINCT FROM (SELECT -p.clearing_delta FROM public.accounting_stockposting p
    JOIN public.purchasing_stockdocument d ON d.id=p.document_id
    WHERE d.id=NEW.stock_return_id AND d.receipt_id=NEW.receipt_id AND d.kind='supplier_return'
      AND d.reversed_at IS NULL AND NOT p.is_reversal AND p.finalized) THEN
   RAISE EXCEPTION 'Supplier credit does not match an active return' USING ERRCODE='23514';
  END IF;
 ELSE
  SELECT source.amount-coalesce(sum(CASE WHEN p.reverses_id IS NULL THEN p.amount ELSE -p.amount END),0)
   INTO current_balance FROM public.accounting_payableentry p WHERE p.bill_id=source.id;
  IF NEW.amount>current_balance OR NEW.accrual<>0 OR EXISTS (
   SELECT 1 FROM public.purchasing_stockdocument d
   WHERE d.receipt_id=NEW.receipt_id AND d.kind='supplier_return' AND d.reversed_at IS NULL
   AND NOT EXISTS (
    SELECT 1 FROM public.accounting_payableentry c WHERE c.stock_return_id=d.id AND c.bill_id=source.id
     AND c.kind='credit' AND c.reverses_id IS NULL AND NOT EXISTS
     (SELECT 1 FROM public.accounting_payableentry r WHERE r.reverses_id=c.id))) THEN
   RAISE EXCEPTION 'Payment exceeds balance or return credit is pending' USING ERRCODE='23514';
  END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_payable_journal_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p public.accounting_payableentry%ROWTYPE; s public.accounting_payablesetup%ROWTYPE; clearing uuid;
BEGIN
 IF NEW.origin<>'payable' THEN RETURN NEW; END IF;
 IF NEW.independent_posting OR NEW.status='cancelled' THEN
  RAISE EXCEPTION 'Invalid supplier journal policy' USING ERRCODE='23514';
 END IF;
 IF NEW.status<>'posted' THEN RETURN NEW; END IF;
 SELECT * INTO p FROM public.accounting_payableentry WHERE journal_id=NEW.id AND company_id=NEW.company_id;
 IF NOT FOUND OR NEW.posted_by_id<>p.created_by_id THEN
  RAISE EXCEPTION 'Supplier journal requires its source' USING ERRCODE='23514';
 END IF;
 IF p.reverses_id IS NOT NULL THEN RETURN NEW; END IF;
 SELECT * INTO STRICT s FROM public.accounting_payablesetup WHERE id=p.setup_id;
 SELECT stock.clearing_account_id INTO clearing FROM public.accounting_stockvaluationsetup stock WHERE company_id=p.company_id;
 IF clearing=s.payable_account_id THEN
  RAISE EXCEPTION 'Receipt accrual and AP accounts must differ' USING ERRCODE='23514';
 END IF;
 IF EXISTS (
  WITH expected(account, amount) AS (
   SELECT s.payable_account_id, CASE WHEN p.kind='bill' THEN -p.amount ELSE p.amount END
   UNION ALL SELECT clearing, CASE WHEN p.kind='bill' THEN p.accrual ELSE -p.accrual END
   UNION ALL SELECT s.service_account_id, p.service_cost
   UNION ALL SELECT s.variance_account_id, CASE WHEN p.kind='bill' THEN p.amount-p.accrual-p.service_cost
       WHEN p.kind='credit' THEN p.accrual-p.amount ELSE 0 END
   UNION ALL SELECT s.bank_account_id, CASE WHEN p.kind='payment' THEN -p.amount ELSE 0 END
  ), actual(account, debit, credit) AS (
   SELECT account_id,sum(debit),sum(credit) FROM public.accounting_journalline
   WHERE journal_id=NEW.id GROUP BY account_id
  )
  SELECT 1 FROM (SELECT account,sum(amount) amount FROM expected GROUP BY account) e
  FULL JOIN actual a USING(account)
  WHERE greatest(coalesce(e.amount,0),0)<>coalesce(a.debit,0)
     OR greatest(-coalesce(e.amount,0),0)<>coalesce(a.credit,0)
 ) THEN RAISE EXCEPTION 'Supplier journal does not match its source' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_payable_account_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NOT NEW.is_active AND EXISTS (SELECT 1 FROM public.accounting_payablesetup
     WHERE NEW.id IN (payable_account_id,bank_account_id,service_account_id,variance_account_id)) THEN
  RAISE EXCEPTION 'Supplier posting accounts must remain active' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_payable_stock_setup_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF EXISTS (SELECT 1 FROM public.accounting_payablesetup p WHERE p.company_id=NEW.company_id
     AND (p.payable_account_id=NEW.clearing_account_id OR p.bank_account_id=NEW.inventory_account_id)) THEN
  RAISE EXCEPTION 'Supplier and stock control accounts must differ' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_payable_source_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.reversed_at IS NOT NULL AND OLD.reversed_at IS NULL THEN
  PERFORM public.acct_company_lock(OLD.company_id);
  IF EXISTS (SELECT 1 FROM public.accounting_payableentry p WHERE p.reverses_id IS NULL
   AND ((TG_TABLE_NAME='purchasing_goodsreceipt' AND p.receipt_id=OLD.id)
       OR (TG_TABLE_NAME='purchasing_stockdocument' AND p.stock_return_id=OLD.id))
   AND NOT EXISTS (SELECT 1 FROM public.accounting_payableentry r WHERE r.reverses_id=p.id)) THEN
   RAISE EXCEPTION 'Reverse linked supplier documents first' USING ERRCODE='23514';
  END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE TRIGGER acct_payable_setup BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_payablesetup FOR EACH ROW EXECUTE FUNCTION public.acct_payable_setup_fn();
CREATE TRIGGER acct_payable_entry BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_payableentry FOR EACH ROW EXECUTE FUNCTION public.acct_payable_entry_fn();
CREATE TRIGGER acct_payable_journal BEFORE INSERT OR UPDATE ON public.accounting_journalentry FOR EACH ROW EXECUTE FUNCTION public.acct_payable_journal_fn();
CREATE TRIGGER acct_payable_account BEFORE UPDATE OF is_active ON public.accounting_account FOR EACH ROW EXECUTE FUNCTION public.acct_payable_account_fn();
CREATE TRIGGER acct_payable_stock_setup BEFORE INSERT ON public.accounting_stockvaluationsetup FOR EACH ROW EXECUTE FUNCTION public.acct_payable_stock_setup_fn();
CREATE TRIGGER acct_payable_receipt BEFORE UPDATE OF reversed_at ON public.purchasing_goodsreceipt FOR EACH ROW EXECUTE FUNCTION public.acct_payable_source_fn();
CREATE TRIGGER acct_payable_return BEFORE UPDATE OF reversed_at ON public.purchasing_stockdocument FOR EACH ROW EXECUTE FUNCTION public.acct_payable_source_fn();
"""


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for table, name, columns, target in RELATIONS:
        editor.execute(
            f"ALTER TABLE accounting_{table} ADD CONSTRAINT ap_{table}_{name}_fk FOREIGN KEY {columns} REFERENCES {target} DEFERRABLE INITIALLY IMMEDIATE"
        )
    for table in TABLES:
        editor.execute(f"ALTER TABLE accounting_{table} ENABLE ROW LEVEL SECURITY")
        editor.execute(f"ALTER TABLE accounting_{table} FORCE ROW LEVEL SECURITY")
        predicate = "tenant_id = NULLIF(current_setting('tessuvra.tenant_id', true), '')::uuid"
        editor.execute(
            f"CREATE POLICY tenant_isolation ON accounting_{table} USING ({predicate}) WITH CHECK ({predicate})"
        )
    editor.execute(SQL, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for trigger, table in [
        ("setup", "accounting_payablesetup"),
        ("entry", "accounting_payableentry"),
        ("journal", "accounting_journalentry"),
        ("account", "accounting_account"),
        ("stock_setup", "accounting_stockvaluationsetup"),
        ("receipt", "purchasing_goodsreceipt"),
        ("return", "purchasing_stockdocument"),
    ]:
        editor.execute(f"DROP TRIGGER acct_payable_{trigger} ON {table}")
    for function in ("setup", "entry", "journal", "account", "stock_setup", "source"):
        editor.execute(f"DROP FUNCTION public.acct_payable_{function}_fn()")
    for table, name, _, _ in reversed(RELATIONS):
        editor.execute(f"ALTER TABLE accounting_{table} DROP CONSTRAINT ap_{table}_{name}_fk")
    for table in TABLES:
        editor.execute(f"DROP POLICY tenant_isolation ON accounting_{table}")
        editor.execute(f"ALTER TABLE accounting_{table} NO FORCE ROW LEVEL SECURITY")
        editor.execute(f"ALTER TABLE accounting_{table} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [("accounting", "0005_payableentry_payablesetup_and_more")]
    operations = [migrations.RunPython(protect, unprotect)]
