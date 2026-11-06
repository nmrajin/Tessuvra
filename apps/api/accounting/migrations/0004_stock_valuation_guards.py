"""Forced tenant policies, immutable cost chains and checked automatic journals."""

from importlib import import_module

from django.db import migrations

BASE = import_module("accounting.migrations.0002_ledger_guards")
TABLES = ["stockvaluationsetup", "stockposting", "stockvalue"]
RELATIONS = []
for table in TABLES:
    RELATIONS.append(
        (table, "company", "(company_id,tenant_id)", "foundation_company(id,tenant_id)")
    )
for table, field, target in [
    ("stockvaluationsetup", "ledger", "accounting_ledgersetup"),
    *[
        ("stockvaluationsetup", key, "accounting_account")
        for key in ["inventory_account", "clearing_account", "issue_account", "variance_account"]
    ],
    ("stockposting", "setup", "accounting_stockvaluationsetup"),
    ("stockposting", "receipt", "purchasing_goodsreceipt"),
    ("stockposting", "document", "purchasing_stockdocument"),
    ("stockposting", "journal", "accounting_journalentry"),
    ("stockposting", "reverses", "accounting_stockposting"),
    ("stockvalue", "posting", "accounting_stockposting"),
    ("stockvalue", "warehouse", "purchasing_warehouse"),
    ("stockvalue", "item", "masters_item"),
]:
    RELATIONS.append(
        (table, field, f"({field}_id,company_id,tenant_id)", f"{target}(id,company_id,tenant_id)")
    )
for table in TABLES[:2]:
    RELATIONS.append(
        (
            table,
            "actor",
            "(tenant_id,created_by_id)",
            "foundation_tenantmembership(tenant_id,user_id)",
        )
    )
RELATIONS.append(
    (
        "stockvalue",
        "movement",
        "(movement_id,warehouse_id,item_id,company_id,tenant_id)",
        "purchasing_stockmovement(id,warehouse_id,item_id,company_id,tenant_id)",
    )
)

