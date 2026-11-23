from importlib import import_module

from django.db import migrations

RETURNS = import_module("accounting.migrations.0010_customer_return_guards")

SQL = """
CREATE FUNCTION public.acct_stock_correction_header_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE valued boolean;
BEGIN
 IF TG_OP='DELETE' THEN
  IF OLD.kind IN ('opening','count') THEN
   RAISE EXCEPTION 'Stock corrections are retained' USING ERRCODE='23514';
  END IF;
  RETURN OLD;
 END IF;
 IF TG_OP='UPDATE' THEN
  IF OLD.kind IN ('opening','count') THEN
   PERFORM public.acct_company_lock(OLD.company_id);
   IF OLD.reversed_at IS NOT NULL OR NEW.reversed_at IS NULL OR NEW.reversed_by_id IS NULL
      OR btrim(NEW.reversal_reason)='' OR NEW.version<>OLD.version+1
      OR (to_jsonb(OLD)-ARRAY['reversed_at','reversed_by_id','reversal_reason','is_reversed','version'])
         IS DISTINCT FROM
         (to_jsonb(NEW)-ARRAY['reversed_at','reversed_by_id','reversal_reason','is_reversed','version'])
   THEN RAISE EXCEPTION 'Stock corrections only allow a linked reversal' USING ERRCODE='23514'; END IF;
   IF EXISTS (
    SELECT 1 FROM public.purchasing_stockdocumentline line
    JOIN public.purchasing_stockmovement orig ON orig.document_line_id=line.id
      AND orig.kind IN ('stock_in','stock_out')
    JOIN public.purchasing_stockmovement m ON m.company_id=orig.company_id
      AND m.warehouse_id=orig.warehouse_id AND m.item_id=orig.item_id
      AND (m.occurred_at,m.id)>(orig.occurred_at,orig.id)
    LEFT JOIN public.purchasing_stockdocumentline ml ON ml.id=m.document_line_id
    LEFT JOIN public.purchasing_stockdocument doc ON doc.id=ml.document_id
    LEFT JOIN public.purchasing_receiptline rl ON rl.id=m.receipt_line_id
    LEFT JOIN public.purchasing_goodsreceipt receipt ON receipt.id=rl.receipt_id
    WHERE line.document_id=OLD.id AND (
     (doc.id IS NOT NULL AND doc.id<>OLD.id AND doc.reversed_at IS NULL)
     OR (receipt.id IS NOT NULL AND receipt.reversed_at IS NULL)
    )
   ) THEN RAISE EXCEPTION 'Reverse later active movements before correcting stock' USING ERRCODE='23514'; END IF;
  ELSIF NEW.kind IN ('opening','count') THEN
   RAISE EXCEPTION 'Stock corrections must be new documents' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF NEW.kind NOT IN ('opening','count') THEN RETURN NEW; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT EXISTS (SELECT 1 FROM public.accounting_stockvaluationsetup WHERE company_id=NEW.company_id) INTO valued;
 IF NEW.reversed_at IS NOT NULL OR NEW.reversed_by_id IS NOT NULL OR NEW.reversal_reason<>''
    OR NEW.version<>1 OR btrim(NEW.reason)=''
    OR (NEW.offset_account_id IS NOT NULL) IS DISTINCT FROM (NEW.kind='opening' AND valued)
    OR (NEW.offset_account_id IS NOT NULL AND NOT EXISTS (
     SELECT 1 FROM public.accounting_account
     WHERE id=NEW.offset_account_id AND company_id=NEW.company_id AND kind='equity' AND is_active
    ))
 THEN RAISE EXCEPTION 'Invalid stock correction or opening equity account' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_stock_correction_line_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE actual numeric; delta numeric; places integer; precision integer;
BEGIN
 IF TG_OP<>'INSERT' THEN
  IF OLD.document_kind IN ('opening','count') THEN
   RAISE EXCEPTION 'Stock correction lines are retained' USING ERRCODE='23514';
  END IF;
  IF TG_OP='DELETE' THEN RETURN OLD; END IF;
  IF NEW.document_kind IN ('opening','count') THEN
   RAISE EXCEPTION 'Stock correction lines must be new' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF NEW.document_kind NOT IN ('opening','count') THEN RETURN NEW; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT u.decimal_places INTO places FROM public.masters_item i
 JOIN public.masters_unit u ON u.id=i.base_unit_id AND u.is_active
 JOIN public.purchasing_warehouse w ON w.id=NEW.warehouse_id AND w.is_active
 WHERE i.id=NEW.item_id AND i.is_active AND i.kind='stock' AND u.id=NEW.unit_id;
 IF places IS NULL OR NEW.quantity::text='NaN' OR NEW.counted_quantity::text='NaN'
    OR EXISTS (
     SELECT 1 FROM public.purchasing_stockdocumentline line
     WHERE line.document_id=NEW.document_id AND (line.item_id=NEW.item_id OR line.warehouse_id<>NEW.warehouse_id)
    )
    OR EXISTS (
     SELECT 1 FROM public.purchasing_stockdocumentline line
     JOIN public.purchasing_stockmovement m ON m.document_line_id=line.id
     WHERE line.document_id=NEW.document_id
    )
 THEN RAISE EXCEPTION 'Invalid stock correction item, unit or document' USING ERRCODE='23514'; END IF;
 actual := public.sales_on_hand(NEW.company_id,NEW.warehouse_id,NEW.item_id);
 delta := NEW.counted_quantity-actual;
 IF NEW.on_hand_before IS DISTINCT FROM actual OR NEW.counted_quantity<>round(NEW.counted_quantity,places)
    OR NEW.quantity<>abs(delta) OR (delta>0) IS DISTINCT FROM (NEW.direction='in')
    OR (delta<0 AND NEW.counted_quantity<public.sales_reserved_stock(NEW.company_id,NEW.warehouse_id,NEW.item_id))
 THEN RAISE EXCEPTION 'Stock correction differs from the counted balance or uses reserved stock' USING ERRCODE='23514'; END IF;
 IF NEW.document_kind='opening' AND (actual<>0 OR EXISTS (
  SELECT 1 FROM public.purchasing_stockmovement m
  LEFT JOIN public.purchasing_stockdocumentline ml ON ml.id=m.document_line_id
  LEFT JOIN public.purchasing_stockdocument doc ON doc.id=ml.document_id
  WHERE m.company_id=NEW.company_id AND m.warehouse_id=NEW.warehouse_id AND m.item_id=NEW.item_id
    AND (doc.kind IS DISTINCT FROM 'opening' OR doc.reversed_at IS NULL)
 )) THEN RAISE EXCEPTION 'Opening stock requires a warehouse item without earlier activity' USING ERRCODE='23514'; END IF;
 SELECT l.decimal_places INTO precision FROM public.accounting_stockvaluationsetup s
 JOIN public.accounting_ledgersetup l ON l.id=s.ledger_id WHERE s.company_id=NEW.company_id;
 IF (NEW.entered_value IS NOT NULL) IS DISTINCT FROM (precision IS NOT NULL AND actual=0 AND delta>0)
    OR NEW.entered_value::text='NaN' OR NEW.entered_value<>round(NEW.entered_value,precision)
 THEN RAISE EXCEPTION 'Invalid entered stock value' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_stock_correction_movement_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE line public.purchasing_stockdocumentline%ROWTYPE; doc public.purchasing_stockdocument%ROWTYPE;
 original_kind text; original_qty numeric;
BEGIN
 IF TG_OP<>'INSERT' THEN
  IF EXISTS (SELECT 1 FROM public.purchasing_stockdocumentline
     WHERE id=OLD.document_line_id AND document_kind IN ('opening','count'))
  THEN RAISE EXCEPTION 'Stock correction movements are retained' USING ERRCODE='23514'; END IF;
  IF TG_OP='DELETE' THEN RETURN OLD; END IF;
 END IF;
 SELECT * INTO line FROM public.purchasing_stockdocumentline
 WHERE id=NEW.document_line_id AND document_kind IN ('opening','count');
 IF NOT FOUND THEN RETURN NEW; END IF;
 IF TG_OP='UPDATE' THEN RAISE EXCEPTION 'Stock correction movements must be new' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT * INTO STRICT doc FROM public.purchasing_stockdocument WHERE id=line.document_id;
 original_kind := CASE WHEN line.direction='in' THEN 'stock_in' ELSE 'stock_out' END;
 original_qty := CASE WHEN line.direction='in' THEN line.quantity ELSE -line.quantity END;
 IF doc.reversed_at IS NOT NULL OR NOT (
  (NEW.kind=original_kind AND NEW.quantity=original_qty AND NEW.actor_id=doc.created_by_id
   AND public.sales_on_hand(NEW.company_id,NEW.warehouse_id,NEW.item_id)=line.on_hand_before)
  OR (NEW.kind=CASE WHEN line.direction='in' THEN 'undo_out' ELSE 'undo_in' END
      AND NEW.quantity=-original_qty
      AND EXISTS (SELECT 1 FROM public.purchasing_stockmovement m WHERE m.document_line_id=line.id AND m.kind=original_kind)
      AND (NEW.quantity>0 OR
       public.sales_on_hand(NEW.company_id,NEW.warehouse_id,NEW.item_id)+NEW.quantity
       >=public.sales_reserved_stock(NEW.company_id,NEW.warehouse_id,NEW.item_id)))
 ) THEN RAISE EXCEPTION 'Stock movement differs from its correction line' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_stock_correction_commit_fn() RETURNS trigger LANGUAGE plpgsql
SET tessuvra.tenant_id TO '' AS $$
DECLARE target_doc uuid; doc public.purchasing_stockdocument%ROWTYPE;
BEGIN
 PERFORM set_config('tessuvra.tenant_id',NEW.tenant_id::text,true);
 IF TG_TABLE_NAME='purchasing_stockdocument' THEN
  target_doc := NEW.id;
 ELSE
  SELECT l.document_id INTO target_doc FROM public.purchasing_stockdocumentline l
  WHERE l.id=NEW.document_line_id AND l.document_kind IN ('opening','count');
  IF target_doc IS NULL THEN RETURN NULL; END IF;
 END IF;
 SELECT * INTO STRICT doc FROM public.purchasing_stockdocument WHERE id=target_doc;
 IF NOT EXISTS (SELECT 1 FROM public.purchasing_stockdocumentline WHERE document_id=doc.id)
    OR EXISTS (
     SELECT 1 FROM public.purchasing_stockdocumentline l
     WHERE l.document_id=doc.id AND (
      NOT EXISTS (SELECT 1 FROM public.purchasing_stockmovement m
          WHERE m.document_line_id=l.id AND m.kind IN ('stock_in','stock_out'))
      OR (doc.reversed_at IS NOT NULL) IS DISTINCT FROM EXISTS (
       SELECT 1 FROM public.purchasing_stockmovement m
       WHERE m.document_line_id=l.id AND m.kind IN ('undo_in','undo_out')
         AND m.actor_id=doc.reversed_by_id
      )
      OR (doc.reversed_at IS NULL AND EXISTS (
       SELECT 1 FROM public.purchasing_stockmovement m
       WHERE m.document_line_id=l.id AND m.kind IN ('undo_in','undo_out')
      ))
     )
    )
    OR (EXISTS (SELECT 1 FROM public.accounting_stockvaluationsetup WHERE company_id=doc.company_id)
     AND (
      NOT EXISTS (SELECT 1 FROM public.accounting_stockposting WHERE document_id=doc.id AND finalized AND NOT is_reversal)
      OR (doc.reversed_at IS NOT NULL AND NOT EXISTS (
       SELECT 1 FROM public.accounting_stockposting WHERE document_id=doc.id AND finalized AND is_reversal
      ))
     )
    )
 THEN RAISE EXCEPTION 'Stock corrections require matching movements and valuation' USING ERRCODE='23514'; END IF;
 RETURN NULL;
END $$;

CREATE TRIGGER acct_stock_correction_header BEFORE INSERT OR UPDATE OR DELETE ON public.purchasing_stockdocument
FOR EACH ROW EXECUTE FUNCTION public.acct_stock_correction_header_fn();
CREATE TRIGGER acct_stock_correction_line BEFORE INSERT OR UPDATE OR DELETE ON public.purchasing_stockdocumentline
FOR EACH ROW EXECUTE FUNCTION public.acct_stock_correction_line_fn();
CREATE TRIGGER acct_stock_correction_move BEFORE INSERT OR UPDATE OR DELETE ON public.purchasing_stockmovement
FOR EACH ROW EXECUTE FUNCTION public.acct_stock_correction_movement_fn();
CREATE CONSTRAINT TRIGGER acct_stock_correction_commit AFTER INSERT OR UPDATE ON public.purchasing_stockdocument
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.kind IN ('opening','count'))
EXECUTE FUNCTION public.acct_stock_correction_commit_fn();
CREATE CONSTRAINT TRIGGER acct_stock_correction_undo AFTER INSERT ON public.purchasing_stockmovement
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.kind IN ('undo_in','undo_out'))
EXECUTE FUNCTION public.acct_stock_correction_commit_fn();
"""

