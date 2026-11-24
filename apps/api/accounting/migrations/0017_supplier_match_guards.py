from importlib import import_module

from django.db import migrations

PAYABLES = import_module("accounting.migrations.0006_payable_guards")
RETURNS = import_module("accounting.migrations.0010_customer_return_guards")

HELPERS = """
CREATE FUNCTION public.acct_active_supplier_bill(p public.accounting_payableentry)
RETURNS boolean LANGUAGE sql STABLE AS $$
 SELECT p.kind='bill' AND p.reverses_id IS NULL
 AND EXISTS (SELECT 1 FROM public.accounting_journalentry WHERE id=p.journal_id AND status='posted')
 AND NOT EXISTS (
  SELECT 1 FROM public.accounting_payableentry r JOIN public.accounting_journalentry j ON j.id=r.journal_id
  WHERE r.reverses_id=p.id AND j.status='posted'
 )
$$;

CREATE FUNCTION public.acct_supplier_bill_receipts(bill uuid)
RETURNS SETOF uuid LANGUAGE sql STABLE AS $$
 SELECT receipt_id FROM public.accounting_payableentry WHERE id=bill
 UNION
 SELECT l.receipt_id FROM public.accounting_payablematch m
 JOIN public.purchasing_receiptline l ON l.id=m.receipt_line_id WHERE m.bill_id=bill
$$;

CREATE FUNCTION public.acct_supplier_return_bill(receipt uuid)
RETURNS uuid LANGUAGE sql STABLE AS $$
 SELECT p.id FROM public.accounting_payableentry p
 WHERE public.acct_active_supplier_bill(p)
 AND (
  (NOT p.has_matches AND p.receipt_id=receipt)
  OR (p.has_matches AND EXISTS (
   SELECT 1 FROM public.accounting_payablematch m JOIN public.purchasing_receiptline l ON l.id=m.receipt_line_id
   WHERE m.bill_id=p.id AND l.receipt_id=receipt
  ) AND NOT EXISTS (
   SELECT 1 FROM public.purchasing_receiptline l WHERE l.receipt_id=receipt AND NOT EXISTS (
    SELECT 1 FROM public.accounting_payablematch m
    WHERE m.bill_id=p.id AND m.receipt_line_id=l.id AND m.quantity=l.quantity
   )
  ))
 )
$$;

CREATE FUNCTION public.acct_supplier_has_later_matches(bill uuid)
RETURNS boolean LANGUAGE sql STABLE AS $$
 SELECT EXISTS (
  SELECT 1 FROM public.accounting_payablematch m
  JOIN public.accounting_payablematch later ON later.receipt_line_id=m.receipt_line_id AND later.id>m.id
  JOIN public.accounting_payableentry p ON p.id=later.bill_id
  WHERE m.bill_id=bill AND public.acct_active_supplier_bill(p)
 )
$$;

CREATE FUNCTION public.acct_supplier_validate_matches(p public.accounting_payableentry, on_date date)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE m record; prior numeric; full_cost numeric; expected numeric; places integer; scale numeric;
 accrual numeric := 0; service numeric := 0; currency text; total integer := 0; has_anchor boolean := false;
BEGIN
 SELECT l.decimal_places,l.currency INTO places,currency FROM public.accounting_journalentry j
 JOIN public.accounting_ledgersetup l ON l.id=j.ledger_id WHERE j.id=p.journal_id;
 scale := power(10::numeric,places);
 FOR m IN
  SELECT a.*,r.quantity AS received,r.receipt_id,g.reversed_at,o.supplier_id,o.currency,
     i.kind,u.decimal_places,round(r.quantity*ol.unit_price,places) AS service_total
  FROM public.accounting_payablematch a
  JOIN public.purchasing_receiptline r ON r.id=a.receipt_line_id
  JOIN public.purchasing_goodsreceipt g ON g.id=r.receipt_id
  JOIN public.purchasing_purchaseorder o ON o.id=g.order_id
  JOIN public.purchasing_purchaseorderline ol ON ol.id=r.order_line_id
  JOIN public.masters_item i ON i.id=r.item_id
  JOIN public.masters_unit u ON u.id=r.unit_id
  WHERE a.bill_id=p.id
 LOOP
  total := total + 1;
  has_anchor := has_anchor OR m.receipt_id=p.receipt_id;
  IF m.reversed_at IS NOT NULL OR m.supplier_id<>p.supplier_id OR m.currency<>currency
     OR m.quantity::text='NaN' OR m.quantity<>round(m.quantity,m.decimal_places)
     OR EXISTS (
      SELECT 1 FROM public.accounting_payableentry e
      WHERE e.receipt_id=m.receipt_id AND NOT e.has_matches AND public.acct_active_supplier_bill(e)
     ) OR EXISTS (
      SELECT 1 FROM public.purchasing_stockdocument d
      WHERE d.receipt_id=m.receipt_id AND d.kind='supplier_return' AND d.reversed_at IS NULL
     ) THEN RAISE EXCEPTION 'Invalid receipt line or active full bill or return' USING ERRCODE='23514'; END IF;
  SELECT coalesce(sum(a.quantity),0) INTO prior FROM public.accounting_payablematch a
  JOIN public.accounting_payableentry e ON e.id=a.bill_id
  WHERE a.receipt_line_id=m.receipt_line_id AND a.id<m.id AND public.acct_active_supplier_bill(e);
  IF prior+m.quantity>m.received OR EXISTS (
    SELECT 1 FROM public.accounting_payablematch a JOIN public.accounting_payableentry e ON e.id=a.bill_id
    WHERE a.receipt_line_id=m.receipt_line_id AND a.id>m.id AND public.acct_active_supplier_bill(e)
  ) THEN RAISE EXCEPTION 'Matched quantity exceeds availability or was superseded' USING ERRCODE='23514'; END IF;
  IF m.kind='stock' THEN
   SELECT v.value_delta INTO full_cost FROM public.accounting_stockvalue v
   JOIN public.purchasing_stockmovement movement ON movement.id=v.movement_id
   JOIN public.accounting_stockposting sp ON sp.id=v.posting_id AND sp.finalized
   WHERE movement.receipt_line_id=m.receipt_line_id AND movement.kind='receipt';
   IF NOT FOUND THEN RAISE EXCEPTION 'Stock match requires finalized receipt valuation' USING ERRCODE='23514'; END IF;
  ELSE
   full_cost := m.service_total;
  END IF;
  -- Round by integer division in ledger units so an amount just below a half never rounds twice.
  expected := (
   div(2*full_cost*scale*(prior+m.quantity)+m.received,2*m.received)
   - div(2*full_cost*scale*prior+m.received,2*m.received)
  )/scale;
  IF m.accrual IS DISTINCT FROM (CASE WHEN m.kind='stock' THEN expected ELSE 0 END)
     OR m.service_cost IS DISTINCT FROM (CASE WHEN m.kind='service' THEN expected ELSE 0 END)
  THEN RAISE EXCEPTION 'Supplier match cost differs from receipt cost allocation' USING ERRCODE='23514'; END IF;
  accrual := accrual+m.accrual;
  service := service+m.service_cost;
 END LOOP;
 IF total NOT BETWEEN 1 AND 50 OR NOT has_anchor OR p.accrual<>accrual OR p.service_cost<>service
 THEN RAISE EXCEPTION 'Matched bill needs its receipt quantities and costs' USING ERRCODE='23514'; END IF;
 IF EXISTS (
  SELECT 1 FROM public.accounting_payableentry e
  JOIN public.accounting_journalentry j ON j.id=e.journal_id AND j.status='posted'
  WHERE e.company_id=p.company_id AND j.entry_date>on_date AND EXISTS (
   SELECT 1 FROM public.acct_supplier_bill_receipts(coalesce(e.bill_id,e.reverses_id,e.id)) AS other_receipt
   WHERE other_receipt IN (SELECT public.acct_supplier_bill_receipts(p.id))
  )
 ) THEN RAISE EXCEPTION 'Supplier match dates cannot move backwards' USING ERRCODE='23514'; END IF;
END $$;
"""

