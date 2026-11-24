from importlib import import_module

from django.db import migrations

ORIGINAL = import_module("accounting.migrations.0004_stock_valuation_guards")
CORRECTIONS = import_module("accounting.migrations.0013_stock_correction_guards")
RETURNS = CORRECTIONS.RETURNS

CUTOVER = """
CREATE FUNCTION public.acct_validate_cutover(target bigint, require_posted boolean)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE p public.accounting_stockposting%ROWTYPE; s public.accounting_stockvaluationsetup%ROWTYPE;
 expected numeric; existing numeric; delta numeric;
BEGIN
 SELECT * INTO STRICT p FROM public.accounting_stockposting WHERE id=target;
 SELECT * INTO STRICT s FROM public.accounting_stockvaluationsetup WHERE id=p.setup_id;
 IF NOT s.historical OR p.clearing_delta<>0 OR NOT EXISTS (
  SELECT 1 FROM public.accounting_account WHERE id=p.cutover_offset_id
    AND company_id=p.company_id AND tenant_id=p.tenant_id AND kind='equity' AND is_active
 ) OR NOT EXISTS (
  SELECT 1 FROM public.accounting_accountingperiod WHERE company_id=p.company_id
    AND p.posting_date BETWEEN starts_on AND ends_on AND NOT is_closed
 ) THEN RAISE EXCEPTION 'Invalid inventory valuation cutover' USING ERRCODE='23514'; END IF;
 IF EXISTS (
  WITH live AS (
   SELECT warehouse_id,item_id,sum(quantity) AS qty FROM public.purchasing_stockmovement
   WHERE company_id=p.company_id GROUP BY warehouse_id,item_id HAVING sum(quantity)<>0
  ), seeded AS (
   SELECT warehouse_id,item_id,quantity_after AS qty FROM public.accounting_stockvalue
   WHERE posting_id=p.id
  )
  SELECT 1 FROM live FULL JOIN seeded USING (warehouse_id,item_id)
  WHERE live.qty IS DISTINCT FROM seeded.qty
 ) THEN RAISE EXCEPTION 'Cutover must value every live warehouse balance' USING ERRCODE='23514'; END IF;
 SELECT coalesce(sum(value_after),0) INTO expected FROM public.accounting_stockvalue WHERE posting_id=p.id;
 SELECT coalesce(sum(l.debit-l.credit),0) INTO existing
 FROM public.accounting_journalline l JOIN public.accounting_journalentry j ON j.id=l.journal_id
 WHERE l.company_id=p.company_id AND l.account_id=s.inventory_account_id
  AND j.status='posted' AND j.entry_date<=p.posting_date AND j.id IS DISTINCT FROM p.journal_id;
 delta := expected-existing;
 IF delta=0 AND p.journal_id IS NULL THEN RETURN; END IF;
 IF delta=0 OR NOT EXISTS (
  SELECT 1 FROM public.accounting_journalentry j WHERE j.id=p.journal_id
     AND j.origin='stock' AND j.ledger_id=s.ledger_id AND j.entry_date=p.posting_date
     AND j.reference=p.cutover_reference AND j.reverses_id IS NULL
     AND (NOT require_posted OR j.status='posted')
 ) OR (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=p.journal_id)<>2
 OR NOT EXISTS (
  SELECT 1 FROM public.accounting_journalline WHERE journal_id=p.journal_id
     AND account_id=s.inventory_account_id AND debit-credit=delta
 ) OR NOT EXISTS (
  SELECT 1 FROM public.accounting_journalline WHERE journal_id=p.journal_id
     AND account_id=p.cutover_offset_id AND debit-credit=-delta
 ) THEN RAISE EXCEPTION 'Cutover journal must reconcile the inventory control account' USING ERRCODE='23514'; END IF;
END $$;

CREATE FUNCTION public.acct_cutover_commit_fn() RETURNS trigger LANGUAGE plpgsql
SET tessuvra.tenant_id TO '' AS $$
BEGIN
 PERFORM set_config('tessuvra.tenant_id',NEW.tenant_id::text,true);
 IF NOT EXISTS (
  SELECT 1 FROM public.accounting_stockposting WHERE setup_id=NEW.id AND is_cutover AND finalized
 ) THEN RAISE EXCEPTION 'Historical valuation requires a finalized cutover' USING ERRCODE='23514'; END IF;
 RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER acct_cutover_commit AFTER INSERT ON public.accounting_stockvaluationsetup
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.historical)
EXECUTE FUNCTION public.acct_cutover_commit_fn();
"""

SEED_VALUE = """
 IF p.is_cutover THEN
  SELECT l.decimal_places INTO prec FROM public.accounting_stockvaluationsetup s
  JOIN public.accounting_ledgersetup l ON l.id=s.ledger_id WHERE s.id=p.setup_id;
  IF NEW.movement_id IS NOT NULL OR NEW.quantity_after<=0 OR NEW.value_after<>NEW.value_delta
     OR NEW.value_after<>round(NEW.value_after,prec)
     OR NEW.quantity_after IS DISTINCT FROM (
      SELECT sum(quantity) FROM public.purchasing_stockmovement WHERE company_id=NEW.company_id
        AND warehouse_id=NEW.warehouse_id AND item_id=NEW.item_id
     ) THEN RAISE EXCEPTION 'Invalid cutover quantity or value' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
 IF NEW.movement_id IS NULL THEN
  RAISE EXCEPTION 'Only cutover values can exist without stock movements' USING ERRCODE='23514';
 END IF;
"""

