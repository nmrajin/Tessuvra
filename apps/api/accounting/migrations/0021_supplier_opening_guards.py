from importlib import import_module

from django.db import migrations

CREDITS = import_module("accounting.migrations.0019_supplier_credit_guards")
replace = CREDITS.replace

OPENING = """
CREATE FUNCTION public.acct_payable_opening_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE places integer; control uuid;
BEGIN
 IF TG_OP<>'INSERT' THEN
  RAISE EXCEPTION 'Supplier opening batches are immutable' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT s.payable_account_id,l.decimal_places INTO control,places
 FROM public.accounting_payablesetup s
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
   ) THEN RAISE EXCEPTION 'Invalid supplier opening date, total or equity offset' USING ERRCODE='23514'; END IF;
 IF EXISTS (
   SELECT 1 FROM public.accounting_payableentry p WHERE p.company_id=NEW.company_id
  ) OR EXISTS (
   SELECT 1 FROM public.accounting_journalline l
   JOIN public.accounting_journalentry j ON j.id=l.journal_id AND j.status='posted'
   WHERE l.company_id=NEW.company_id AND l.account_id=control
  ) THEN RAISE EXCEPTION 'Supplier opening requires a fresh payable control account' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_payable_opening_commit_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE previous text := current_setting('tessuvra.tenant_id',true);
BEGIN
 PERFORM set_config('tessuvra.tenant_id',NEW.tenant_id::text,true);
 IF (
   SELECT count(*)<>NEW.invoice_count OR coalesce(sum(p.amount),0)<>NEW.control_total
   FROM public.accounting_payableentry p
   JOIN public.accounting_journalentry j ON j.id=p.journal_id AND j.status='posted'
   WHERE p.opening_id=NEW.id AND p.reverses_id IS NULL
  ) THEN RAISE EXCEPTION 'Posted invoices must match the supplier opening batch totals' USING ERRCODE='23514'; END IF;
 PERFORM set_config('tessuvra.tenant_id',coalesce(previous,''),true);
 RETURN NEW;
END $$;

CREATE TRIGGER acct_payable_opening BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_payableopening
FOR EACH ROW EXECUTE FUNCTION public.acct_payable_opening_fn();
CREATE CONSTRAINT TRIGGER acct_payable_opening_commit AFTER INSERT ON public.accounting_payableopening
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.acct_payable_opening_commit_fn();
"""

DATES = """
CREATE FUNCTION public.acct_supplier_bill_dates(
 p public.accounting_payableentry, posting_date date
) RETURNS void LANGUAGE plpgsql AS $$
DECLARE refs uuid[] := ARRAY[p.bill_id,p.target_bill_id,
                            CASE WHEN p.kind='bill' THEN p.reverses_id END];
BEGIN
 IF EXISTS (
   SELECT 1 FROM public.accounting_payableentry e
   JOIN public.accounting_journalentry j ON e.journal_id=j.id AND j.status='posted'
   WHERE e.company_id=p.company_id AND j.entry_date>posting_date
   AND (e.id=ANY(refs) OR e.bill_id=ANY(refs) OR e.target_bill_id=ANY(refs) OR e.reverses_id=ANY(refs))
 ) THEN RAISE EXCEPTION 'Supplier posting dates cannot move backwards for these bills' USING ERRCODE='23514'; END IF;
END $$;
"""

OPENING_ENTRY = """
  IF NEW.opening_id IS NOT NULL THEN
   IF NOT EXISTS (
    SELECT 1 FROM public.accounting_payableopening b
    JOIN public.masters_partner mp ON mp.id=NEW.supplier_id AND mp.company_id=NEW.company_id
    WHERE b.id=NEW.opening_id AND b.company_id=NEW.company_id AND b.setup_id=NEW.setup_id
      AND b.created_by_id=NEW.created_by_id AND b.entry_date=j.entry_date
      AND mp.is_active AND mp.is_supplier AND mp.name=NEW.supplier_name
      AND (SELECT count(*) FROM public.accounting_payableentry e
           WHERE e.opening_id=b.id AND e.reverses_id IS NULL)<b.invoice_count
   ) THEN RAISE EXCEPTION 'Invalid or completed supplier opening batch' USING ERRCODE='23514'; END IF;
   RETURN NEW;
  END IF;"""

OPENING_JOURNAL = """
 IF p.opening_id IS NOT NULL THEN
  IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
     OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      JOIN public.accounting_payableopening b ON b.id=p.opening_id
      JOIN public.accounting_account a ON a.id=b.offset_account_id AND a.kind='equity' AND a.is_active
      WHERE l.journal_id=NEW.id AND l.account_id=b.offset_account_id
        AND l.debit=p.amount AND l.credit=0 AND b.entry_date=NEW.entry_date
     ) OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      WHERE l.journal_id=NEW.id AND l.account_id=s.payable_account_id AND l.credit=p.amount AND l.debit=0
     )
  THEN RAISE EXCEPTION 'Supplier opening journal requires the declared equity and payable accounts' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
"""


