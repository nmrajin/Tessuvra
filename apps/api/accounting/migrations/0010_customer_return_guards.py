from importlib import import_module

from django.db import migrations

STOCK = import_module("accounting.migrations.0004_stock_valuation_guards")
RECEIVABLE = import_module("accounting.migrations.0008_receivable_guards")


def definition(module, name):
    start = module.SQL.index(f"CREATE FUNCTION public.{name}(")
    end = module.SQL.index("END $$;", start)
    return module.SQL[start : end + len("END $$;")].replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
    )


def replace_once(sql, old, new):
    assert sql.count(old) == 1, old
    return sql.replace(old, new, 1)


RETURN_COST = """
 ELSIF EXISTS (SELECT 1 FROM public.purchasing_stockdocumentline
               WHERE id=m.document_line_id AND document_kind='customer_return') THEN
  SELECT round(-v.value_delta*(coalesce(a.qty,0)+d.quantity)/issued.quantity,prec)
         -round(-v.value_delta*coalesce(a.qty,0)/issued.quantity,prec)
  INTO expected
  FROM public.purchasing_stockdocumentline d
  JOIN public.purchasing_stockdocumentline issued ON issued.id=d.dispatch_line_id
  JOIN public.purchasing_stockmovement original_move ON original_move.document_line_id=issued.id
       AND original_move.kind='stock_out'
  JOIN public.accounting_stockvalue v ON v.movement_id=original_move.id
  JOIN public.accounting_stockposting posted_cost ON posted_cost.id=v.posting_id AND posted_cost.finalized
  LEFT JOIN LATERAL (
   SELECT sum(prior.quantity) qty FROM public.purchasing_stockdocumentline prior
   JOIN public.purchasing_stockdocument h ON h.id=prior.document_id
   WHERE prior.dispatch_line_id=issued.id AND h.reversed_at IS NULL AND h.id<>d.document_id
  ) a ON true
  WHERE d.id=m.document_line_id AND m.kind='stock_in' AND m.quantity=d.quantity;
  IF NEW.value_delta IS DISTINCT FROM expected THEN
   RAISE EXCEPTION 'Customer return cost differs from dispatch allocation' USING ERRCODE='23514';
  END IF;"""

CREDIT_VALIDATION = """
  IF NEW.kind='credit' THEN
   IF NOT EXISTS (
      SELECT 1 FROM public.purchasing_stockdocument WHERE id=NEW.stock_return_id
      AND company_id=NEW.company_id AND kind='customer_return' AND reversed_at IS NULL
   ) OR (EXISTS (
      SELECT 1 FROM public.accounting_stockvaluationsetup WHERE company_id=NEW.company_id
   ) AND NOT EXISTS (
      SELECT 1 FROM public.accounting_stockposting
      WHERE document_id=NEW.stock_return_id AND NOT is_reversal AND finalized
   )) THEN RAISE EXCEPTION 'Credit requires a posted customer return' USING ERRCODE='23514'; END IF;
   SELECT count(*), sum(
     round(round(issued.quantity*ol.unit_price,places)*(coalesce(a.qty,0)+d.quantity)/issued.quantity,places)
     -round(round(issued.quantity*ol.unit_price,places)*coalesce(a.qty,0)/issued.quantity,places)
   ) INTO returned_lines, expected_credit
   FROM public.purchasing_stockdocumentline d
   JOIN public.purchasing_stockdocumentline issued ON issued.id=d.dispatch_line_id
   JOIN public.sales_salesfulfillment f ON f.stock_document_id=issued.document_id AND f.id=NEW.fulfillment_id
   JOIN public.sales_salesfulfillmentline fl ON fl.fulfillment_id=f.id
   JOIN public.sales_salesorderline ol ON ol.id=fl.order_line_id AND ol.item_id=issued.item_id
   JOIN public.purchasing_stockmovement m ON m.document_line_id=d.id AND m.kind='stock_in' AND m.quantity=d.quantity
   LEFT JOIN LATERAL (
    SELECT sum(prior.quantity) qty FROM public.purchasing_stockdocumentline prior
    JOIN public.purchasing_stockdocument h ON h.id=prior.document_id
    WHERE prior.dispatch_line_id=issued.id AND h.reversed_at IS NULL AND h.id<>d.document_id
   ) a ON true
   WHERE d.document_id=NEW.stock_return_id;
   IF returned_lines=0 OR returned_lines<>(
      SELECT count(*) FROM public.purchasing_stockdocumentline WHERE document_id=NEW.stock_return_id
   ) OR NEW.amount IS DISTINCT FROM expected_credit THEN
    RAISE EXCEPTION 'Credit does not match invoiced return quantities and prices' USING ERRCODE='23514';
   END IF;
   RETURN NEW;
  END IF;
"""

