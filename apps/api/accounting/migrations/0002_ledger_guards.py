from django.db import migrations

TABLES = [
    "ledgersetup",
    "account",
    "accountingperiod",
    "journalcounter",
    "journalentry",
    "journalline",
]
RELATIONS = []
for table in TABLES:
    RELATIONS.append(
        (
            table,
            f"{table}_company_fk",
            "(company_id, tenant_id)",
            "foundation_company (id, tenant_id)",
        )
    )
for table, fields in [
    ("ledgersetup", ["updated_by_id"]),
    ("account", ["updated_by_id"]),
    ("accountingperiod", ["updated_by_id"]),
    ("journalentry", ["created_by_id", "updated_by_id", "posted_by_id"]),
]:
    for field in fields:
        RELATIONS.append(
            (
                table,
                f"{table}_{field}_fk",
                f"(tenant_id, {field})",
                "foundation_tenantmembership (tenant_id, user_id)",
            )
        )
for table, field, target in [
    ("journalentry", "ledger_id", "ledgersetup"),
    ("journalentry", "period_id", "accountingperiod"),
    ("journalentry", "reverses_id", "journalentry"),
    ("journalline", "journal_id", "journalentry"),
    ("journalline", "account_id", "account"),
]:
    RELATIONS.append(
        (
            table,
            f"{table}_{field}_scope_fk",
            f"({field}, company_id, tenant_id)",
            f"accounting_{target} (id, company_id, tenant_id)",
        )
    )