SQL = r"""
CREATE FUNCTION public.acct_stock_setup_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE prec integer;
BEGIN
 IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'Stock valuation setup is fixed' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF EXISTS (SELECT 1 FROM public.purchasing_stockmovement WHERE company_id=NEW.company_id) THEN RAISE EXCEPTION 'Opening valuation migration required' USING ERRCODE='23514'; END IF;
 IF (SELECT currency FROM public.accounting_ledgersetup WHERE id=NEW.ledger_id) IS DISTINCT FROM (SELECT currency FROM public.foundation_company WHERE id=NEW.company_id) THEN RAISE EXCEPTION 'Stock currency mismatch' USING ERRCODE='23514'; END IF;
 IF (SELECT count(DISTINCT id) FROM public.accounting_account WHERE company_id=NEW.company_id AND is_active AND ((id=NEW.inventory_account_id AND kind='asset') OR (id=NEW.clearing_account_id AND kind='liability') OR (id IN (NEW.issue_account_id,NEW.variance_account_id) AND kind='expense')))<>4 THEN RAISE EXCEPTION 'Invalid stock posting accounts' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_validate_stock(target bigint, require_posted boolean) RETURNS void LANGUAGE plpgsql AS $$
DECLARE p public.accounting_stockposting%ROWTYPE; s public.accounting_stockvaluationsetup%ROWTYPE;
 kind text; inv numeric; clearing numeric; expected_clearing numeric; prec integer; count_moves integer; actual integer;
BEGIN
 SELECT * INTO STRICT p FROM public.accounting_stockposting WHERE id=target;
 SELECT * INTO STRICT s FROM public.accounting_stockvaluationsetup WHERE id=p.setup_id;
 SELECT decimal_places INTO prec FROM public.accounting_ledgersetup WHERE id=s.ledger_id;
 IF p.receipt_id IS NOT NULL THEN kind='receipt'; ELSE SELECT d.kind INTO kind FROM public.purchasing_stockdocument d WHERE d.id=p.document_id; END IF;
 SELECT count(*),coalesce(sum(value_delta),0) INTO actual,inv FROM public.accounting_stockvalue WHERE posting_id=p.id;
 SELECT count(*) INTO count_moves FROM public.purchasing_stockmovement m LEFT JOIN public.purchasing_receiptline r ON r.id=m.receipt_line_id LEFT JOIN public.purchasing_stockdocumentline d ON d.id=m.document_line_id WHERE m.company_id=p.company_id AND ((p.receipt_id IS NOT NULL AND r.receipt_id=p.receipt_id) OR (p.document_id IS NOT NULL AND d.document_id=p.document_id)) AND CASE WHEN p.is_reversal THEN m.kind IN ('reversal','undo_in','undo_out') ELSE m.kind IN ('receipt','stock_in','stock_out') END;
 IF actual=0 OR actual<>count_moves THEN RAISE EXCEPTION 'Every stock movement must be valued exactly once' USING ERRCODE='23514'; END IF;
 clearing=p.clearing_delta;
 IF p.is_reversal THEN
  IF clearing IS DISTINCT FROM -(SELECT clearing_delta FROM public.accounting_stockposting WHERE id=p.reverses_id AND finalized) THEN RAISE EXCEPTION 'Invalid clearing reversal' USING ERRCODE='23514'; END IF;
 ELSIF kind='receipt' THEN
  IF clearing<>inv THEN RAISE EXCEPTION 'Receipt clearing value mismatch' USING ERRCODE='23514'; END IF;
 ELSIF kind='supplier_return' THEN
  SELECT -sum(round(v.value_delta*(coalesce(a.qty,0)+d.quantity)/r.quantity,prec)-round(v.value_delta*coalesce(a.qty,0)/r.quantity,prec)) INTO expected_clearing
  FROM public.purchasing_stockdocumentline d JOIN public.purchasing_receiptline r ON r.id=d.receipt_line_id JOIN public.purchasing_stockmovement m ON m.receipt_line_id=r.id AND m.kind='receipt' JOIN public.accounting_stockvalue v ON v.movement_id=m.id
  LEFT JOIN LATERAL (SELECT sum(l.quantity) qty FROM public.purchasing_stockdocumentline l JOIN public.purchasing_stockdocument h ON h.id=l.document_id WHERE l.receipt_line_id=r.id AND h.reversed_at IS NULL AND h.id<>p.document_id) a ON true
  WHERE d.document_id=p.document_id;
  IF clearing IS DISTINCT FROM expected_clearing THEN RAISE EXCEPTION 'Return clearing allocation mismatch' USING ERRCODE='23514'; END IF;
 ELSIF clearing<>0 OR (kind='transfer' AND inv<>0) THEN RAISE EXCEPTION 'Invalid stock clearing value' USING ERRCODE='23514'; END IF;
 IF p.journal_id IS NULL THEN
  IF inv<>0 OR clearing<>0 THEN RAISE EXCEPTION 'Nonzero stock posting requires a journal' USING ERRCODE='23514'; END IF;
 ELSE
  IF NOT EXISTS (SELECT 1 FROM public.accounting_journalentry j WHERE j.id=p.journal_id AND j.origin='stock' AND j.ledger_id=s.ledger_id AND j.entry_date=p.posting_date AND (NOT require_posted OR j.status='posted') AND j.reverses_id IS NOT DISTINCT FROM (SELECT journal_id FROM public.accounting_stockposting WHERE id=p.reverses_id)) THEN RAISE EXCEPTION 'Stock journal source mismatch' USING ERRCODE='23514'; END IF;
  IF EXISTS (
   WITH expected AS (
    SELECT s.inventory_account_id account, inv amount UNION ALL
    SELECT s.clearing_account_id, CASE WHEN kind IN ('receipt','supplier_return') THEN -clearing ELSE 0 END UNION ALL
    SELECT s.issue_account_id, CASE WHEN kind='issue' THEN -inv ELSE 0 END UNION ALL
    SELECT s.variance_account_id, CASE WHEN kind='supplier_return' THEN clearing-inv ELSE 0 END
   ), actuals AS (SELECT account_id account,sum(debit-credit) amount FROM public.accounting_journalline WHERE journal_id=p.journal_id GROUP BY account_id)
   SELECT 1 FROM expected FULL JOIN actuals USING(account) WHERE coalesce(expected.amount,0)<>coalesce(actuals.amount,0)
  ) THEN RAISE EXCEPTION 'Stock journal does not match valuation' USING ERRCODE='23514'; END IF;
 END IF;
END $$;

CREATE FUNCTION public.acct_stock_posting_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE src public.accounting_stockposting%ROWTYPE;
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Stock postings are retained' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF NEW.clearing_delta::text='NaN' THEN RAISE EXCEPTION 'Clearing must be finite' USING ERRCODE='23514'; END IF;
 IF TG_OP='UPDATE' THEN
  IF OLD.finalized OR NOT NEW.finalized OR (to_jsonb(NEW)-'finalized') IS DISTINCT FROM (to_jsonb(OLD)-'finalized') THEN RAISE EXCEPTION 'Stock posting identity is immutable' USING ERRCODE='23514'; END IF;
  PERFORM public.acct_validate_stock(NEW.id,true);
 ELSE
  IF EXISTS (SELECT 1 FROM public.accounting_stockposting WHERE company_id=NEW.company_id AND posting_date>NEW.posting_date) THEN RAISE EXCEPTION 'Stock dates cannot move backwards' USING ERRCODE='23514'; END IF;
  IF NEW.finalized THEN RAISE EXCEPTION 'Finalize after costing' USING ERRCODE='23514'; END IF;
  IF NEW.is_reversal THEN
   SELECT * INTO src FROM public.accounting_stockposting WHERE id=NEW.reverses_id AND company_id=NEW.company_id;
   IF NOT FOUND OR NOT src.finalized OR src.is_reversal OR (src.receipt_id,src.document_id,src.setup_id) IS DISTINCT FROM (NEW.receipt_id,NEW.document_id,NEW.setup_id) THEN RAISE EXCEPTION 'Invalid stock reversal source' USING ERRCODE='23514'; END IF;
  END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_stock_value_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE p public.accounting_stockposting%ROWTYPE; m public.purchasing_stockmovement%ROWTYPE;
 prev public.accounting_stockvalue%ROWTYPE; q numeric; v numeric; prec integer; expected numeric; kind text; original public.accounting_stockvalue%ROWTYPE;
BEGIN
 IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'Stock values are append only' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT * INTO STRICT p FROM public.accounting_stockposting WHERE id=NEW.posting_id AND company_id=NEW.company_id;
 IF NEW.value_delta::text='NaN' OR NEW.value_after::text='NaN' OR NEW.quantity_after::text='NaN' THEN RAISE EXCEPTION 'Stock values must be finite' USING ERRCODE='23514'; END IF;
 IF p.finalized THEN RAISE EXCEPTION 'Finalized stock values cannot change' USING ERRCODE='23514'; END IF;
 SELECT * INTO STRICT m FROM public.purchasing_stockmovement WHERE id=NEW.movement_id;
 SELECT l.decimal_places INTO prec FROM public.accounting_stockvaluationsetup s JOIN public.accounting_ledgersetup l ON l.id=s.ledger_id WHERE s.id=p.setup_id;
 IF NOT ((p.receipt_id IS NOT NULL AND m.receipt_line_id IN (SELECT id FROM public.purchasing_receiptline WHERE receipt_id=p.receipt_id)) OR (p.document_id IS NOT NULL AND m.document_line_id IN (SELECT id FROM public.purchasing_stockdocumentline WHERE document_id=p.document_id))) OR p.is_reversal IS DISTINCT FROM (m.kind IN ('reversal','undo_in','undo_out')) THEN RAISE EXCEPTION 'Cost source mismatch' USING ERRCODE='23514'; END IF;
 SELECT * INTO prev FROM public.accounting_stockvalue WHERE company_id=NEW.company_id AND warehouse_id=NEW.warehouse_id AND item_id=NEW.item_id ORDER BY id DESC LIMIT 1;
 q=coalesce(prev.quantity_after,0); v=coalesce(prev.value_after,0);
 IF NEW.id<=coalesce(prev.id,0) OR NEW.quantity_after<>q+m.quantity OR NEW.value_after<>v+NEW.value_delta OR NEW.value_delta<>round(NEW.value_delta,prec) THEN RAISE EXCEPTION 'Invalid stock cost chain' USING ERRCODE='23514'; END IF;
 IF p.is_reversal THEN
  SELECT sv.* INTO original FROM public.accounting_stockvalue sv JOIN public.purchasing_stockmovement sm ON sm.id=sv.movement_id WHERE sv.posting_id=p.reverses_id AND sm.receipt_line_id IS NOT DISTINCT FROM m.receipt_line_id AND sm.document_line_id IS NOT DISTINCT FROM m.document_line_id;
  IF NOT FOUND OR NEW.value_delta<>-original.value_delta OR EXISTS (SELECT 1 FROM public.accounting_stockvalue sv JOIN public.accounting_stockposting sp ON sp.id=sv.posting_id WHERE sv.company_id=NEW.company_id AND sv.warehouse_id=NEW.warehouse_id AND sv.item_id=NEW.item_id AND sp.id>p.reverses_id AND sp.id<>p.id AND NOT sp.is_reversal AND NOT EXISTS (SELECT 1 FROM public.accounting_stockposting r WHERE r.reverses_id=sp.id AND r.finalized)) THEN RAISE EXCEPTION 'Reverse dependent stock costs first' USING ERRCODE='23514'; END IF;
 ELSIF m.kind='receipt' THEN
  SELECT round(r.quantity*l.unit_price,prec) INTO expected FROM public.purchasing_receiptline r JOIN public.purchasing_purchaseorderline l ON l.id=r.order_line_id WHERE r.id=m.receipt_line_id;
  IF NEW.value_delta IS DISTINCT FROM expected THEN RAISE EXCEPTION 'Receipt cost mismatch' USING ERRCODE='23514'; END IF;
 ELSIF m.quantity<0 THEN
  IF q<=0 OR q < -m.quantity THEN RAISE EXCEPTION 'Insufficient valued stock' USING ERRCODE='23514'; END IF;
  expected=CASE WHEN q=-m.quantity THEN -v ELSE -round(v*(-m.quantity)/q,prec) END;
  IF NEW.value_delta<>expected THEN RAISE EXCEPTION 'Average stock cost mismatch' USING ERRCODE='23514'; END IF;
 ELSE
  SELECT -sv.value_delta INTO expected FROM public.accounting_stockvalue sv JOIN public.purchasing_stockmovement sm ON sm.id=sv.movement_id WHERE sv.posting_id=p.id AND sv.item_id=NEW.item_id AND sm.kind='stock_out';
  IF NEW.value_delta IS DISTINCT FROM expected THEN RAISE EXCEPTION 'Transfer must preserve stock cost' USING ERRCODE='23514'; END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_stock_movement_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM public.acct_company_lock(OLD.company_id);
 IF EXISTS (SELECT 1 FROM public.accounting_stockvalue WHERE movement_id=OLD.id) THEN RAISE EXCEPTION 'Valued movements are immutable' USING ERRCODE='23514'; END IF;
 IF TG_OP='DELETE' THEN RETURN OLD; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_stock_entry_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target bigint;
BEGIN
 IF TG_OP='UPDATE' AND NEW.origin<>OLD.origin THEN RAISE EXCEPTION 'Journal origin is fixed' USING ERRCODE='23514'; END IF;
 IF NEW.reverses_id IS NOT NULL AND NEW.origin IS DISTINCT FROM (SELECT origin FROM public.accounting_journalentry WHERE id=NEW.reverses_id) THEN RAISE EXCEPTION 'Correct stock journals through their source' USING ERRCODE='23514'; END IF;
 IF NEW.origin='stock' THEN
  IF NEW.independent_posting OR NEW.status='cancelled' THEN RAISE EXCEPTION 'Invalid stock journal policy' USING ERRCODE='23514'; END IF;
  IF NEW.status='posted' THEN
   SELECT id INTO target FROM public.accounting_stockposting WHERE journal_id=NEW.id AND NOT finalized;
   IF NOT FOUND THEN RAISE EXCEPTION 'Stock journal requires its source posting' USING ERRCODE='23514'; END IF;
   PERFORM public.acct_validate_stock(target,false);
  END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER acct_stock_setup_guard BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_stockvaluationsetup FOR EACH ROW EXECUTE FUNCTION public.acct_stock_setup_guard_fn();
CREATE TRIGGER acct_stock_posting_guard BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_stockposting FOR EACH ROW EXECUTE FUNCTION public.acct_stock_posting_guard_fn();
CREATE TRIGGER acct_stock_value_guard BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_stockvalue FOR EACH ROW EXECUTE FUNCTION public.acct_stock_value_guard_fn();
CREATE TRIGGER acct_stock_movement_guard BEFORE UPDATE OR DELETE ON public.purchasing_stockmovement FOR EACH ROW EXECUTE FUNCTION public.acct_stock_movement_guard_fn();
CREATE TRIGGER acct_stock_entry_guard BEFORE INSERT OR UPDATE ON public.accounting_journalentry FOR EACH ROW EXECUTE FUNCTION public.acct_stock_entry_guard_fn();
"""