TRIGGERS = """
CREATE FUNCTION public.acct_payable_match_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP<>'INSERT' THEN
  RAISE EXCEPTION 'Supplier receipt matches are retained' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF NOT EXISTS (
  SELECT 1 FROM public.accounting_payableentry p JOIN public.accounting_journalentry j ON j.id=p.journal_id
  WHERE p.id=NEW.bill_id AND p.company_id=NEW.company_id AND p.has_matches
    AND p.kind='bill' AND p.reverses_id IS NULL AND j.status='draft'
 ) THEN RAISE EXCEPTION 'Append supplier matches before posting their bill' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_supplier_return_match_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM public.acct_company_lock(NEW.company_id);
 IF public.acct_supplier_return_bill(NEW.receipt_id) IS NULL AND EXISTS (
  SELECT 1 FROM public.accounting_payablematch m
  JOIN public.purchasing_receiptline l ON l.id=m.receipt_line_id
  JOIN public.accounting_payableentry p ON p.id=m.bill_id
  WHERE l.receipt_id=NEW.receipt_id AND public.acct_active_supplier_bill(p)
 ) THEN RAISE EXCEPTION 'Resolve split or partial bills before returning this stock' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE TRIGGER acct_payable_match BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_payablematch
FOR EACH ROW EXECUTE FUNCTION public.acct_payable_match_fn();
CREATE TRIGGER acct_payable_return_match BEFORE INSERT ON public.purchasing_stockdocument
FOR EACH ROW WHEN (NEW.kind='supplier_return') EXECUTE FUNCTION public.acct_supplier_return_match_fn();
"""