ADDED_VALUE = """
 ELSIF EXISTS (
  SELECT 1 FROM public.purchasing_stockdocumentline WHERE id=m.document_line_id AND document_kind IN ('opening','count')
 ) THEN
  SELECT CASE WHEN q=0 THEN entered_value ELSE round(v*m.quantity/q,prec) END INTO expected
  FROM public.purchasing_stockdocumentline WHERE id=m.document_line_id AND on_hand_before=q;
  IF NEW.value_delta IS DISTINCT FROM expected THEN
   RAISE EXCEPTION 'Stock correction value differs from the count or opening value' USING ERRCODE='23514';
  END IF;"""

TRIGGERS = (
    ("acct_stock_correction_header", "purchasing_stockdocument"),
    ("acct_stock_correction_line", "purchasing_stockdocumentline"),
    ("acct_stock_correction_move", "purchasing_stockmovement"),
    ("acct_stock_correction_commit", "purchasing_stockdocument"),
    ("acct_stock_correction_undo", "purchasing_stockmovement"),
)


def guards(updated):
    validate, value, _, _ = RETURNS.functions(True)
    if updated:
        validate = RETURNS.replace_once(
            validate,
            "kind IN ('issue','customer_return') THEN -inv",
            "kind IN ('issue','customer_return','count') THEN -inv",
        )
        validate = RETURNS.replace_once(
            validate,
            "   ), actuals AS",
            """    UNION ALL
    SELECT d.offset_account_id, -inv FROM public.purchasing_stockdocument d WHERE d.id=p.document_id AND d.kind='opening'
   ), actuals AS""",
        )
        value = RETURNS.replace_once(
            value,
            "\n ELSE\n  SELECT -sv.value_delta",
            ADDED_VALUE + "\n ELSE\n  SELECT -sv.value_delta",
        )
    return validate, value


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute("""
        ALTER TABLE purchasing_stockdocument ADD CONSTRAINT stock_opening_offset_scope_fk
        FOREIGN KEY (offset_account_id,company_id,tenant_id) REFERENCES accounting_account(id,company_id,tenant_id)
    """)
    for sql in guards(True):
        editor.execute(sql, params=None)
    editor.execute(SQL, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for trigger, table in reversed(TRIGGERS):
        editor.execute(f"DROP TRIGGER {trigger} ON {table}")
    for function in ("commit", "movement", "line", "header"):
        editor.execute(f"DROP FUNCTION public.acct_stock_correction_{function}_fn()")
    for sql in guards(False):
        editor.execute(sql, params=None)
    editor.execute(
        "ALTER TABLE purchasing_stockdocument DROP CONSTRAINT stock_opening_offset_scope_fk"
    )


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0012_credit_settlement_guards"),
        ("purchasing", "0014_stock_opening_and_counts"),
        ("sales", "0006_reservation_guards"),
    ]
    operations = [migrations.RunPython(protect, unprotect)]
