import importlib
import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

BASE = importlib.import_module("accounting.migrations.0023_bank_guards")
TABLE = "accounting_banklinematch"

STATEMENT_FN = """
CREATE OR REPLACE FUNCTION public.acct_bank_statement_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE places smallint; ledger_start numeric; ledger_end numeric; open_items numeric; first_day date;
 prior public.accounting_bankstatement%ROWTYPE;
BEGIN
 IF TG_OP='DELETE' THEN
  RAISE EXCEPTION 'Bank statements are retained' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF TG_OP='INSERT' THEN
  SELECT l.decimal_places INTO places FROM public.accounting_ledgersetup l
  JOIN public.foundation_company c ON c.id=l.company_id AND c.currency=l.currency
  JOIN public.accounting_account a ON a.id=NEW.account_id AND a.company_id=c.id
  WHERE l.company_id=NEW.company_id AND a.kind='asset' AND a.is_active
    AND NEW.ends_on<=(CURRENT_TIMESTAMP AT TIME ZONE c.timezone)::date;
  IF NOT FOUND OR NEW.status<>'open'
    OR NEW.opening_balance::text='NaN' OR NEW.closing_balance::text='NaN'
    OR NEW.opening_balance<>round(NEW.opening_balance,places)
    OR NEW.closing_balance<>round(NEW.closing_balance,places)
  THEN RAISE EXCEPTION 'Invalid bank statement account, dates or balances' USING ERRCODE='23514'; END IF;
  SELECT * INTO prior FROM public.accounting_bankstatement s
  WHERE s.company_id=NEW.company_id AND s.account_id=NEW.account_id AND s.status<>'void'
  ORDER BY ends_on DESC,id LIMIT 1;
  IF FOUND THEN
   IF prior.status<>'closed' OR NEW.starts_on<>prior.ends_on+1 OR NEW.opening_balance<>prior.closing_balance
   THEN RAISE EXCEPTION 'Bank statement must continue the prior reconciliation' USING ERRCODE='23514'; END IF;
  ELSE
   SELECT coalesce(sum(l.debit-l.credit),0) INTO ledger_start FROM public.accounting_journalline l
   JOIN public.accounting_journalentry j ON j.id=l.journal_id
   WHERE l.company_id=NEW.company_id AND l.account_id=NEW.account_id
     AND j.status='posted' AND j.entry_date<NEW.starts_on;
   IF NEW.opening_balance<>ledger_start
   THEN RAISE EXCEPTION 'First statement must open at the prior ledger balance' USING ERRCODE='23514'; END IF;
  END IF;
 ELSIF OLD.status<>'open' OR NEW.status NOT IN ('closed','void') OR
   (to_jsonb(NEW)-ARRAY['status','resolved_by_id','resolved_at','void_reason','book_balance','outstanding'])
   IS DISTINCT FROM
   (to_jsonb(OLD)-ARRAY['status','resolved_by_id','resolved_at','void_reason','book_balance','outstanding'])
 THEN
  RAISE EXCEPTION 'Only an open bank statement can be resolved' USING ERRCODE='23514';
 ELSIF NEW.status='closed' THEN
  SELECT min(starts_on) INTO first_day FROM public.accounting_bankstatement
  WHERE company_id=NEW.company_id AND account_id=NEW.account_id AND status<>'void';
  SELECT coalesce(sum(l.debit-l.credit),0),
         coalesce(sum(l.debit-l.credit) FILTER (
           WHERE j.entry_date>=first_day AND m.id IS NULL AND g.id IS NULL),0)
  INTO ledger_end,open_items
  FROM public.accounting_journalline l JOIN public.accounting_journalentry j ON j.id=l.journal_id
  LEFT JOIN public.accounting_bankstatementline m ON m.journal_line_id=l.id
  LEFT JOIN public.accounting_banklinematch g ON g.journal_line_id=l.id
  WHERE l.company_id=NEW.company_id AND l.account_id=NEW.account_id
   AND j.status='posted' AND j.entry_date<=NEW.ends_on;
  IF NEW.book_balance IS DISTINCT FROM ledger_end OR NEW.outstanding IS DISTINCT FROM open_items
   OR ledger_end-open_items<>NEW.closing_balance OR EXISTS (
    SELECT 1 FROM public.accounting_bankstatementline b
    WHERE b.statement_id=NEW.id AND b.journal_line_id IS NULL AND NOT (
     SELECT count(*) BETWEEN 2 AND 50 AND coalesce(sum(l.debit-l.credit),0)=b.amount
     FROM public.accounting_banklinematch g
     JOIN public.accounting_journalline l ON l.id=g.journal_line_id
     WHERE g.statement_line_id=b.id)
   ) THEN RAISE EXCEPTION 'Bank closing balance or matches do not reconcile' USING ERRCODE='23514'; END IF;
 ELSIF EXISTS (
  SELECT 1 FROM public.accounting_bankstatementline WHERE statement_id=NEW.id AND journal_line_id IS NOT NULL
 ) OR EXISTS (
  SELECT 1 FROM public.accounting_banklinematch g
  JOIN public.accounting_bankstatementline b ON b.id=g.statement_line_id WHERE b.statement_id=NEW.id
 ) THEN RAISE EXCEPTION 'Clear the matches before voiding the bank statement' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;
"""

