import importlib

from django.db import migrations, models

PREVIOUS = importlib.import_module("accounting.migrations.0029_bank_group_matches")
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
           WHERE j.entry_date>=first_day AND m.id IS NULL AND NOT EXISTS (
             SELECT 1 FROM public.accounting_banklinematch g WHERE g.journal_line_id=l.id)),0)
  INTO ledger_end,open_items
  FROM public.accounting_journalline l JOIN public.accounting_journalentry j ON j.id=l.journal_id
  LEFT JOIN public.accounting_bankstatementline m ON m.journal_line_id=l.id
  WHERE l.company_id=NEW.company_id AND l.account_id=NEW.account_id
   AND j.status='posted' AND j.entry_date<=NEW.ends_on;
  IF NEW.book_balance IS DISTINCT FROM ledger_end OR NEW.outstanding IS DISTINCT FROM open_items
   OR ledger_end-open_items<>NEW.closing_balance OR EXISTS (
    SELECT 1 FROM public.accounting_bankstatementline b
    WHERE b.statement_id=NEW.id AND b.journal_line_id IS NULL AND NOT (
     (SELECT count(*) BETWEEN 2 AND 50 AND coalesce(sum(l.debit-l.credit),0)=b.amount
      FROM public.accounting_banklinematch g
      JOIN public.accounting_journalline l ON l.id=g.journal_line_id
      WHERE g.statement_line_id=b.id)
     OR (
      (SELECT count(*) FROM public.accounting_banklinematch o WHERE o.statement_line_id=b.id)=1
      AND EXISTS (
       SELECT 1 FROM public.accounting_banklinematch g
       JOIN public.accounting_journalline l ON l.id=g.journal_line_id
       WHERE g.statement_line_id=b.id AND (
        SELECT count(*) BETWEEN 2 AND 50 AND coalesce(sum(x.amount),0)=l.debit-l.credit
        FROM public.accounting_banklinematch s
        JOIN public.accounting_bankstatementline x ON x.id=s.statement_line_id
        WHERE s.journal_line_id=g.journal_line_id AND x.statement_id=NEW.id)))
    )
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

GROUP_FN = """
CREATE OR REPLACE FUNCTION public.acct_bank_group_fn() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE b public.accounting_bankstatementline%ROWTYPE; s public.accounting_bankstatement%ROWTYPE;
 first_day date; bank_rows integer; ledger_rows integer;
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
 SELECT count(*) INTO bank_rows FROM public.accounting_banklinematch
 WHERE statement_line_id=NEW.statement_line_id;
 SELECT count(*) INTO ledger_rows FROM public.accounting_banklinematch
 WHERE journal_line_id=NEW.journal_line_id;
 IF bank_rows>=50
 THEN RAISE EXCEPTION 'A grouped match holds at most 50 ledger lines' USING ERRCODE='23514'; END IF;
 IF ledger_rows>=50
 THEN RAISE EXCEPTION 'A split match holds at most 50 bank lines' USING ERRCODE='23514'; END IF;
 IF (bank_rows>0 AND ledger_rows>0) OR (bank_rows>0 AND EXISTS (
   SELECT 1 FROM public.accounting_banklinematch g
   JOIN public.accounting_banklinematch o ON o.journal_line_id=g.journal_line_id AND o.id<>g.id
   WHERE g.statement_line_id=NEW.statement_line_id
 )) OR (ledger_rows>0 AND EXISTS (
   SELECT 1 FROM public.accounting_banklinematch g
   JOIN public.accounting_banklinematch o ON o.statement_line_id=g.statement_line_id AND o.id<>g.id
   WHERE g.journal_line_id=NEW.journal_line_id
 )) THEN RAISE EXCEPTION 'Grouped and split matches cannot share lines' USING ERRCODE='23514'; END IF;
 IF ledger_rows>0 AND EXISTS (
   SELECT 1 FROM public.accounting_banklinematch g
   JOIN public.accounting_bankstatementline x ON x.id=g.statement_line_id
   WHERE g.journal_line_id=NEW.journal_line_id AND x.statement_id<>b.statement_id
 ) THEN RAISE EXCEPTION 'A split match needs bank lines of one statement' USING ERRCODE='23514'; END IF;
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
"""


def previous_group_function():
    return PREVIOUS.GROUP_FN.split("CREATE TRIGGER")[0].replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
    )


def guard(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(GROUP_FN, params=None)
    editor.execute(STATEMENT_FN, params=None)


def unguard(apps, editor):
    with editor.connection.cursor() as cursor:
        cursor.execute(
            f"SELECT count(*) FROM (SELECT 1 FROM {TABLE} GROUP BY journal_line_id "
            "HAVING count(*) > 1) shared"
        )
        if cursor.fetchone()[0]:
            raise RuntimeError(
                "Cannot reverse: split bank matches exist. Clear every split match first."
            )
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(PREVIOUS.STATEMENT_FN, params=None)
    editor.execute(previous_group_function(), params=None)


class Migration(migrations.Migration):
    dependencies = [("accounting", "0029_bank_group_matches")]

    operations = [
        migrations.AlterField(
            model_name="banklinematch",
            name="journal_line",
            field=models.ForeignKey(
                on_delete=models.deletion.PROTECT,
                related_name="statement_group_matches",
                to="accounting.journalline",
            ),
        ),
        migrations.AddConstraint(
            model_name="banklinematch",
            constraint=models.UniqueConstraint(
                fields=("statement_line", "journal_line"), name="bank_line_match_pair"
            ),
        ),
        migrations.RunPython(guard, unguard),
    ]