SQL = r"""
CREATE FUNCTION public.acct_company_lock(target uuid) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
 PERFORM 1 FROM public.foundation_company WHERE id=target FOR UPDATE;
 IF NOT FOUND THEN RAISE EXCEPTION 'Company unavailable' USING ERRCODE='23514'; END IF;
END $$;

CREATE FUNCTION public.acct_master_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Archive ledger masters instead of deleting' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF TG_OP='UPDATE' THEN
  IF (OLD.company_id,OLD.tenant_id) IS DISTINCT FROM (NEW.company_id,NEW.tenant_id) THEN RAISE EXCEPTION 'Ledger ownership is fixed' USING ERRCODE='23514'; END IF;
  IF TG_TABLE_NAME='accounting_ledgersetup' THEN
   IF (OLD.currency,OLD.decimal_places) IS DISTINCT FROM (NEW.currency,NEW.decimal_places) THEN RAISE EXCEPTION 'Ledger currency and precision are fixed' USING ERRCODE='23514'; END IF;
  ELSE
   IF (OLD.code,OLD.kind) IS DISTINCT FROM (NEW.code,NEW.kind) THEN RAISE EXCEPTION 'Account meaning is fixed' USING ERRCODE='23514'; END IF;
  END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_period_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Accounting periods are retained' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF TG_OP='UPDATE' THEN
  IF (OLD.company_id,OLD.tenant_id,OLD.code) IS DISTINCT FROM (NEW.company_id,NEW.tenant_id,NEW.code) THEN RAISE EXCEPTION 'Period identity is fixed' USING ERRCODE='23514'; END IF;
  IF (OLD.starts_on,OLD.ends_on) IS DISTINCT FROM (NEW.starts_on,NEW.ends_on) AND EXISTS (SELECT 1 FROM public.accounting_journalentry WHERE period_id=OLD.id) THEN RAISE EXCEPTION 'Used period dates are fixed' USING ERRCODE='23514'; END IF;
 END IF;
 IF EXISTS (SELECT 1 FROM public.accounting_accountingperiod p WHERE p.company_id=NEW.company_id AND p.id<>NEW.id AND p.starts_on<=NEW.ends_on AND p.ends_on>=NEW.starts_on) THEN RAISE EXCEPTION 'Accounting periods overlap' USING ERRCODE='23514'; END IF;
 IF NEW.is_closed AND EXISTS (SELECT 1 FROM public.accounting_journalentry WHERE period_id=NEW.id AND status='draft') THEN RAISE EXCEPTION 'Move or cancel drafts before closing' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_entry_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE prec integer; policy boolean; p public.accounting_accountingperiod%ROWTYPE;
 line_count integer; deb numeric; cred numeric; src public.accounting_journalentry%ROWTYPE;
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Journal history cannot be deleted' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF TG_OP='UPDATE' THEN
  IF OLD.status<>'draft' THEN RAISE EXCEPTION 'Posted and cancelled journals are immutable' USING ERRCODE='23514'; END IF;
  IF (OLD.company_id,OLD.tenant_id,OLD.ledger_id,OLD.created_by_id,OLD.created_at,OLD.client_token,OLD.creation_hash,OLD.independent_posting,OLD.reverses_id) IS DISTINCT FROM (NEW.company_id,NEW.tenant_id,NEW.ledger_id,NEW.created_by_id,NEW.created_at,NEW.client_token,NEW.creation_hash,NEW.independent_posting,NEW.reverses_id) THEN RAISE EXCEPTION 'Journal identity and policy are fixed' USING ERRCODE='23514'; END IF;
 END IF;
 SELECT decimal_places,independent_posting INTO prec,policy FROM public.accounting_ledgersetup WHERE id=NEW.ledger_id AND company_id=NEW.company_id AND tenant_id=NEW.tenant_id;
 IF NOT FOUND THEN RAISE EXCEPTION 'Ledger unavailable' USING ERRCODE='23514'; END IF;
 SELECT * INTO p FROM public.accounting_accountingperiod WHERE id=NEW.period_id AND company_id=NEW.company_id AND tenant_id=NEW.tenant_id;
 IF NOT FOUND OR NEW.entry_date<p.starts_on OR NEW.entry_date>p.ends_on OR p.is_closed THEN RAISE EXCEPTION 'Journal requires an open matching period' USING ERRCODE='23514'; END IF;
 IF jsonb_typeof(NEW.preparer_ids) IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'Preparers must be recorded' USING ERRCODE='23514'; END IF;
 IF TG_OP='INSERT' THEN
  IF NEW.status<>'draft' THEN RAISE EXCEPTION 'Create draft lines before posting' USING ERRCODE='23514'; END IF;
  IF NEW.reverses_id IS NULL AND NEW.independent_posting<>policy THEN RAISE EXCEPTION 'Posting policy must be snapshotted' USING ERRCODE='23514'; END IF;
  IF NEW.preparer_ids<>jsonb_build_array(NEW.created_by_id::text) OR NEW.updated_by_id<>NEW.created_by_id THEN RAISE EXCEPTION 'Record the initial preparer' USING ERRCODE='23514'; END IF;
 ELSE
  IF NEW.status='draft' THEN
   IF NOT (NEW.preparer_ids @> OLD.preparer_ids) OR NOT (NEW.preparer_ids @> jsonb_build_array(NEW.updated_by_id::text)) OR NOT (NEW.preparer_ids <@ (OLD.preparer_ids || jsonb_build_array(NEW.updated_by_id::text))) THEN RAISE EXCEPTION 'Retain all preparers' USING ERRCODE='23514'; END IF;
  ELSIF NEW.preparer_ids<>OLD.preparer_ids THEN RAISE EXCEPTION 'Posting cannot change preparers' USING ERRCODE='23514'; END IF;
 END IF;
 IF NEW.status='posted' THEN
  SELECT count(*),coalesce(sum(debit),0),coalesce(sum(credit),0) INTO line_count,deb,cred FROM public.accounting_journalline WHERE journal_id=NEW.id;
  IF line_count<2 OR line_count>100 OR deb<=0 OR deb<>cred THEN RAISE EXCEPTION 'Journal must balance before posting' USING ERRCODE='23514'; END IF;
  IF EXISTS (SELECT 1 FROM public.accounting_journalline WHERE journal_id=NEW.id AND (debit<>round(debit,prec) OR credit<>round(credit,prec))) THEN RAISE EXCEPTION 'Journal amount precision is invalid' USING ERRCODE='23514'; END IF;
  IF NEW.reverses_id IS NULL THEN
   IF NEW.independent_posting AND EXISTS (SELECT 1 FROM jsonb_array_elements_text(NEW.preparer_ids) AS v(value) WHERE v.value::uuid=NEW.posted_by_id) THEN RAISE EXCEPTION 'Independent posting is required' USING ERRCODE='23514'; END IF;
   IF EXISTS (SELECT 1 FROM public.accounting_journalline l JOIN public.accounting_account a ON a.id=l.account_id WHERE l.journal_id=NEW.id AND NOT a.is_active) THEN RAISE EXCEPTION 'Manual postings require active accounts' USING ERRCODE='23514'; END IF;
  ELSE
   SELECT * INTO src FROM public.accounting_journalentry WHERE id=NEW.reverses_id AND company_id=NEW.company_id AND tenant_id=NEW.tenant_id AND ledger_id=NEW.ledger_id;
   IF NOT FOUND OR src.status<>'posted' OR src.reverses_id IS NOT NULL THEN RAISE EXCEPTION 'Invalid reversal source' USING ERRCODE='23514'; END IF;
   IF EXISTS ((SELECT position,account_id,debit,credit FROM public.accounting_journalline WHERE journal_id=src.id EXCEPT SELECT position,account_id,credit,debit FROM public.accounting_journalline WHERE journal_id=NEW.id) UNION ALL (SELECT position,account_id,credit,debit FROM public.accounting_journalline WHERE journal_id=NEW.id EXCEPT SELECT position,account_id,debit,credit FROM public.accounting_journalline WHERE journal_id=src.id)) THEN RAISE EXCEPTION 'A reversal must exactly oppose its source' USING ERRCODE='23514'; END IF;
  END IF;
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.acct_line_guard_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE target uuid; company uuid; state text;
BEGIN
 IF TG_OP='DELETE' THEN target=OLD.journal_id; company=OLD.company_id; ELSE target=NEW.journal_id; company=NEW.company_id; END IF;
 PERFORM public.acct_company_lock(company);
 IF TG_OP='UPDATE' AND (OLD.journal_id,OLD.company_id,OLD.tenant_id) IS DISTINCT FROM (NEW.journal_id,NEW.company_id,NEW.tenant_id) THEN RAISE EXCEPTION 'Journal line ownership is fixed' USING ERRCODE='23514'; END IF;
 SELECT status INTO state FROM public.accounting_journalentry WHERE id=target AND company_id=company;
 IF NOT FOUND OR state<>'draft' THEN RAISE EXCEPTION 'Only draft journal lines can change' USING ERRCODE='23514'; END IF;
 IF TG_OP='DELETE' THEN RETURN OLD; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER acct_setup_guard BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_ledgersetup FOR EACH ROW EXECUTE FUNCTION public.acct_master_guard();
CREATE TRIGGER acct_account_guard BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_account FOR EACH ROW EXECUTE FUNCTION public.acct_master_guard();
CREATE TRIGGER acct_period_guard BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_accountingperiod FOR EACH ROW EXECUTE FUNCTION public.acct_period_guard_fn();
CREATE TRIGGER acct_entry_guard BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_journalentry FOR EACH ROW EXECUTE FUNCTION public.acct_entry_guard_fn();
CREATE TRIGGER acct_line_guard BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_journalline FOR EACH ROW EXECUTE FUNCTION public.acct_line_guard_fn();
"""