LINE_FN = """
CREATE OR REPLACE FUNCTION public.acct_bank_line_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE s public.accounting_bankstatement%ROWTYPE; places smallint; first_day date;
BEGIN
 IF TG_OP='DELETE' THEN
  RAISE EXCEPTION 'Imported statement lines are retained' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT * INTO STRICT s FROM public.accounting_bankstatement WHERE id=NEW.statement_id;
 IF s.company_id<>NEW.company_id OR s.tenant_id<>NEW.tenant_id OR s.status<>'open'
 THEN RAISE EXCEPTION 'Bank statement lines require an open statement' USING ERRCODE='23514'; END IF;
 IF TG_OP='INSERT' THEN
  SELECT decimal_places INTO STRICT places FROM public.accounting_ledgersetup WHERE company_id=NEW.company_id;
  IF NEW.position>s.line_count OR NEW.entry_date NOT BETWEEN s.starts_on AND s.ends_on
    OR NEW.amount::text='NaN' OR NEW.amount<>round(NEW.amount,places)
    OR NEW.journal_line_id IS NOT NULL OR NEW.version<>1
  THEN RAISE EXCEPTION 'Invalid new bank statement line' USING ERRCODE='23514'; END IF;
 ELSE
  IF (to_jsonb(NEW)-ARRAY['journal_line_id','version']) IS DISTINCT FROM
     (to_jsonb(OLD)-ARRAY['journal_line_id','version'])
    OR NEW.version<>OLD.version+1
  THEN RAISE EXCEPTION 'Only the ledger match can change on statement lines' USING ERRCODE='23514'; END IF;
  IF NEW.journal_line_id IS NOT NULL AND NEW.journal_line_id IS DISTINCT FROM OLD.journal_line_id THEN
   IF EXISTS (
     SELECT 1 FROM public.accounting_banklinematch g
     WHERE g.statement_line_id=NEW.id OR g.journal_line_id=NEW.journal_line_id
   ) THEN RAISE EXCEPTION 'Bank line or ledger line is already in a grouped match' USING ERRCODE='23514'; END IF;
   SELECT min(starts_on) INTO first_day FROM public.accounting_bankstatement
   WHERE company_id=s.company_id AND account_id=s.account_id AND status<>'void';
   IF NOT EXISTS (
     SELECT 1 FROM public.accounting_journalline l JOIN public.accounting_journalentry j ON j.id=l.journal_id
     WHERE l.id=NEW.journal_line_id AND l.account_id=s.account_id AND l.company_id=s.company_id
      AND l.tenant_id=s.tenant_id AND j.status='posted'
      AND j.entry_date BETWEEN first_day AND s.ends_on AND l.debit-l.credit=NEW.amount
   ) THEN RAISE EXCEPTION 'Bank match does not equal an eligible posted ledger line' USING ERRCODE='23514'; END IF;
  END IF;
 END IF;
 RETURN NEW;
END $$;
"""