GUARDS = """
CREATE FUNCTION public.acct_customer_return_line_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE dispatch_qty numeric; previous_qty numeric; places integer;
BEGIN
 IF TG_OP<>'INSERT' THEN
  IF OLD.document_kind IN ('issue','customer_return') THEN
   PERFORM public.acct_company_lock(OLD.company_id);
  END IF;
  IF OLD.document_kind='customer_return' OR EXISTS (
      SELECT 1 FROM public.purchasing_stockdocumentline WHERE dispatch_line_id=OLD.id
  ) THEN RAISE EXCEPTION 'Customer return stock lines are retained' USING ERRCODE='23514'; END IF;
  IF TG_OP='DELETE' THEN RETURN OLD; END IF;
  IF NEW.document_kind='customer_return' THEN
   RAISE EXCEPTION 'Append customer return lines through their source' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF NEW.document_kind<>'customer_return' THEN RETURN NEW; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT d.quantity,u.decimal_places INTO dispatch_qty,places
 FROM public.purchasing_stockdocumentline d
 JOIN public.purchasing_stockdocument issue ON issue.id=d.document_id
 JOIN public.sales_salesfulfillment f ON f.stock_document_id=issue.id AND f.status='posted'
 JOIN public.masters_unit u ON u.id=d.unit_id
 WHERE d.id=NEW.dispatch_line_id AND issue.kind='issue' AND issue.reversed_at IS NULL
 AND d.company_id=NEW.company_id AND d.direction='out';
 SELECT coalesce(sum(d.quantity),0) INTO previous_qty FROM public.purchasing_stockdocumentline d
 JOIN public.purchasing_stockdocument doc ON doc.id=d.document_id
 WHERE d.dispatch_line_id=NEW.dispatch_line_id AND doc.reversed_at IS NULL;
 IF dispatch_qty IS NULL OR NEW.quantity::text='NaN' OR NEW.quantity<>round(NEW.quantity,places)
    OR previous_qty+NEW.quantity>dispatch_qty
    OR EXISTS (SELECT 1 FROM public.accounting_receivableentry WHERE stock_return_id=NEW.document_id)
    OR EXISTS (SELECT 1 FROM public.accounting_stockposting WHERE document_id=NEW.document_id AND finalized)
    OR EXISTS (SELECT 1 FROM public.purchasing_stockdocument WHERE id=NEW.document_id AND reversed_at IS NOT NULL) THEN
  RAISE EXCEPTION 'Invalid customer return line or quantity exceeds dispatch' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_customer_return_stock_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF OLD.kind='customer_return' THEN
  PERFORM public.acct_company_lock(OLD.company_id);
  IF (to_jsonb(OLD)-ARRAY['reversed_at','reversed_by_id','reversal_reason','is_reversed','version'])
     IS DISTINCT FROM (to_jsonb(NEW)-ARRAY['reversed_at','reversed_by_id','reversal_reason','is_reversed','version'])
     OR OLD.reversed_at IS NOT NULL OR NEW.reversed_at IS NULL OR NEW.version<>OLD.version+1
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry p
        WHERE p.stock_return_id=OLD.id AND p.reverses_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id))
  THEN RAISE EXCEPTION 'Correct the linked customer credit before reversing stock' USING ERRCODE='23514';
  END IF;
 ELSIF OLD.kind='issue' AND OLD.reversed_at IS NULL AND NEW.reversed_at IS NOT NULL THEN
  PERFORM public.acct_company_lock(OLD.company_id);
  IF EXISTS (
     SELECT 1 FROM public.purchasing_stockdocumentline dispatched
     JOIN public.purchasing_stockdocumentline returned ON returned.dispatch_line_id=dispatched.id
     JOIN public.purchasing_stockdocument doc ON doc.id=returned.document_id
     WHERE dispatched.document_id=OLD.id AND doc.reversed_at IS NULL
  ) THEN RAISE EXCEPTION 'Reverse customer returns before correcting dispatch' USING ERRCODE='23514'; END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE TRIGGER acct_customer_return_line BEFORE INSERT OR UPDATE OR DELETE ON public.purchasing_stockdocumentline
FOR EACH ROW EXECUTE FUNCTION public.acct_customer_return_line_fn();
CREATE TRIGGER acct_customer_return_stock BEFORE UPDATE ON public.purchasing_stockdocument
FOR EACH ROW EXECUTE FUNCTION public.acct_customer_return_stock_fn();
"""