def protect(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for table, name, columns, target in RELATIONS:
        schema_editor.execute(
            f"ALTER TABLE accounting_{table} ADD CONSTRAINT {name} FOREIGN KEY {columns} REFERENCES {target} DEFERRABLE INITIALLY IMMEDIATE"
        )
    for table in TABLES:
        schema_editor.execute(f"ALTER TABLE accounting_{table} ENABLE ROW LEVEL SECURITY")
        schema_editor.execute(f"ALTER TABLE accounting_{table} FORCE ROW LEVEL SECURITY")
        predicate = "tenant_id = NULLIF(current_setting('tessuvra.tenant_id', true), '')::uuid"
        schema_editor.execute(
            f"CREATE POLICY tenant_isolation ON accounting_{table} USING ({predicate}) WITH CHECK ({predicate})"
        )
    # PL/pgSQL %ROWTYPE is literal SQL, not a psycopg parameter placeholder.
    schema_editor.execute(SQL, params=None)


def unprotect(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    for table, name in [
        ("ledgersetup", "acct_setup_guard"),
        ("account", "acct_account_guard"),
        ("accountingperiod", "acct_period_guard"),
        ("journalentry", "acct_entry_guard"),
        ("journalline", "acct_line_guard"),
    ]:
        schema_editor.execute(f"DROP TRIGGER {name} ON accounting_{table}")
    for fn in [
        "acct_master_guard",
        "acct_period_guard_fn",
        "acct_entry_guard_fn",
        "acct_line_guard_fn",
    ]:
        schema_editor.execute(f"DROP FUNCTION public.{fn}()")
    schema_editor.execute("DROP FUNCTION public.acct_company_lock(uuid)")
    for table, name, _, _ in reversed(RELATIONS):
        schema_editor.execute(f"ALTER TABLE accounting_{table} DROP CONSTRAINT {name}")
    for table in TABLES:
        schema_editor.execute(f"DROP POLICY tenant_isolation ON accounting_{table}")
        schema_editor.execute(f"ALTER TABLE accounting_{table} NO FORCE ROW LEVEL SECURITY")
        schema_editor.execute(f"ALTER TABLE accounting_{table} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [("accounting", "0001_initial")]
    operations = [migrations.RunPython(protect, unprotect)]