JOURNAL_MATCH_CHECK = """
 PERFORM public.acct_company_lock(p.company_id);
 IF p.reverses_id IS NOT NULL THEN
  IF EXISTS (SELECT 1 FROM public.accounting_payableentry original
             WHERE original.id=p.reverses_id AND original.has_matches
               AND public.acct_supplier_has_later_matches(original.id))
  THEN RAISE EXCEPTION 'Reverse later matched bills first' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
 IF p.kind='bill' THEN
  IF EXISTS (SELECT 1 FROM public.accounting_payableentry e
             WHERE e.company_id=p.company_id AND e.supplier_id=p.supplier_id
               AND e.reference=p.reference AND public.acct_active_supplier_bill(e))
  THEN RAISE EXCEPTION 'Supplier reference is already posted' USING ERRCODE='23514'; END IF;
  IF p.has_matches THEN
   PERFORM public.acct_supplier_validate_matches(p,NEW.entry_date);
  ELSIF EXISTS (
   SELECT 1 FROM public.accounting_payablematch m JOIN public.purchasing_receiptline l ON l.id=m.receipt_line_id
   JOIN public.accounting_payableentry e ON e.id=m.bill_id
   WHERE l.receipt_id=p.receipt_id AND public.acct_active_supplier_bill(e)
  ) THEN RAISE EXCEPTION 'Receipt already has a matched bill' USING ERRCODE='23514'; END IF;
 END IF;
"""