def guards(updated):
    entry, journal = CREDITS.guards(True)
    settlement = CREDITS.SETTLEMENT.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
    if not updated:
        return entry, journal, settlement
    for row in ("NEW", "source"):
        entry = replace(
            entry,
            f"{row}.has_matches,{row}.target_bill_id)",
            f"{row}.has_matches,{row}.target_bill_id,{row}.opening_id)",
        )
    entry = replace(
        entry,
        " IF supplier IS DISTINCT FROM NEW.supplier_id",
        " IF NEW.receipt_id IS NOT NULL AND (supplier IS DISTINCT FROM NEW.supplier_id",
    )
    entry = replace(
        entry,
        "WHERE id=j.ledger_id) THEN\n  RAISE EXCEPTION 'Invalid supplier receipt",
        "WHERE id=j.ledger_id)) THEN\n  RAISE EXCEPTION 'Invalid supplier receipt",
    )
    entry = replace(
        entry,
        " IF NEW.reverses_id IS NOT NULL THEN",
        " PERFORM public.acct_supplier_bill_dates(NEW,j.entry_date);\n IF NEW.reverses_id IS NOT NULL THEN",
    )
    entry = replace(
        entry,
        "(NEW.kind<>'credit' AND source.receipt_id<>NEW.receipt_id)",
        "(NEW.kind<>'credit' AND source.receipt_id IS DISTINCT FROM NEW.receipt_id)",
    )
    entry = replace(
        entry, "  IF NEW.has_matches THEN", OPENING_ENTRY + "\n  IF NEW.has_matches THEN"
    )
    journal = replace(
        journal,
        " PERFORM public.acct_supplier_settlement_check(p,NEW.entry_date);",
        " PERFORM public.acct_supplier_bill_dates(p,NEW.entry_date);\n"
        " PERFORM public.acct_supplier_settlement_check(p,NEW.entry_date);",
    )
    journal = replace(
        journal,
        " IF p.kind='apply_credit' THEN",
        OPENING_JOURNAL + " IF p.kind='apply_credit' THEN",
    )
    settlement = replace(
        settlement, "b.receipt_id=p.receipt_id", "b.receipt_id IS NOT DISTINCT FROM p.receipt_id"
    )
    return entry, journal, settlement


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute("""
        ALTER TABLE accounting_payableopening ENABLE ROW LEVEL SECURITY;
        ALTER TABLE accounting_payableopening FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON accounting_payableopening
         USING (tenant_id=NULLIF(current_setting('tessuvra.tenant_id',true),'')::uuid)
         WITH CHECK (tenant_id=NULLIF(current_setting('tessuvra.tenant_id',true),'')::uuid);
        ALTER TABLE accounting_payableopening
         ADD CONSTRAINT payable_opening_company_fk FOREIGN KEY (company_id,tenant_id)
          REFERENCES foundation_company(id,tenant_id),
         ADD CONSTRAINT payable_opening_setup_fk FOREIGN KEY (setup_id,company_id,tenant_id)
          REFERENCES accounting_payablesetup(id,company_id,tenant_id),
         ADD CONSTRAINT payable_opening_equity_fk FOREIGN KEY (offset_account_id,company_id,tenant_id)
          REFERENCES accounting_account(id,company_id,tenant_id),
         ADD CONSTRAINT payable_opening_actor_fk FOREIGN KEY (tenant_id,created_by_id)
          REFERENCES foundation_tenantmembership(tenant_id,user_id);
        ALTER TABLE accounting_payableentry ADD CONSTRAINT payable_entry_opening_fk
         FOREIGN KEY (opening_id,company_id,tenant_id)
          REFERENCES accounting_payableopening(id,company_id,tenant_id)
    """)
    editor.execute(OPENING, params=None)
    editor.execute(DATES, params=None)
    for sql in guards(True):
        editor.execute(sql, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in guards(False):
        editor.execute(sql, params=None)
    editor.execute("""
        DROP TRIGGER acct_payable_opening_commit ON accounting_payableopening;
        DROP TRIGGER acct_payable_opening ON accounting_payableopening;
        DROP FUNCTION public.acct_payable_opening_commit_fn();
        DROP FUNCTION public.acct_payable_opening_fn();
        DROP FUNCTION public.acct_supplier_bill_dates(public.accounting_payableentry,date);
        ALTER TABLE accounting_payableentry DROP CONSTRAINT payable_entry_opening_fk;
        ALTER TABLE accounting_payableopening DROP CONSTRAINT payable_opening_actor_fk,
         DROP CONSTRAINT payable_opening_equity_fk, DROP CONSTRAINT payable_opening_setup_fk,
         DROP CONSTRAINT payable_opening_company_fk;
        DROP POLICY tenant_isolation ON accounting_payableopening;
        ALTER TABLE accounting_payableopening NO FORCE ROW LEVEL SECURITY;
        ALTER TABLE accounting_payableopening DISABLE ROW LEVEL SECURITY;
    """)


class Migration(migrations.Migration):
    dependencies = [("accounting", "0020_supplier_opening_balances")]
    operations = [migrations.RunPython(protect, unprotect)]
