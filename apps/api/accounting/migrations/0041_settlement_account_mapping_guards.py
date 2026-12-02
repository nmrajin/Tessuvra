"""Control and stock mappings cannot take an account that already carries settlements.

The three account-mapping setup guards are replaced from their current text with one extra
check against the cash or bank account stored on supplier and customer entries; downgrade
restores the previous text exactly.
"""

from django.db import migrations

OLD_ACCT_PAYABLE_SETUP_FN = r"""
CREATE OR REPLACE FUNCTION public.acct_payable_setup_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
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
END $function$
"""

NEW_ACCT_PAYABLE_SETUP_FN = r"""
CREATE OR REPLACE FUNCTION public.acct_payable_setup_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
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

 IF EXISTS (SELECT 1 FROM public.accounting_payableentry e WHERE e.company_id=NEW.company_id
            AND e.bank_account_id IN (NEW.payable_account_id,NEW.service_account_id,NEW.variance_account_id))
    OR EXISTS (SELECT 1 FROM public.accounting_receivableentry e WHERE e.company_id=NEW.company_id
               AND e.bank_account_id IN (NEW.payable_account_id,NEW.service_account_id,NEW.variance_account_id)) THEN
  RAISE EXCEPTION 'Settlement accounts cannot be control accounts' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $function$
"""

OLD_ACCT_RECEIVABLE_SETUP_FN = r"""
CREATE OR REPLACE FUNCTION public.acct_receivable_setup_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
BEGIN
 IF TG_OP<>'INSERT' THEN
  RAISE EXCEPTION 'Customer account mappings are fixed' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF (SELECT count(*) FROM public.accounting_account WHERE company_id=NEW.company_id AND is_active
     AND ((kind='asset' AND id IN (NEW.receivable_account_id,NEW.bank_account_id))
          OR (kind='income' AND id=NEW.revenue_account_id)))<>3
    OR EXISTS (SELECT 1 FROM public.accounting_stockvaluationsetup WHERE company_id=NEW.company_id
               AND inventory_account_id IN (NEW.receivable_account_id,NEW.bank_account_id))
    OR EXISTS (SELECT 1 FROM public.accounting_payablesetup WHERE company_id=NEW.company_id
               AND bank_account_id=NEW.receivable_account_id) THEN
  RAISE EXCEPTION 'Invalid customer account mappings' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $function$
"""

NEW_ACCT_RECEIVABLE_SETUP_FN = r"""
CREATE OR REPLACE FUNCTION public.acct_receivable_setup_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
BEGIN
 IF TG_OP<>'INSERT' THEN
  RAISE EXCEPTION 'Customer account mappings are fixed' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF (SELECT count(*) FROM public.accounting_account WHERE company_id=NEW.company_id AND is_active
     AND ((kind='asset' AND id IN (NEW.receivable_account_id,NEW.bank_account_id))
          OR (kind='income' AND id=NEW.revenue_account_id)))<>3
    OR EXISTS (SELECT 1 FROM public.accounting_stockvaluationsetup WHERE company_id=NEW.company_id
               AND inventory_account_id IN (NEW.receivable_account_id,NEW.bank_account_id))
    OR EXISTS (SELECT 1 FROM public.accounting_payablesetup WHERE company_id=NEW.company_id
               AND bank_account_id=NEW.receivable_account_id) THEN
  RAISE EXCEPTION 'Invalid customer account mappings' USING ERRCODE='23514';
 END IF;

 IF EXISTS (SELECT 1 FROM public.accounting_payableentry e WHERE e.company_id=NEW.company_id
            AND e.bank_account_id IN (NEW.receivable_account_id,NEW.revenue_account_id))
    OR EXISTS (SELECT 1 FROM public.accounting_receivableentry e WHERE e.company_id=NEW.company_id
               AND e.bank_account_id IN (NEW.receivable_account_id,NEW.revenue_account_id)) THEN
  RAISE EXCEPTION 'Settlement accounts cannot be control accounts' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $function$
"""