GROUP_FN = """
CREATE FUNCTION public.acct_bank_group_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE b public.accounting_bankstatementline%ROWTYPE; s public.accounting_bankstatement%ROWTYPE;
 first_day date;
BEGIN
 IF TG_OP='UPDATE' THEN
  RAISE EXCEPTION 'Grouped bank matches are added or removed, not changed' USING ERRCODE='23514';
 END IF;
 IF TG_OP='DELETE' THEN
  PERFORM public.acct_company_lock(OLD.company_id);
  SELECT * INTO STRICT b FROM public.accounting_bankstatementline WHERE id=OLD.statement_line_id;
  SELECT * INTO STRICT s FROM public.accounting_bankstatement WHERE id=b.statement_id;
  IF s.status<>'open'
  THEN RAISE EXCEPTION 'Grouped matches change only on an open statement' USING ERRCODE='23514'; END IF;
  RETURN OLD;
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT * INTO STRICT b FROM public.accounting_bankstatementline WHERE id=NEW.statement_line_id;
 SELECT * INTO STRICT s FROM public.accounting_bankstatement WHERE id=b.statement_id;
 IF b.company_id<>NEW.company_id OR b.tenant_id<>NEW.tenant_id OR s.status<>'open'
   OR b.journal_line_id IS NOT NULL
 THEN RAISE EXCEPTION 'Grouped matches need an open, unmatched bank line' USING ERRCODE='23514'; END IF;
 IF (SELECT count(*) FROM public.accounting_banklinematch WHERE statement_line_id=NEW.statement_line_id)>=50
 THEN RAISE EXCEPTION 'A grouped match holds at most 50 ledger lines' USING ERRCODE='23514'; END IF;
 SELECT min(starts_on) INTO first_day FROM public.accounting_bankstatement
 WHERE company_id=s.company_id AND account_id=s.account_id AND status<>'void';
 IF NOT EXISTS (
   SELECT 1 FROM public.accounting_journalline l JOIN public.accounting_journalentry j ON j.id=l.journal_id
   WHERE l.id=NEW.journal_line_id AND l.account_id=s.account_id AND l.company_id=s.company_id
    AND l.tenant_id=s.tenant_id AND j.status='posted'
    AND j.entry_date BETWEEN first_day AND s.ends_on
 ) OR EXISTS (
   SELECT 1 FROM public.accounting_bankstatementline m WHERE m.journal_line_id=NEW.journal_line_id
 ) THEN RAISE EXCEPTION 'Grouped match needs an unused eligible posted ledger line' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE TRIGGER acct_bank_group_match BEFORE INSERT OR UPDATE OR DELETE ON public.accounting_banklinematch
FOR EACH ROW EXECUTE FUNCTION public.acct_bank_group_fn();
"""

RELATIONS = (
    ("company", "(company_id,tenant_id)", "foundation_company(id,tenant_id)"),
    (
        "statement_line",
        "(statement_line_id,company_id,tenant_id)",
        "accounting_bankstatementline(id,company_id,tenant_id)",
    ),
    (
        "journal_line",
        "(journal_line_id,company_id,tenant_id)",
        "accounting_journalline(id,company_id,tenant_id)",
    ),
    ("author", "(tenant_id,created_by_id)", "foundation_tenantmembership(tenant_id,user_id)"),
)


def previous_definition(name):
    block = next(b for b in BASE.PROTECTION.split("\n\n") if f"FUNCTION public.{name}()" in b)
    return block.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    editor.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    editor.execute(f"""
        CREATE POLICY tenant_isolation ON {TABLE}
        USING (tenant_id=NULLIF(current_setting('tessuvra.tenant_id',true),'')::uuid)
        WITH CHECK (tenant_id=NULLIF(current_setting('tessuvra.tenant_id',true),'')::uuid)
    """)
    for label, columns, target in RELATIONS:
        editor.execute(
            f"ALTER TABLE {TABLE} ADD CONSTRAINT banklinematch_{label}_fk "
            f"FOREIGN KEY {columns} REFERENCES {target}"
        )
    editor.execute(STATEMENT_FN, params=None)
    editor.execute(LINE_FN, params=None)
    editor.execute(GROUP_FN, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(f"DROP TRIGGER acct_bank_group_match ON {TABLE}")
    editor.execute("DROP FUNCTION public.acct_bank_group_fn()")
    editor.execute(previous_definition("acct_bank_line_fn"), params=None)
    editor.execute(previous_definition("acct_bank_statement_fn"), params=None)
    for label, _, _ in reversed(RELATIONS):
        editor.execute(f"ALTER TABLE {TABLE} DROP CONSTRAINT banklinematch_{label}_fk")
    editor.execute(f"DROP POLICY tenant_isolation ON {TABLE}")
    editor.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    editor.execute(f"ALTER TABLE {TABLE} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [
        ("accounting", "0028_opening_supplier_credit_guards"),
        ("foundation", "0007_passwordresetrequest"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="BankLineMatch",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "company",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="foundation.company"
                    ),
                ),
                (
                    "created_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "journal_line",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="statement_group_match",
                        to="accounting.journalline",
                    ),
                ),
                (
                    "statement_line",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="group_matches",
                        to="accounting.bankstatementline",
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        editable=False,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="foundation.tenant",
                    ),
                ),
            ],
            options={"ordering": ["created_at", "id"]},
        ),
        migrations.AddConstraint(
            model_name="bankstatementline",
            constraint=models.UniqueConstraint(
                fields=("id", "company", "tenant"), name="bank_statement_line_scope"
            ),
        ),
        migrations.RunPython(protect, unprotect),
    ]