def functions(stock):
    sql = BASE.SQL[
        BASE.SQL.index("CREATE FUNCTION public.acct_master_guard") : BASE.SQL.index(
            "CREATE FUNCTION public.acct_period_guard_fn"
        )
    ]
    sql += BASE.SQL[
        BASE.SQL.index("CREATE FUNCTION public.acct_entry_guard_fn") : BASE.SQL.index(
            "CREATE FUNCTION public.acct_line_guard_fn"
        )
    ]
    if stock:
        sql = sql.replace(
            "NEW.reverses_id IS NULL AND NEW.independent_posting<>policy",
            "NEW.origin='manual' AND NEW.reverses_id IS NULL AND NEW.independent_posting<>policy",
        )
        sql = sql.replace(
            " RETURN NEW;\nEND $$;\n\nCREATE FUNCTION public.acct_entry",
            " IF TG_TABLE_NAME='accounting_account' THEN IF NOT NEW.is_active AND EXISTS (SELECT 1 FROM public.accounting_stockvaluationsetup WHERE NEW.id IN (inventory_account_id,clearing_account_id,issue_account_id,variance_account_id)) THEN RAISE EXCEPTION 'Stock accounts must remain active' USING ERRCODE='23514'; END IF; END IF;\n RETURN NEW;\nEND $$;\n\nCREATE FUNCTION public.acct_entry",
        )
    if stock:
        sql = sql.replace(
            "IF line_count<2 OR line_count>100 OR deb<=0 OR deb<>cred THEN",
            "IF deb::text='NaN' OR cred::text='NaN' OR line_count<2 OR line_count>100 OR deb<=0 OR deb<>cred THEN",
        )
    return sql.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")