OLD_ACCT_STOCK_SETUP_GUARD_FN = r"""
CREATE OR REPLACE FUNCTION public.acct_stock_setup_guard_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE prec integer;
BEGIN
 IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'Stock valuation setup is fixed' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF NEW.historical IS DISTINCT FROM EXISTS (SELECT 1 FROM public.purchasing_stockmovement WHERE company_id=NEW.company_id) THEN RAISE EXCEPTION 'Opening valuation migration required' USING ERRCODE='23514'; END IF;
 IF (SELECT currency FROM public.accounting_ledgersetup WHERE id=NEW.ledger_id) IS DISTINCT FROM (SELECT currency FROM public.foundation_company WHERE id=NEW.company_id) THEN RAISE EXCEPTION 'Stock currency mismatch' USING ERRCODE='23514'; END IF;
 IF (SELECT count(DISTINCT id) FROM public.accounting_account WHERE company_id=NEW.company_id AND is_active AND ((id=NEW.inventory_account_id AND kind='asset') OR (id=NEW.clearing_account_id AND kind='liability') OR (id IN (NEW.issue_account_id,NEW.variance_account_id) AND kind='expense')))<>4 THEN RAISE EXCEPTION 'Invalid stock posting accounts' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $function$
"""

NEW_ACCT_STOCK_SETUP_GUARD_FN = r"""
CREATE OR REPLACE FUNCTION public.acct_stock_setup_guard_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE prec integer;
BEGIN
 IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'Stock valuation setup is fixed' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF NEW.historical IS DISTINCT FROM EXISTS (SELECT 1 FROM public.purchasing_stockmovement WHERE company_id=NEW.company_id) THEN RAISE EXCEPTION 'Opening valuation migration required' USING ERRCODE='23514'; END IF;
 IF (SELECT currency FROM public.accounting_ledgersetup WHERE id=NEW.ledger_id) IS DISTINCT FROM (SELECT currency FROM public.foundation_company WHERE id=NEW.company_id) THEN RAISE EXCEPTION 'Stock currency mismatch' USING ERRCODE='23514'; END IF;
 IF (SELECT count(DISTINCT id) FROM public.accounting_account WHERE company_id=NEW.company_id AND is_active AND ((id=NEW.inventory_account_id AND kind='asset') OR (id=NEW.clearing_account_id AND kind='liability') OR (id IN (NEW.issue_account_id,NEW.variance_account_id) AND kind='expense')))<>4 THEN RAISE EXCEPTION 'Invalid stock posting accounts' USING ERRCODE='23514'; END IF;

 IF EXISTS (SELECT 1 FROM public.accounting_payableentry e WHERE e.company_id=NEW.company_id
            AND e.bank_account_id IN (NEW.inventory_account_id,NEW.clearing_account_id,NEW.issue_account_id,NEW.variance_account_id))
    OR EXISTS (SELECT 1 FROM public.accounting_receivableentry e WHERE e.company_id=NEW.company_id
               AND e.bank_account_id IN (NEW.inventory_account_id,NEW.clearing_account_id,NEW.issue_account_id,NEW.variance_account_id)) THEN
  RAISE EXCEPTION 'Settlement accounts cannot be control accounts' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $function$
"""

FUNCTIONS = [
    (OLD_ACCT_PAYABLE_SETUP_FN, NEW_ACCT_PAYABLE_SETUP_FN),
    (OLD_ACCT_RECEIVABLE_SETUP_FN, NEW_ACCT_RECEIVABLE_SETUP_FN),
    (OLD_ACCT_STOCK_SETUP_GUARD_FN, NEW_ACCT_STOCK_SETUP_GUARD_FN),
]


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for _, new in FUNCTIONS:
        editor.execute(new, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for old, _ in FUNCTIONS:
        editor.execute(old, params=None)


class Migration(migrations.Migration):
    dependencies = [("accounting", "0040_supplier_service_credit_guards")]
    operations = [migrations.RunPython(protect, unprotect)]