def functions(updated):
    validate_stock = definition(STOCK, "acct_validate_stock")
    value = definition(STOCK, "acct_stock_value_guard_fn")
    entry = definition(RECEIVABLE, "acct_receivable_entry_fn")
    journal = definition(RECEIVABLE, "acct_receivable_journal_fn")
    if updated:
        validate_stock = replace_once(
            validate_stock,
            "WHEN kind='issue' THEN -inv",
            "WHEN kind IN ('issue','customer_return') THEN -inv",
        )
        value = replace_once(
            value,
            "\n ELSE\n  SELECT -sv.value_delta",
            RETURN_COST + "\n ELSE\n  SELECT -sv.value_delta",
        )
        entry = replace_once(
            entry,
            "open_balance numeric;",
            "open_balance numeric; returned_lines integer; expected_credit numeric;",
        )
        entry = replace_once(
            entry,
            "NEW.amount,NEW.reference,NEW.due_date)",
            "NEW.amount,NEW.reference,NEW.due_date,NEW.stock_return_id)",
        )
        entry = replace_once(
            entry,
            "source.amount,source.reference,source.due_date)",
            "source.amount,source.reference,source.due_date,source.stock_return_id)",
        )
        entry = replace_once(
            entry,
            "     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry p\n        WHERE p.invoice_id=source.id",
            """     OR (source.kind='credit' AND EXISTS (
        SELECT 1 FROM public.accounting_receivableentry p
        WHERE p.invoice_id=source.invoice_id AND p.kind='credit' AND p.reverses_id IS NULL
        AND (p.created_at,p.id)>(source.created_at,source.id)
        AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)
     ))
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry p
        WHERE p.invoice_id=source.id""",
        )
        entry = replace_once(
            entry,
            "  SELECT source.amount-COALESCE",
            CREDIT_VALIDATION + "  SELECT source.amount-COALESCE",
        )
        journal = replace_once(
            journal,
            "THEN s.receivable_account_id ELSE s.bank_account_id END",
            "THEN s.receivable_account_id WHEN p.kind='credit' THEN s.revenue_account_id ELSE s.bank_account_id END",
        )
    return (validate_stock, value, entry, journal)


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(
        """
        ALTER TABLE purchasing_stockdocumentline ADD CONSTRAINT customer_return_dispatch_scope_fk
        FOREIGN KEY (dispatch_line_id,warehouse_id,item_id,unit_id,company_id,tenant_id)
        REFERENCES purchasing_stockdocumentline(id,warehouse_id,item_id,unit_id,company_id,tenant_id);
        ALTER TABLE accounting_receivableentry ADD CONSTRAINT receivable_return_scope_fk
        FOREIGN KEY (stock_return_id,company_id,tenant_id)
        REFERENCES purchasing_stockdocument(id,company_id,tenant_id);
    """,
        params=None,
    )
    for sql in functions(True):
        editor.execute(sql, params=None)
    editor.execute(GUARDS, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(
        """
        DROP TRIGGER acct_customer_return_line ON purchasing_stockdocumentline;
        DROP TRIGGER acct_customer_return_stock ON purchasing_stockdocument;
        DROP FUNCTION public.acct_customer_return_line_fn();
        DROP FUNCTION public.acct_customer_return_stock_fn();
        ALTER TABLE accounting_receivableentry DROP CONSTRAINT receivable_return_scope_fk;
        ALTER TABLE purchasing_stockdocumentline DROP CONSTRAINT customer_return_dispatch_scope_fk;
    """,
        params=None,
    )
    for sql in functions(False):
        editor.execute(sql, params=None)


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0009_remove_receivableentry_receivable_source_kind_and_more"),
        ("purchasing", "0012_remove_documentcounter_procurement_counter_kind_and_more"),
    ]
    operations = [migrations.RunPython(protect, unprotect)]