def protect(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for table, name, columns, target in RELATIONS:
        schema_editor.execute(
            f"ALTER TABLE accounting_{table} ADD CONSTRAINT valuation_{table}_{name}_fk FOREIGN KEY {columns} REFERENCES {target} DEFERRABLE INITIALLY IMMEDIATE"
        )
    for table in TABLES:
        schema_editor.execute(f"ALTER TABLE accounting_{table} ENABLE ROW LEVEL SECURITY")
        schema_editor.execute(f"ALTER TABLE accounting_{table} FORCE ROW LEVEL SECURITY")
        predicate = "tenant_id = NULLIF(current_setting('tessuvra.tenant_id', true), '')::uuid"
        schema_editor.execute(
            f"CREATE POLICY tenant_isolation ON accounting_{table} USING ({predicate}) WITH CHECK ({predicate})"
        )
    schema_editor.execute(functions(True), params=None)
    schema_editor.execute(SQL, params=None)


def unprotect(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for table, suffix in [
        ("accounting_stockvaluationsetup", "setup"),
        ("accounting_stockposting", "posting"),
        ("accounting_stockvalue", "value"),
        ("purchasing_stockmovement", "movement"),
        ("accounting_journalentry", "entry"),
    ]:
        schema_editor.execute(f"DROP TRIGGER acct_stock_{suffix}_guard ON {table}")
        schema_editor.execute(f"DROP FUNCTION public.acct_stock_{suffix}_guard_fn()")
    schema_editor.execute("DROP FUNCTION public.acct_validate_stock(bigint,boolean)")
    schema_editor.execute(functions(False), params=None)
    for table, name, _, _ in reversed(RELATIONS):
        schema_editor.execute(
            f"ALTER TABLE accounting_{table} DROP CONSTRAINT valuation_{table}_{name}_fk"
        )
    for table in TABLES:
        schema_editor.execute(f"DROP POLICY tenant_isolation ON accounting_{table}")
        schema_editor.execute(f"ALTER TABLE accounting_{table} NO FORCE ROW LEVEL SECURITY")
        schema_editor.execute(f"ALTER TABLE accounting_{table} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0003_stockposting_stockvaluationsetup_stockvalue_and_more"),
        ("purchasing", "0008_stockmovement_movement_value_scope"),
    ]
    operations = [migrations.RunPython(protect, unprotect)]