INSERT_MOVEMENT = """
 IF TG_OP='INSERT' THEN
  PERFORM public.acct_company_lock(NEW.company_id);
  IF NEW.kind IN ('reversal','undo_out','undo_in') AND EXISTS (
   SELECT 1 FROM public.accounting_stockvaluationsetup WHERE company_id=NEW.company_id AND historical
  ) AND NOT EXISTS (
   SELECT 1 FROM public.purchasing_stockmovement m
   JOIN public.accounting_stockvalue v ON v.movement_id=m.id
   WHERE m.company_id=NEW.company_id AND (
    (NEW.receipt_line_id IS NOT NULL AND m.receipt_line_id=NEW.receipt_line_id AND m.kind='receipt')
    OR (NEW.document_line_id IS NOT NULL AND m.document_line_id=NEW.document_line_id
      AND m.kind IN ('stock_in','stock_out'))
   )
  ) THEN RAISE EXCEPTION 'Cannot reverse an unvalued movement after cutover' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
"""


def guards(updated):
    validate, value = CORRECTIONS.guards(True)
    setup = RETURNS.definition(ORIGINAL, "acct_stock_setup_guard_fn")
    posting = RETURNS.definition(ORIGINAL, "acct_stock_posting_guard_fn")
    movement = RETURNS.definition(ORIGINAL, "acct_stock_movement_guard_fn")
    correction = RETURNS.definition(CORRECTIONS, "acct_stock_correction_commit_fn")
    if updated:
        replace = RETURNS.replace_once
        setup = replace(
            setup,
            "IF EXISTS (SELECT 1 FROM public.purchasing_stockmovement WHERE company_id=NEW.company_id)",
            "IF NEW.historical IS DISTINCT FROM EXISTS (SELECT 1 FROM public.purchasing_stockmovement WHERE company_id=NEW.company_id)",
        )
        validate = replace(
            validate,
            " IF p.receipt_id IS NOT NULL THEN kind=",
            " IF p.is_cutover THEN PERFORM public.acct_validate_cutover(target,require_posted); RETURN; END IF;\n IF p.receipt_id IS NOT NULL THEN kind=",
        )
        value = replace(
            value, " SELECT * INTO STRICT m FROM", SEED_VALUE + " SELECT * INTO STRICT m FROM"
        )
        posting = replace(
            posting,
            "  IF NEW.finalized THEN RAISE",
            """  IF NOT NEW.is_cutover AND EXISTS (
    SELECT 1 FROM public.accounting_stockvaluationsetup WHERE id=NEW.setup_id AND historical
  ) AND NOT EXISTS (
    SELECT 1 FROM public.accounting_stockposting WHERE setup_id=NEW.setup_id AND is_cutover AND finalized
  ) THEN RAISE EXCEPTION 'Finalize historical valuation before posting new stock' USING ERRCODE='23514'; END IF;
  IF NEW.finalized THEN RAISE""",
        )
        movement = replace(
            movement,
            " PERFORM public.acct_company_lock(OLD.company_id);",
            INSERT_MOVEMENT
            + """ PERFORM public.acct_company_lock(OLD.company_id);
 IF EXISTS (
  SELECT 1 FROM public.accounting_stockvaluationsetup WHERE company_id=OLD.company_id AND historical
 ) THEN RAISE EXCEPTION 'Cutover stock history is immutable' USING ERRCODE='23514'; END IF;
""",
        )
        correction = replace(
            correction,
            "public.accounting_stockvaluationsetup WHERE company_id=doc.company_id)",
            """public.accounting_stockvaluationsetup s WHERE s.company_id=doc.company_id
      AND (NOT s.historical OR s.created_at<=doc.created_at OR s.created_at<=doc.reversed_at))""",
        )
    return validate, value, setup, posting, movement, correction


def movement_trigger(editor, updated):
    editor.execute("DROP TRIGGER acct_stock_movement_guard ON purchasing_stockmovement")
    events = "INSERT OR UPDATE OR DELETE" if updated else "UPDATE OR DELETE"
    editor.execute(
        f"CREATE TRIGGER acct_stock_movement_guard BEFORE {events} ON public.purchasing_stockmovement "
        "FOR EACH ROW EXECUTE FUNCTION public.acct_stock_movement_guard_fn()"
    )


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute("""
        ALTER TABLE accounting_stockposting ADD CONSTRAINT stock_cutover_offset_scope_fk
        FOREIGN KEY (cutover_offset_id,company_id,tenant_id) REFERENCES accounting_account(id,company_id,tenant_id)
    """)
    editor.execute(CUTOVER, params=None)
    for sql in guards(True):
        editor.execute(sql, params=None)
    movement_trigger(editor, True)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in guards(False):
        editor.execute(sql, params=None)
    movement_trigger(editor, False)
    editor.execute("""
        DROP TRIGGER acct_cutover_commit ON accounting_stockvaluationsetup;
        DROP FUNCTION public.acct_cutover_commit_fn();
        DROP FUNCTION public.acct_validate_cutover(bigint,boolean);
        ALTER TABLE accounting_stockposting DROP CONSTRAINT stock_cutover_offset_scope_fk
    """)


class Migration(migrations.Migration):
    dependencies = [("accounting", "0014_historical_valuation_cutover")]
    operations = [migrations.RunPython(protect, unprotect)]