def guards(updated):
    entry, journal, source = (
        RETURNS.definition(PAYABLES, f"acct_payable_{name}_fn")
        for name in ("entry", "journal", "source")
    )
    if not updated:
        return entry, journal, source
    replace = RETURNS.replace_once
    for row in ("NEW", "source"):
        entry = replace(
            entry,
            f"{row}.service_cost,{row}.due_date)",
            f"{row}.service_cost,{row}.due_date,{row}.has_matches)",
        )
    entry = replace(
        entry,
        "(NEW.kind='bill' AND p.receipt_id=NEW.receipt_id)",
        "(NEW.kind='bill' AND NOT NEW.has_matches AND NOT p.has_matches AND p.receipt_id=NEW.receipt_id)",
    )
    entry = replace(
        entry,
        "OR source.receipt_id<>NEW.receipt_id",
        """OR (NEW.kind='payment' AND source.receipt_id<>NEW.receipt_id)
     OR (NEW.kind='credit' AND public.acct_supplier_return_bill(NEW.receipt_id) IS DISTINCT FROM source.id)""",
    )
    entry = replace(
        entry,
        "  IF NEW.accrual IS DISTINCT FROM coalesce(",
        "  IF NEW.has_matches THEN RETURN NEW; END IF;\n  IF NEW.accrual IS DISTINCT FROM coalesce(",
    )
    entry = replace(
        entry,
        "WHERE d.receipt_id=NEW.receipt_id AND d.kind='supplier_return'",
        "WHERE d.receipt_id IN (SELECT public.acct_supplier_bill_receipts(source.id)) AND d.kind='supplier_return'",
    )
    journal = replace(
        journal, " IF p.reverses_id IS NOT NULL THEN RETURN NEW; END IF;", JOURNAL_MATCH_CHECK
    )
    source = replace(
        source,
        "p.receipt_id=OLD.id",
        "OLD.id IN (SELECT public.acct_supplier_bill_receipts(p.id))",
    )
    return entry, journal, source


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute("""
        ALTER TABLE accounting_payablematch ENABLE ROW LEVEL SECURITY;
        ALTER TABLE accounting_payablematch FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON accounting_payablematch
         USING (tenant_id=NULLIF(current_setting('tessuvra.tenant_id',true),'')::uuid)
         WITH CHECK (tenant_id=NULLIF(current_setting('tessuvra.tenant_id',true),'')::uuid);
        ALTER TABLE accounting_payablematch
         ADD CONSTRAINT supplier_match_company_fk FOREIGN KEY (company_id,tenant_id) REFERENCES foundation_company(id,tenant_id),
         ADD CONSTRAINT supplier_match_bill_fk FOREIGN KEY (bill_id,company_id,tenant_id) REFERENCES accounting_payableentry(id,company_id,tenant_id),
         ADD CONSTRAINT supplier_match_receipt_fk FOREIGN KEY (receipt_line_id,company_id,tenant_id) REFERENCES purchasing_receiptline(id,company_id,tenant_id)
    """)
    editor.execute(HELPERS, params=None)
    for sql in guards(True):
        editor.execute(sql, params=None)
    editor.execute(TRIGGERS, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in guards(False):
        editor.execute(sql, params=None)
    editor.execute("""
        DROP TRIGGER acct_payable_return_match ON purchasing_stockdocument;
        DROP TRIGGER acct_payable_match ON accounting_payablematch;
        DROP FUNCTION public.acct_supplier_return_match_fn();
        DROP FUNCTION public.acct_payable_match_fn();
        DROP FUNCTION public.acct_supplier_validate_matches(public.accounting_payableentry,date);
        DROP FUNCTION public.acct_supplier_has_later_matches(uuid);
        DROP FUNCTION public.acct_supplier_return_bill(uuid);
        DROP FUNCTION public.acct_supplier_bill_receipts(uuid);
        DROP FUNCTION public.acct_active_supplier_bill(public.accounting_payableentry);
        ALTER TABLE accounting_payablematch DROP CONSTRAINT supplier_match_receipt_fk,
         DROP CONSTRAINT supplier_match_bill_fk, DROP CONSTRAINT supplier_match_company_fk;
        DROP POLICY tenant_isolation ON accounting_payablematch;
        ALTER TABLE accounting_payablematch NO FORCE ROW LEVEL SECURITY;
        ALTER TABLE accounting_payablematch DISABLE ROW LEVEL SECURITY
    """)


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0016_supplier_invoice_matching"),
        ("purchasing", "0015_supplier_invoice_matching"),
    ]
    operations = [migrations.RunPython(protect, unprotect)]
