"""Let supplier payments/refunds and customer collections/refunds name their cash or bank account.

Each guard function is replaced from its current text. The entry guards validate the stored
account and compare it on reversal; the journal guards expect the entry's own account, falling
back to the setup account for rows posted before this change.
"""

from django.db import migrations

HELPER = """
CREATE FUNCTION public.acct_settlement_bank_ok(c uuid, a uuid) RETURNS boolean
LANGUAGE sql STABLE AS $$
 SELECT EXISTS (SELECT 1 FROM public.accounting_account x
                WHERE x.id=a AND x.company_id=c AND x.kind='asset' AND x.is_active)
  AND NOT EXISTS (SELECT 1 FROM public.accounting_payablesetup s WHERE s.company_id=c
                  AND a IN (s.payable_account_id,s.service_account_id,s.variance_account_id))
  AND NOT EXISTS (SELECT 1 FROM public.accounting_receivablesetup r WHERE r.company_id=c
                  AND a IN (r.receivable_account_id,r.revenue_account_id))
  AND NOT EXISTS (SELECT 1 FROM public.accounting_stockvaluationsetup v WHERE v.company_id=c
                  AND a IN (v.inventory_account_id,v.clearing_account_id,v.issue_account_id,v.variance_account_id))
$$;
"""

OLD_PAYABLE_ENTRY = r"""
CREATE OR REPLACE FUNCTION public.acct_payable_entry_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE j public.accounting_journalentry%ROWTYPE; source public.accounting_payableentry%ROWTYPE;
 supplier uuid; receipt_currency text; current_balance numeric; places integer;
BEGIN
 IF TG_OP <> 'INSERT' THEN
  RAISE EXCEPTION 'Supplier accounting records are immutable' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT * INTO STRICT j FROM public.accounting_journalentry WHERE id=NEW.journal_id;
 SELECT decimal_places INTO places FROM public.accounting_ledgersetup WHERE id=j.ledger_id;
 IF j.status<>'draft' OR j.origin<>'payable' OR j.created_by_id<>NEW.created_by_id
    OR j.company_id<>NEW.company_id OR j.reference<>NEW.reference
    OR NEW.amount::text='NaN' OR NEW.accrual::text='NaN' OR NEW.service_cost::text='NaN'
    OR NEW.amount<>round(NEW.amount,places) OR NEW.accrual<>round(NEW.accrual,places)
    OR NEW.service_cost<>round(NEW.service_cost,places) THEN
  RAISE EXCEPTION 'Invalid supplier journal or amount' USING ERRCODE='23514';
 END IF;
 SELECT o.supplier_id,o.currency INTO supplier,receipt_currency
 FROM public.purchasing_goodsreceipt r JOIN public.purchasing_purchaseorder o ON o.id=r.order_id
 WHERE r.id=NEW.receipt_id AND r.reversed_at IS NULL;
 IF NEW.receipt_id IS NOT NULL AND (supplier IS DISTINCT FROM NEW.supplier_id
    OR receipt_currency IS DISTINCT FROM (SELECT currency FROM public.accounting_ledgersetup WHERE id=j.ledger_id)) THEN
  RAISE EXCEPTION 'Invalid supplier receipt or currency' USING ERRCODE='23514';
 END IF;
 IF EXISTS (SELECT 1 FROM public.accounting_payableentry p JOIN public.accounting_journalentry x
            ON x.id=p.journal_id WHERE p.receipt_id=NEW.receipt_id AND x.entry_date>j.entry_date) THEN
  RAISE EXCEPTION 'Supplier document dates cannot move backwards' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_supplier_bill_dates(NEW,j.entry_date);
 IF NEW.reverses_id IS NOT NULL THEN
  SELECT * INTO STRICT source FROM public.accounting_payableentry WHERE id=NEW.reverses_id;
  IF source.reverses_id IS NOT NULL OR j.reverses_id IS DISTINCT FROM source.journal_id
    OR (NEW.kind,NEW.setup_id,NEW.supplier_id,NEW.supplier_name,NEW.receipt_id,NEW.bill_id,
        NEW.stock_return_id,NEW.reference,NEW.amount,NEW.accrual,NEW.service_cost,NEW.due_date,NEW.has_matches,NEW.target_bill_id,NEW.opening_id,NEW.expense_account_id)
    IS DISTINCT FROM (source.kind,source.setup_id,source.supplier_id,source.supplier_name,source.receipt_id,
        source.bill_id,source.stock_return_id,source.reference,source.amount,source.accrual,source.service_cost,source.due_date,source.has_matches,source.target_bill_id,source.opening_id,source.expense_account_id)
    OR EXISTS (SELECT 1 FROM public.accounting_payableentry p WHERE (p.bill_id=source.id OR p.target_bill_id=source.id)
              AND p.reverses_id IS NULL AND NOT EXISTS
              (SELECT 1 FROM public.accounting_payableentry r WHERE r.reverses_id=p.id)) THEN
   RAISE EXCEPTION 'Invalid supplier transaction reversal' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF j.reverses_id IS NOT NULL OR EXISTS (
  SELECT 1 FROM public.accounting_payableentry p
  WHERE p.company_id=NEW.company_id AND p.kind=NEW.kind AND p.reverses_id IS NULL
   AND ((p.supplier_id=NEW.supplier_id AND p.reference=NEW.reference)
    OR (NEW.kind='bill' AND NOT NEW.has_matches AND NOT p.has_matches AND p.receipt_id=NEW.receipt_id)
    OR (NEW.kind='credit' AND p.stock_return_id=NEW.stock_return_id))
   AND NOT EXISTS (SELECT 1 FROM public.accounting_payableentry r WHERE r.reverses_id=p.id)
 ) THEN RAISE EXCEPTION 'Supplier document is already posted' USING ERRCODE='23514'; END IF;

 IF NEW.kind='credit' AND NEW.opening_id IS NOT NULL THEN
  IF NEW.receipt_id IS NOT NULL OR NEW.bill_id IS NOT NULL OR NEW.target_bill_id IS NOT NULL
     OR NEW.stock_return_id IS NOT NULL OR NEW.expense_account_id IS NOT NULL OR NEW.has_matches
     OR NEW.accrual<>0 OR NEW.service_cost<>0 OR NEW.due_date IS NOT NULL
     OR NOT EXISTS (
      SELECT 1 FROM public.accounting_payableopening b
      JOIN public.masters_partner mp ON mp.id=NEW.supplier_id AND mp.company_id=NEW.company_id
      WHERE b.id=NEW.opening_id AND b.company_id=NEW.company_id AND b.setup_id=NEW.setup_id
        AND b.created_by_id=NEW.created_by_id AND b.entry_date=j.entry_date
        AND mp.is_active AND mp.is_supplier AND mp.name=NEW.supplier_name
        AND (SELECT count(*) FROM public.accounting_payableentry e
             WHERE e.opening_id=b.id AND e.kind='credit' AND e.reverses_id IS NULL)<b.credit_count
     ) THEN RAISE EXCEPTION 'Invalid or completed supplier opening credit' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
 IF NEW.kind<>'bill' THEN
  SELECT * INTO STRICT source FROM public.accounting_payableentry WHERE id=NEW.bill_id;
  IF (source.kind<>'bill' AND NOT (source.kind='credit' AND source.opening_id IS NOT NULL AND NEW.kind IN ('refund','apply_credit')))
     OR source.reverses_id IS NOT NULL OR (NEW.kind<>'credit' AND source.receipt_id IS DISTINCT FROM NEW.receipt_id)
     OR (NEW.kind='credit' AND public.acct_supplier_return_bill(NEW.receipt_id) IS DISTINCT FROM source.id)
     OR EXISTS (SELECT 1 FROM public.accounting_payableentry p WHERE p.reverses_id=source.id)
     OR NEW.service_cost<>0 THEN
   RAISE EXCEPTION 'Invalid active supplier bill' USING ERRCODE='23514';
  END IF;
 END IF;
 IF NEW.kind='bill' THEN

  IF NEW.opening_id IS NOT NULL THEN
   IF NOT EXISTS (
    SELECT 1 FROM public.accounting_payableopening b
    JOIN public.masters_partner mp ON mp.id=NEW.supplier_id AND mp.company_id=NEW.company_id
    WHERE b.id=NEW.opening_id AND b.company_id=NEW.company_id AND b.setup_id=NEW.setup_id
      AND b.created_by_id=NEW.created_by_id AND b.entry_date=j.entry_date
      AND mp.is_active AND mp.is_supplier AND mp.name=NEW.supplier_name
      AND (SELECT count(*) FROM public.accounting_payableentry e
           WHERE e.opening_id=b.id AND e.kind='bill' AND e.reverses_id IS NULL)<b.invoice_count
   ) THEN RAISE EXCEPTION 'Invalid or completed supplier opening batch' USING ERRCODE='23514'; END IF;
   RETURN NEW;
  END IF;

  IF NEW.expense_account_id IS NOT NULL THEN
   IF NEW.receipt_id IS NOT NULL OR NEW.has_matches OR NEW.accrual<>0 OR NEW.service_cost<>0
      OR NOT EXISTS (
       SELECT 1 FROM public.accounting_account a
       JOIN public.accounting_payablesetup s ON s.id=NEW.setup_id AND s.company_id=NEW.company_id
       JOIN public.masters_partner mp ON mp.id=NEW.supplier_id AND mp.company_id=NEW.company_id
       WHERE a.id=NEW.expense_account_id AND a.company_id=NEW.company_id
         AND a.kind='expense' AND a.is_active
         AND a.id NOT IN (s.payable_account_id,s.bank_account_id)
         AND mp.is_active AND mp.is_supplier AND mp.name=NEW.supplier_name
      ) THEN RAISE EXCEPTION 'Invalid unmatched supplier bill account or supplier' USING ERRCODE='23514'; END IF;
   RETURN NEW;
  END IF;
  IF NEW.has_matches THEN RETURN NEW; END IF;
  IF NEW.accrual IS DISTINCT FROM coalesce((SELECT clearing_delta FROM public.accounting_stockposting
    WHERE receipt_id=NEW.receipt_id AND NOT is_reversal AND finalized),0)
    OR EXISTS (SELECT 1 FROM public.purchasing_receiptline r JOIN public.masters_item i ON i.id=r.item_id
       WHERE r.receipt_id=NEW.receipt_id AND i.kind='stock') AND NOT EXISTS (
       SELECT 1 FROM public.accounting_stockposting WHERE receipt_id=NEW.receipt_id AND NOT is_reversal AND finalized)
    OR NEW.service_cost IS DISTINCT FROM (SELECT coalesce(sum(round(r.quantity*l.unit_price,places)),0)
       FROM public.purchasing_receiptline r JOIN public.masters_item i ON i.id=r.item_id
       JOIN public.purchasing_purchaseorderline l ON l.id=r.order_line_id
       WHERE r.receipt_id=NEW.receipt_id AND i.kind='service') THEN
   RAISE EXCEPTION 'Supplier bill does not match receipt costs' USING ERRCODE='23514';
  END IF;
 ELSIF NEW.kind='credit' THEN
  IF NEW.accrual IS DISTINCT FROM (SELECT -p.clearing_delta FROM public.accounting_stockposting p
    JOIN public.purchasing_stockdocument d ON d.id=p.document_id
    WHERE d.id=NEW.stock_return_id AND d.receipt_id=NEW.receipt_id AND d.kind='supplier_return'
      AND d.reversed_at IS NULL AND NOT p.is_reversal AND p.finalized) THEN
   RAISE EXCEPTION 'Supplier credit does not match an active return' USING ERRCODE='23514';
  END IF;
 ELSE
  PERFORM public.acct_supplier_settlement_check(NEW,j.entry_date);
 END IF;
 RETURN NEW;
END $function$
"""

OLD_PAYABLE_JOURNAL = r"""
CREATE OR REPLACE FUNCTION public.acct_payable_journal_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE p public.accounting_payableentry%ROWTYPE; s public.accounting_payablesetup%ROWTYPE; clearing uuid;
BEGIN
 IF NEW.origin<>'payable' THEN RETURN NEW; END IF;
 IF NEW.independent_posting OR NEW.status='cancelled' THEN
  RAISE EXCEPTION 'Invalid supplier journal policy' USING ERRCODE='23514';
 END IF;
 IF NEW.status<>'posted' THEN RETURN NEW; END IF;
 SELECT * INTO p FROM public.accounting_payableentry WHERE journal_id=NEW.id AND company_id=NEW.company_id;
 IF NOT FOUND OR NEW.posted_by_id<>p.created_by_id THEN
  RAISE EXCEPTION 'Supplier journal requires its source' USING ERRCODE='23514';
 END IF;

 PERFORM public.acct_company_lock(p.company_id);
 PERFORM public.acct_supplier_bill_dates(p,NEW.entry_date);
 PERFORM public.acct_supplier_settlement_check(p,NEW.entry_date);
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

 SELECT * INTO STRICT s FROM public.accounting_payablesetup WHERE id=p.setup_id;


 IF p.opening_id IS NOT NULL THEN
  IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
     OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      JOIN public.accounting_payableopening b ON b.id=p.opening_id
      JOIN public.accounting_account a ON a.id=b.offset_account_id AND a.kind='equity' AND a.is_active
      WHERE l.journal_id=NEW.id AND l.account_id=b.offset_account_id
        AND l.debit=CASE WHEN p.kind='credit' THEN 0 ELSE p.amount END
        AND l.credit=CASE WHEN p.kind='credit' THEN p.amount ELSE 0 END
        AND b.entry_date=NEW.entry_date
     ) OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      WHERE l.journal_id=NEW.id AND l.account_id=s.payable_account_id
        AND l.credit=CASE WHEN p.kind='credit' THEN 0 ELSE p.amount END
        AND l.debit=CASE WHEN p.kind='credit' THEN p.amount ELSE 0 END
     )
  THEN RAISE EXCEPTION 'Supplier opening journal requires the declared equity and payable accounts' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;

 IF p.expense_account_id IS NOT NULL THEN
  IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
     OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      JOIN public.accounting_account a ON a.id=p.expense_account_id AND a.kind='expense' AND a.is_active
      WHERE l.journal_id=NEW.id AND l.account_id=p.expense_account_id
        AND l.debit=p.amount AND l.credit=0
     ) OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      WHERE l.journal_id=NEW.id AND l.account_id=s.payable_account_id AND l.credit=p.amount AND l.debit=0
     )
  THEN RAISE EXCEPTION 'Unmatched supplier bill journal requires its expense and payable accounts' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
 IF p.kind='apply_credit' THEN
  IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
    OR NOT EXISTS (
     SELECT 1 FROM public.accounting_journalline
     WHERE journal_id=NEW.id AND account_id=s.payable_account_id AND debit=p.amount AND credit=0
    ) OR NOT EXISTS (
     SELECT 1 FROM public.accounting_journalline
     WHERE journal_id=NEW.id AND account_id=s.payable_account_id AND credit=p.amount AND debit=0
    )
  THEN RAISE EXCEPTION 'Credit application requires equal payable control entries' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
 SELECT stock.clearing_account_id INTO clearing FROM public.accounting_stockvaluationsetup stock WHERE company_id=p.company_id;
 IF clearing=s.payable_account_id THEN
  RAISE EXCEPTION 'Receipt accrual and AP accounts must differ' USING ERRCODE='23514';
 END IF;
 IF EXISTS (
  WITH expected(account, amount) AS (
   SELECT s.payable_account_id, CASE WHEN p.kind IN ('bill','refund') THEN -p.amount ELSE p.amount END
   UNION ALL SELECT clearing, CASE WHEN p.kind='bill' THEN p.accrual ELSE -p.accrual END
   UNION ALL SELECT s.service_account_id, p.service_cost
   UNION ALL SELECT s.variance_account_id, CASE WHEN p.kind='bill' THEN p.amount-p.accrual-p.service_cost
       WHEN p.kind='credit' THEN p.accrual-p.amount ELSE 0 END
   UNION ALL SELECT s.bank_account_id, CASE WHEN p.kind='payment' THEN -p.amount WHEN p.kind='refund' THEN p.amount ELSE 0 END
  ), actual(account, debit, credit) AS (
   SELECT account_id,sum(debit),sum(credit) FROM public.accounting_journalline
   WHERE journal_id=NEW.id GROUP BY account_id
  )
  SELECT 1 FROM (SELECT account,sum(amount) amount FROM expected GROUP BY account) e
  FULL JOIN actual a USING(account)
  WHERE greatest(coalesce(e.amount,0),0)<>coalesce(a.debit,0)
     OR greatest(-coalesce(e.amount,0),0)<>coalesce(a.credit,0)
 ) THEN RAISE EXCEPTION 'Supplier journal does not match its source' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $function$
"""

OLD_RECEIVABLE_ENTRY = r"""
CREATE OR REPLACE FUNCTION public.acct_receivable_entry_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE j public.accounting_journalentry%ROWTYPE;
 source public.accounting_receivableentry%ROWTYPE;
 places integer; currency text; fulfilled_on date; source_currency text; open_balance numeric; returned_lines integer; expected_credit numeric;
BEGIN
 IF TG_OP<>'INSERT' THEN
  RAISE EXCEPTION 'Customer accounting records are immutable' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT * INTO STRICT j FROM public.accounting_journalentry WHERE id=NEW.journal_id;
 SELECT l.decimal_places,l.currency INTO places,currency
 FROM public.accounting_ledgersetup l WHERE l.id=j.ledger_id;
 IF NEW.fulfillment_id IS NULL THEN
  PERFORM public.acct_receivable_opening_entry(NEW,j,places);
  RETURN NEW;
 END IF;
 SELECT (f.created_at AT TIME ZONE c.timezone)::date,o.currency INTO fulfilled_on,source_currency
 FROM public.sales_salesfulfillment f
 JOIN public.sales_salesorder o ON o.id=f.order_id
 JOIN public.foundation_company c ON c.id=f.company_id
 WHERE f.id=NEW.fulfillment_id AND f.company_id=NEW.company_id AND f.status='posted';
 IF j.status<>'draft' OR j.origin<>'receivable' OR j.company_id<>NEW.company_id
    OR j.created_by_id<>NEW.created_by_id OR j.reference<>NEW.reference OR j.independent_posting
    OR NEW.amount::text='NaN' OR NEW.amount<>round(NEW.amount,places)
    OR fulfilled_on IS NULL OR j.entry_date<fulfilled_on OR currency IS DISTINCT FROM source_currency
    OR EXISTS (
        SELECT 1 FROM public.accounting_receivableentry p
        JOIN public.accounting_journalentry x ON x.id=p.journal_id
        LEFT JOIN public.accounting_receivableentry dest ON dest.id=p.target_invoice_id
        WHERE (p.fulfillment_id=NEW.fulfillment_id OR dest.fulfillment_id=NEW.fulfillment_id)
          AND x.entry_date>j.entry_date
    ) THEN
  RAISE EXCEPTION 'Invalid customer journal, amount or fulfillment' USING ERRCODE='23514';
 END IF;
 IF NEW.reverses_id IS NOT NULL THEN
  SELECT * INTO STRICT source FROM public.accounting_receivableentry WHERE id=NEW.reverses_id;
  IF source.reverses_id IS NOT NULL OR j.reverses_id IS DISTINCT FROM source.journal_id
     OR (NEW.kind,NEW.setup_id,NEW.fulfillment_id,NEW.invoice_id,NEW.amount,NEW.reference,NEW.due_date,NEW.stock_return_id,NEW.target_invoice_id)
        IS DISTINCT FROM
        (source.kind,source.setup_id,source.fulfillment_id,source.invoice_id,source.amount,source.reference,source.due_date,source.stock_return_id,source.target_invoice_id)
     OR (source.kind='credit' AND EXISTS (
        SELECT 1 FROM public.accounting_receivableentry p
        WHERE p.invoice_id=source.invoice_id AND p.kind='credit' AND p.reverses_id IS NULL
        AND (p.created_at,p.id)>(source.created_at,source.id)
        AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)
     ))
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry p
        WHERE (p.invoice_id=source.id OR p.target_invoice_id=source.id) AND p.reverses_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)) THEN
   RAISE EXCEPTION 'Invalid customer reversal or dependent collections' USING ERRCODE='23514';
  END IF;
  PERFORM public.acct_credit_settlement_check(NEW,j.entry_date);
  RETURN NEW;
 END IF;
 IF j.reverses_id IS NOT NULL OR btrim(NEW.reference)='' OR EXISTS (
    SELECT 1 FROM public.accounting_receivableentry p
    WHERE p.company_id=NEW.company_id AND p.kind=NEW.kind AND p.reverses_id IS NULL
      AND ((NEW.kind='invoice' AND p.fulfillment_id=NEW.fulfillment_id)
           OR (NEW.kind IN ('collection','refund') AND p.reference=NEW.reference AND (NEW.allocation_token IS NULL OR p.allocation_token IS DISTINCT FROM NEW.allocation_token)))
      AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)
 ) THEN RAISE EXCEPTION 'Duplicate customer invoice or collection reference' USING ERRCODE='23514'; END IF;
 IF NEW.kind='invoice' THEN
  IF NEW.due_date<j.entry_date OR NEW.amount IS DISTINCT FROM (
    SELECT sum(round(l.quantity*ol.unit_price,places))
    FROM public.sales_salesfulfillmentline l JOIN public.sales_salesorderline ol ON ol.id=l.order_line_id
    WHERE l.fulfillment_id=NEW.fulfillment_id
  ) THEN RAISE EXCEPTION 'Invoice does not match fulfilled quantities and prices' USING ERRCODE='23514'; END IF;
 ELSE
  SELECT * INTO STRICT source FROM public.accounting_receivableentry WHERE id=NEW.invoice_id;
  IF source.kind<>'invoice' OR source.reverses_id IS NOT NULL OR source.fulfillment_id<>NEW.fulfillment_id
     OR source.setup_id<>NEW.setup_id
     OR NOT EXISTS (SELECT 1 FROM public.accounting_journalentry WHERE id=source.journal_id AND status='posted')
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry WHERE reverses_id=source.id) THEN
   RAISE EXCEPTION 'Collection requires an active customer invoice' USING ERRCODE='23514';
  END IF;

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
  PERFORM public.acct_credit_settlement_check(NEW,j.entry_date);
 END IF;
 RETURN NEW;
END $function$
"""

OLD_RECEIVABLE_JOURNAL = r"""
CREATE OR REPLACE FUNCTION public.acct_receivable_journal_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE p public.accounting_receivableentry%ROWTYPE; s public.accounting_receivablesetup%ROWTYPE;
 debit_account uuid; credit_account uuid;
BEGIN
 IF NEW.origin<>'receivable' THEN RETURN NEW; END IF;
 IF TG_OP='INSERT' THEN
  IF NEW.independent_posting OR NEW.status<>'draft' THEN
   RAISE EXCEPTION 'Invalid customer source journal' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF OLD.status='draft' AND (
    NEW.status='cancelled' OR (NEW.entry_date,NEW.period_id,NEW.reference)
    IS DISTINCT FROM (OLD.entry_date,OLD.period_id,OLD.reference)
 ) THEN RAISE EXCEPTION 'Correct customer accounting through its source document' USING ERRCODE='23514'; END IF;
 IF NEW.status<>'posted' OR OLD.status='posted' THEN RETURN NEW; END IF;
 SELECT * INTO p FROM public.accounting_receivableentry WHERE journal_id=NEW.id AND company_id=NEW.company_id;
 IF NOT FOUND OR NEW.posted_by_id<>p.created_by_id THEN
  RAISE EXCEPTION 'Customer journal requires its source document' USING ERRCODE='23514';
 END IF;

 PERFORM public.acct_company_lock(NEW.company_id);
 PERFORM public.acct_credit_settlement_check(p,NEW.entry_date);
 IF p.reverses_id IS NOT NULL THEN RETURN NEW; END IF;

 SELECT * INTO STRICT s FROM public.accounting_receivablesetup WHERE id=p.setup_id;
 IF p.opening_id IS NOT NULL THEN
  s.revenue_account_id := (SELECT offset_account_id
   FROM public.accounting_receivableopening WHERE id=p.opening_id);
 END IF;

 debit_account=CASE WHEN p.kind IN ('invoice','refund','apply_credit') THEN s.receivable_account_id
                    WHEN p.kind='credit' THEN s.revenue_account_id ELSE s.bank_account_id END;
 credit_account=CASE WHEN p.kind='invoice' THEN s.revenue_account_id
                     WHEN p.kind='refund' THEN s.bank_account_id ELSE s.receivable_account_id END;
 IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
    OR NOT EXISTS (SELECT 1 FROM public.accounting_journalline
                   WHERE journal_id=NEW.id AND account_id=debit_account AND debit=p.amount AND credit=0)
    OR NOT EXISTS (SELECT 1 FROM public.accounting_journalline
                   WHERE journal_id=NEW.id AND account_id=credit_account AND credit=p.amount AND debit=0) THEN
  RAISE EXCEPTION 'Customer journal does not match its source' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $function$
"""

OLD_RECEIVABLE_OPENING = r"""
CREATE OR REPLACE FUNCTION public.acct_receivable_opening_entry(n accounting_receivableentry, j accounting_journalentry, places integer)
 RETURNS void
 LANGUAGE plpgsql
AS $function$
DECLARE source public.accounting_receivableentry%ROWTYPE; refs uuid[];
BEGIN
 IF j.status<>'draft' OR j.origin<>'receivable' OR j.company_id<>n.company_id
    OR j.created_by_id<>n.created_by_id OR j.reference<>n.reference OR j.independent_posting
    OR n.amount::text='NaN' OR n.amount<>round(n.amount,places) OR btrim(n.reference)=''
    OR n.customer_id IS NULL OR NOT EXISTS (
     SELECT 1 FROM public.accounting_ledgersetup l
     JOIN public.foundation_company c ON c.id=n.company_id AND c.currency=l.currency
     WHERE l.id=j.ledger_id
    ) THEN RAISE EXCEPTION 'Invalid customer journal, amount or customer' USING ERRCODE='23514'; END IF;
 refs := ARRAY[n.invoice_id,n.target_invoice_id,
               CASE WHEN n.kind IN ('invoice','credit') THEN n.reverses_id END];
 IF EXISTS (
   SELECT 1 FROM public.accounting_receivableentry e
   JOIN public.accounting_journalentry x ON x.id=e.journal_id AND x.status='posted'
   WHERE e.company_id=n.company_id AND x.entry_date>j.entry_date
   AND (e.id=ANY(refs) OR e.invoice_id=ANY(refs) OR e.target_invoice_id=ANY(refs)
        OR e.reverses_id=ANY(refs))
 ) THEN RAISE EXCEPTION 'Customer posting dates cannot move backwards for these documents' USING ERRCODE='23514'; END IF;
 IF n.reverses_id IS NOT NULL THEN
  SELECT * INTO STRICT source FROM public.accounting_receivableentry WHERE id=n.reverses_id;
  IF source.reverses_id IS NOT NULL OR j.reverses_id IS DISTINCT FROM source.journal_id
     OR (n.kind,n.setup_id,n.fulfillment_id,n.opening_id,n.customer_id,n.customer_name,
         n.document_date,n.invoice_id,n.amount,n.reference,n.due_date,n.stock_return_id,
         n.target_invoice_id)
        IS DISTINCT FROM
        (source.kind,source.setup_id,source.fulfillment_id,source.opening_id,source.customer_id,
         source.customer_name,source.document_date,source.invoice_id,source.amount,
         source.reference,source.due_date,source.stock_return_id,source.target_invoice_id)
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry p
        WHERE (p.invoice_id=source.id OR p.target_invoice_id=source.id) AND p.reverses_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id))
  THEN RAISE EXCEPTION 'Invalid customer reversal or dependent settlements' USING ERRCODE='23514'; END IF;
  PERFORM public.acct_credit_settlement_check(n,j.entry_date);
  RETURN;
 END IF;
 IF j.reverses_id IS NOT NULL THEN
  RAISE EXCEPTION 'Invalid customer journal, amount or customer' USING ERRCODE='23514';
 END IF;
 IF n.kind IN ('invoice','credit') THEN
  IF n.document_date IS NULL OR n.document_date>j.entry_date
     OR (n.kind='invoice' AND n.due_date IS NULL)
     OR EXISTS (
      SELECT 1 FROM public.accounting_receivableentry e
      WHERE e.opening_id=n.opening_id AND e.kind=n.kind AND e.reference=n.reference
        AND e.reverses_id IS NULL
     ) OR NOT EXISTS (
      SELECT 1 FROM public.accounting_receivableopening b
      JOIN public.masters_partner mp ON mp.id=n.customer_id AND mp.company_id=n.company_id
      WHERE b.id=n.opening_id AND b.company_id=n.company_id AND b.setup_id=n.setup_id
        AND b.created_by_id=n.created_by_id AND b.entry_date=j.entry_date
        AND mp.is_active AND mp.is_customer AND mp.name=n.customer_name
        AND (SELECT count(*) FROM public.accounting_receivableentry e
             WHERE e.opening_id=b.id AND e.kind=n.kind AND e.reverses_id IS NULL)
            <CASE WHEN n.kind='invoice' THEN b.invoice_count ELSE b.credit_count END
     ) THEN RAISE EXCEPTION 'Invalid or completed customer opening batch' USING ERRCODE='23514'; END IF;
  RETURN;
 END IF;
 IF n.kind IN ('collection','refund') AND EXISTS (
    SELECT 1 FROM public.accounting_receivableentry p
    WHERE p.company_id=n.company_id AND p.kind=n.kind AND p.reverses_id IS NULL
      AND p.reference=n.reference
      AND (n.allocation_token IS NULL OR p.allocation_token IS DISTINCT FROM n.allocation_token)
      AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)
 ) THEN RAISE EXCEPTION 'Duplicate customer invoice or collection reference' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_credit_settlement_check(n,j.entry_date);
END $function$
"""

NEW_PAYABLE_ENTRY = r"""
CREATE OR REPLACE FUNCTION public.acct_payable_entry_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE j public.accounting_journalentry%ROWTYPE; source public.accounting_payableentry%ROWTYPE;
 supplier uuid; receipt_currency text; current_balance numeric; places integer;
BEGIN
 IF TG_OP <> 'INSERT' THEN
  RAISE EXCEPTION 'Supplier accounting records are immutable' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF NEW.bank_account_id IS NOT NULL AND (NEW.kind NOT IN ('payment','refund')
    OR (NEW.reverses_id IS NULL AND NOT public.acct_settlement_bank_ok(NEW.company_id,NEW.bank_account_id))) THEN
  RAISE EXCEPTION 'Invalid settlement cash or bank account' USING ERRCODE='23514';
 END IF;
 SELECT * INTO STRICT j FROM public.accounting_journalentry WHERE id=NEW.journal_id;
 SELECT decimal_places INTO places FROM public.accounting_ledgersetup WHERE id=j.ledger_id;
 IF j.status<>'draft' OR j.origin<>'payable' OR j.created_by_id<>NEW.created_by_id
    OR j.company_id<>NEW.company_id OR j.reference<>NEW.reference
    OR NEW.amount::text='NaN' OR NEW.accrual::text='NaN' OR NEW.service_cost::text='NaN'
    OR NEW.amount<>round(NEW.amount,places) OR NEW.accrual<>round(NEW.accrual,places)
    OR NEW.service_cost<>round(NEW.service_cost,places) THEN
  RAISE EXCEPTION 'Invalid supplier journal or amount' USING ERRCODE='23514';
 END IF;
 SELECT o.supplier_id,o.currency INTO supplier,receipt_currency
 FROM public.purchasing_goodsreceipt r JOIN public.purchasing_purchaseorder o ON o.id=r.order_id
 WHERE r.id=NEW.receipt_id AND r.reversed_at IS NULL;
 IF NEW.receipt_id IS NOT NULL AND (supplier IS DISTINCT FROM NEW.supplier_id
    OR receipt_currency IS DISTINCT FROM (SELECT currency FROM public.accounting_ledgersetup WHERE id=j.ledger_id)) THEN
  RAISE EXCEPTION 'Invalid supplier receipt or currency' USING ERRCODE='23514';
 END IF;
 IF EXISTS (SELECT 1 FROM public.accounting_payableentry p JOIN public.accounting_journalentry x
            ON x.id=p.journal_id WHERE p.receipt_id=NEW.receipt_id AND x.entry_date>j.entry_date) THEN
  RAISE EXCEPTION 'Supplier document dates cannot move backwards' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_supplier_bill_dates(NEW,j.entry_date);
 IF NEW.reverses_id IS NOT NULL THEN
  SELECT * INTO STRICT source FROM public.accounting_payableentry WHERE id=NEW.reverses_id;
  IF source.reverses_id IS NOT NULL OR j.reverses_id IS DISTINCT FROM source.journal_id
    OR (NEW.kind,NEW.setup_id,NEW.supplier_id,NEW.supplier_name,NEW.receipt_id,NEW.bill_id,
        NEW.stock_return_id,NEW.reference,NEW.amount,NEW.accrual,NEW.service_cost,NEW.due_date,NEW.has_matches,NEW.target_bill_id,NEW.opening_id,NEW.expense_account_id,NEW.bank_account_id)
    IS DISTINCT FROM (source.kind,source.setup_id,source.supplier_id,source.supplier_name,source.receipt_id,
        source.bill_id,source.stock_return_id,source.reference,source.amount,source.accrual,source.service_cost,source.due_date,source.has_matches,source.target_bill_id,source.opening_id,source.expense_account_id,source.bank_account_id)
    OR EXISTS (SELECT 1 FROM public.accounting_payableentry p WHERE (p.bill_id=source.id OR p.target_bill_id=source.id)
              AND p.reverses_id IS NULL AND NOT EXISTS
              (SELECT 1 FROM public.accounting_payableentry r WHERE r.reverses_id=p.id)) THEN
   RAISE EXCEPTION 'Invalid supplier transaction reversal' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF j.reverses_id IS NOT NULL OR EXISTS (
  SELECT 1 FROM public.accounting_payableentry p
  WHERE p.company_id=NEW.company_id AND p.kind=NEW.kind AND p.reverses_id IS NULL
   AND ((p.supplier_id=NEW.supplier_id AND p.reference=NEW.reference)
    OR (NEW.kind='bill' AND NOT NEW.has_matches AND NOT p.has_matches AND p.receipt_id=NEW.receipt_id)
    OR (NEW.kind='credit' AND p.stock_return_id=NEW.stock_return_id))
   AND NOT EXISTS (SELECT 1 FROM public.accounting_payableentry r WHERE r.reverses_id=p.id)
 ) THEN RAISE EXCEPTION 'Supplier document is already posted' USING ERRCODE='23514'; END IF;

 IF NEW.kind='credit' AND NEW.opening_id IS NOT NULL THEN
  IF NEW.receipt_id IS NOT NULL OR NEW.bill_id IS NOT NULL OR NEW.target_bill_id IS NOT NULL
     OR NEW.stock_return_id IS NOT NULL OR NEW.expense_account_id IS NOT NULL OR NEW.has_matches
     OR NEW.accrual<>0 OR NEW.service_cost<>0 OR NEW.due_date IS NOT NULL
     OR NOT EXISTS (
      SELECT 1 FROM public.accounting_payableopening b
      JOIN public.masters_partner mp ON mp.id=NEW.supplier_id AND mp.company_id=NEW.company_id
      WHERE b.id=NEW.opening_id AND b.company_id=NEW.company_id AND b.setup_id=NEW.setup_id
        AND b.created_by_id=NEW.created_by_id AND b.entry_date=j.entry_date
        AND mp.is_active AND mp.is_supplier AND mp.name=NEW.supplier_name
        AND (SELECT count(*) FROM public.accounting_payableentry e
             WHERE e.opening_id=b.id AND e.kind='credit' AND e.reverses_id IS NULL)<b.credit_count
     ) THEN RAISE EXCEPTION 'Invalid or completed supplier opening credit' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
 IF NEW.kind<>'bill' THEN
  SELECT * INTO STRICT source FROM public.accounting_payableentry WHERE id=NEW.bill_id;
  IF (source.kind<>'bill' AND NOT (source.kind='credit' AND source.opening_id IS NOT NULL AND NEW.kind IN ('refund','apply_credit')))
     OR source.reverses_id IS NOT NULL OR (NEW.kind<>'credit' AND source.receipt_id IS DISTINCT FROM NEW.receipt_id)
     OR (NEW.kind='credit' AND public.acct_supplier_return_bill(NEW.receipt_id) IS DISTINCT FROM source.id)
     OR EXISTS (SELECT 1 FROM public.accounting_payableentry p WHERE p.reverses_id=source.id)
     OR NEW.service_cost<>0 THEN
   RAISE EXCEPTION 'Invalid active supplier bill' USING ERRCODE='23514';
  END IF;
 END IF;
 IF NEW.kind='bill' THEN

  IF NEW.opening_id IS NOT NULL THEN
   IF NOT EXISTS (
    SELECT 1 FROM public.accounting_payableopening b
    JOIN public.masters_partner mp ON mp.id=NEW.supplier_id AND mp.company_id=NEW.company_id
    WHERE b.id=NEW.opening_id AND b.company_id=NEW.company_id AND b.setup_id=NEW.setup_id
      AND b.created_by_id=NEW.created_by_id AND b.entry_date=j.entry_date
      AND mp.is_active AND mp.is_supplier AND mp.name=NEW.supplier_name
      AND (SELECT count(*) FROM public.accounting_payableentry e
           WHERE e.opening_id=b.id AND e.kind='bill' AND e.reverses_id IS NULL)<b.invoice_count
   ) THEN RAISE EXCEPTION 'Invalid or completed supplier opening batch' USING ERRCODE='23514'; END IF;
   RETURN NEW;
  END IF;

  IF NEW.expense_account_id IS NOT NULL THEN
   IF NEW.receipt_id IS NOT NULL OR NEW.has_matches OR NEW.accrual<>0 OR NEW.service_cost<>0
      OR NOT EXISTS (
       SELECT 1 FROM public.accounting_account a
       JOIN public.accounting_payablesetup s ON s.id=NEW.setup_id AND s.company_id=NEW.company_id
       JOIN public.masters_partner mp ON mp.id=NEW.supplier_id AND mp.company_id=NEW.company_id
       WHERE a.id=NEW.expense_account_id AND a.company_id=NEW.company_id
         AND a.kind='expense' AND a.is_active
         AND a.id NOT IN (s.payable_account_id,s.bank_account_id)
         AND mp.is_active AND mp.is_supplier AND mp.name=NEW.supplier_name
      ) THEN RAISE EXCEPTION 'Invalid unmatched supplier bill account or supplier' USING ERRCODE='23514'; END IF;
   RETURN NEW;
  END IF;
  IF NEW.has_matches THEN RETURN NEW; END IF;
  IF NEW.accrual IS DISTINCT FROM coalesce((SELECT clearing_delta FROM public.accounting_stockposting
    WHERE receipt_id=NEW.receipt_id AND NOT is_reversal AND finalized),0)
    OR EXISTS (SELECT 1 FROM public.purchasing_receiptline r JOIN public.masters_item i ON i.id=r.item_id
       WHERE r.receipt_id=NEW.receipt_id AND i.kind='stock') AND NOT EXISTS (
       SELECT 1 FROM public.accounting_stockposting WHERE receipt_id=NEW.receipt_id AND NOT is_reversal AND finalized)
    OR NEW.service_cost IS DISTINCT FROM (SELECT coalesce(sum(round(r.quantity*l.unit_price,places)),0)
       FROM public.purchasing_receiptline r JOIN public.masters_item i ON i.id=r.item_id
       JOIN public.purchasing_purchaseorderline l ON l.id=r.order_line_id
       WHERE r.receipt_id=NEW.receipt_id AND i.kind='service') THEN
   RAISE EXCEPTION 'Supplier bill does not match receipt costs' USING ERRCODE='23514';
  END IF;
 ELSIF NEW.kind='credit' THEN
  IF NEW.accrual IS DISTINCT FROM (SELECT -p.clearing_delta FROM public.accounting_stockposting p
    JOIN public.purchasing_stockdocument d ON d.id=p.document_id
    WHERE d.id=NEW.stock_return_id AND d.receipt_id=NEW.receipt_id AND d.kind='supplier_return'
      AND d.reversed_at IS NULL AND NOT p.is_reversal AND p.finalized) THEN
   RAISE EXCEPTION 'Supplier credit does not match an active return' USING ERRCODE='23514';
  END IF;
 ELSE
  PERFORM public.acct_supplier_settlement_check(NEW,j.entry_date);
 END IF;
 RETURN NEW;
END $function$
"""

NEW_PAYABLE_JOURNAL = r"""
CREATE OR REPLACE FUNCTION public.acct_payable_journal_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE p public.accounting_payableentry%ROWTYPE; s public.accounting_payablesetup%ROWTYPE; clearing uuid;
BEGIN
 IF NEW.origin<>'payable' THEN RETURN NEW; END IF;
 IF NEW.independent_posting OR NEW.status='cancelled' THEN
  RAISE EXCEPTION 'Invalid supplier journal policy' USING ERRCODE='23514';
 END IF;
 IF NEW.status<>'posted' THEN RETURN NEW; END IF;
 SELECT * INTO p FROM public.accounting_payableentry WHERE journal_id=NEW.id AND company_id=NEW.company_id;
 IF NOT FOUND OR NEW.posted_by_id<>p.created_by_id THEN
  RAISE EXCEPTION 'Supplier journal requires its source' USING ERRCODE='23514';
 END IF;

 PERFORM public.acct_company_lock(p.company_id);
 PERFORM public.acct_supplier_bill_dates(p,NEW.entry_date);
 PERFORM public.acct_supplier_settlement_check(p,NEW.entry_date);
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

 SELECT * INTO STRICT s FROM public.accounting_payablesetup WHERE id=p.setup_id;


 IF p.opening_id IS NOT NULL THEN
  IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
     OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      JOIN public.accounting_payableopening b ON b.id=p.opening_id
      JOIN public.accounting_account a ON a.id=b.offset_account_id AND a.kind='equity' AND a.is_active
      WHERE l.journal_id=NEW.id AND l.account_id=b.offset_account_id
        AND l.debit=CASE WHEN p.kind='credit' THEN 0 ELSE p.amount END
        AND l.credit=CASE WHEN p.kind='credit' THEN p.amount ELSE 0 END
        AND b.entry_date=NEW.entry_date
     ) OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      WHERE l.journal_id=NEW.id AND l.account_id=s.payable_account_id
        AND l.credit=CASE WHEN p.kind='credit' THEN 0 ELSE p.amount END
        AND l.debit=CASE WHEN p.kind='credit' THEN p.amount ELSE 0 END
     )
  THEN RAISE EXCEPTION 'Supplier opening journal requires the declared equity and payable accounts' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;

 IF p.expense_account_id IS NOT NULL THEN
  IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
     OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      JOIN public.accounting_account a ON a.id=p.expense_account_id AND a.kind='expense' AND a.is_active
      WHERE l.journal_id=NEW.id AND l.account_id=p.expense_account_id
        AND l.debit=p.amount AND l.credit=0
     ) OR NOT EXISTS (
      SELECT 1 FROM public.accounting_journalline l
      WHERE l.journal_id=NEW.id AND l.account_id=s.payable_account_id AND l.credit=p.amount AND l.debit=0
     )
  THEN RAISE EXCEPTION 'Unmatched supplier bill journal requires its expense and payable accounts' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
 IF p.kind='apply_credit' THEN
  IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
    OR NOT EXISTS (
     SELECT 1 FROM public.accounting_journalline
     WHERE journal_id=NEW.id AND account_id=s.payable_account_id AND debit=p.amount AND credit=0
    ) OR NOT EXISTS (
     SELECT 1 FROM public.accounting_journalline
     WHERE journal_id=NEW.id AND account_id=s.payable_account_id AND credit=p.amount AND debit=0
    )
  THEN RAISE EXCEPTION 'Credit application requires equal payable control entries' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
 SELECT stock.clearing_account_id INTO clearing FROM public.accounting_stockvaluationsetup stock WHERE company_id=p.company_id;
 IF clearing=s.payable_account_id THEN
  RAISE EXCEPTION 'Receipt accrual and AP accounts must differ' USING ERRCODE='23514';
 END IF;
 IF EXISTS (
  WITH expected(account, amount) AS (
   SELECT s.payable_account_id, CASE WHEN p.kind IN ('bill','refund') THEN -p.amount ELSE p.amount END
   UNION ALL SELECT clearing, CASE WHEN p.kind='bill' THEN p.accrual ELSE -p.accrual END
   UNION ALL SELECT s.service_account_id, p.service_cost
   UNION ALL SELECT s.variance_account_id, CASE WHEN p.kind='bill' THEN p.amount-p.accrual-p.service_cost
       WHEN p.kind='credit' THEN p.accrual-p.amount ELSE 0 END
   UNION ALL SELECT coalesce(p.bank_account_id,s.bank_account_id), CASE WHEN p.kind='payment' THEN -p.amount WHEN p.kind='refund' THEN p.amount ELSE 0 END
  ), actual(account, debit, credit) AS (
   SELECT account_id,sum(debit),sum(credit) FROM public.accounting_journalline
   WHERE journal_id=NEW.id GROUP BY account_id
  )
  SELECT 1 FROM (SELECT account,sum(amount) amount FROM expected GROUP BY account) e
  FULL JOIN actual a USING(account)
  WHERE greatest(coalesce(e.amount,0),0)<>coalesce(a.debit,0)
     OR greatest(-coalesce(e.amount,0),0)<>coalesce(a.credit,0)
 ) THEN RAISE EXCEPTION 'Supplier journal does not match its source' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $function$
"""

NEW_RECEIVABLE_ENTRY = r"""
CREATE OR REPLACE FUNCTION public.acct_receivable_entry_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE j public.accounting_journalentry%ROWTYPE;
 source public.accounting_receivableentry%ROWTYPE;
 places integer; currency text; fulfilled_on date; source_currency text; open_balance numeric; returned_lines integer; expected_credit numeric;
BEGIN
 IF TG_OP<>'INSERT' THEN
  RAISE EXCEPTION 'Customer accounting records are immutable' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF NEW.bank_account_id IS NOT NULL AND (NEW.kind NOT IN ('collection','refund')
    OR (NEW.reverses_id IS NULL AND NOT public.acct_settlement_bank_ok(NEW.company_id,NEW.bank_account_id))) THEN
  RAISE EXCEPTION 'Invalid settlement cash or bank account' USING ERRCODE='23514';
 END IF;
 SELECT * INTO STRICT j FROM public.accounting_journalentry WHERE id=NEW.journal_id;
 SELECT l.decimal_places,l.currency INTO places,currency
 FROM public.accounting_ledgersetup l WHERE l.id=j.ledger_id;
 IF NEW.fulfillment_id IS NULL THEN
  PERFORM public.acct_receivable_opening_entry(NEW,j,places);
  RETURN NEW;
 END IF;
 SELECT (f.created_at AT TIME ZONE c.timezone)::date,o.currency INTO fulfilled_on,source_currency
 FROM public.sales_salesfulfillment f
 JOIN public.sales_salesorder o ON o.id=f.order_id
 JOIN public.foundation_company c ON c.id=f.company_id
 WHERE f.id=NEW.fulfillment_id AND f.company_id=NEW.company_id AND f.status='posted';
 IF j.status<>'draft' OR j.origin<>'receivable' OR j.company_id<>NEW.company_id
    OR j.created_by_id<>NEW.created_by_id OR j.reference<>NEW.reference OR j.independent_posting
    OR NEW.amount::text='NaN' OR NEW.amount<>round(NEW.amount,places)
    OR fulfilled_on IS NULL OR j.entry_date<fulfilled_on OR currency IS DISTINCT FROM source_currency
    OR EXISTS (
        SELECT 1 FROM public.accounting_receivableentry p
        JOIN public.accounting_journalentry x ON x.id=p.journal_id
        LEFT JOIN public.accounting_receivableentry dest ON dest.id=p.target_invoice_id
        WHERE (p.fulfillment_id=NEW.fulfillment_id OR dest.fulfillment_id=NEW.fulfillment_id)
          AND x.entry_date>j.entry_date
    ) THEN
  RAISE EXCEPTION 'Invalid customer journal, amount or fulfillment' USING ERRCODE='23514';
 END IF;
 IF NEW.reverses_id IS NOT NULL THEN
  SELECT * INTO STRICT source FROM public.accounting_receivableentry WHERE id=NEW.reverses_id;
  IF source.reverses_id IS NOT NULL OR j.reverses_id IS DISTINCT FROM source.journal_id
     OR (NEW.kind,NEW.setup_id,NEW.fulfillment_id,NEW.invoice_id,NEW.amount,NEW.reference,NEW.due_date,NEW.stock_return_id,NEW.target_invoice_id,NEW.bank_account_id)
        IS DISTINCT FROM
        (source.kind,source.setup_id,source.fulfillment_id,source.invoice_id,source.amount,source.reference,source.due_date,source.stock_return_id,source.target_invoice_id,source.bank_account_id)
     OR (source.kind='credit' AND EXISTS (
        SELECT 1 FROM public.accounting_receivableentry p
        WHERE p.invoice_id=source.invoice_id AND p.kind='credit' AND p.reverses_id IS NULL
        AND (p.created_at,p.id)>(source.created_at,source.id)
        AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)
     ))
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry p
        WHERE (p.invoice_id=source.id OR p.target_invoice_id=source.id) AND p.reverses_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)) THEN
   RAISE EXCEPTION 'Invalid customer reversal or dependent collections' USING ERRCODE='23514';
  END IF;
  PERFORM public.acct_credit_settlement_check(NEW,j.entry_date);
  RETURN NEW;
 END IF;
 IF j.reverses_id IS NOT NULL OR btrim(NEW.reference)='' OR EXISTS (
    SELECT 1 FROM public.accounting_receivableentry p
    WHERE p.company_id=NEW.company_id AND p.kind=NEW.kind AND p.reverses_id IS NULL
      AND ((NEW.kind='invoice' AND p.fulfillment_id=NEW.fulfillment_id)
           OR (NEW.kind IN ('collection','refund') AND p.reference=NEW.reference AND (NEW.allocation_token IS NULL OR p.allocation_token IS DISTINCT FROM NEW.allocation_token)))
      AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)
 ) THEN RAISE EXCEPTION 'Duplicate customer invoice or collection reference' USING ERRCODE='23514'; END IF;
 IF NEW.kind='invoice' THEN
  IF NEW.due_date<j.entry_date OR NEW.amount IS DISTINCT FROM (
    SELECT sum(round(l.quantity*ol.unit_price,places))
    FROM public.sales_salesfulfillmentline l JOIN public.sales_salesorderline ol ON ol.id=l.order_line_id
    WHERE l.fulfillment_id=NEW.fulfillment_id
  ) THEN RAISE EXCEPTION 'Invoice does not match fulfilled quantities and prices' USING ERRCODE='23514'; END IF;
 ELSE
  SELECT * INTO STRICT source FROM public.accounting_receivableentry WHERE id=NEW.invoice_id;
  IF source.kind<>'invoice' OR source.reverses_id IS NOT NULL OR source.fulfillment_id<>NEW.fulfillment_id
     OR source.setup_id<>NEW.setup_id
     OR NOT EXISTS (SELECT 1 FROM public.accounting_journalentry WHERE id=source.journal_id AND status='posted')
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry WHERE reverses_id=source.id) THEN
   RAISE EXCEPTION 'Collection requires an active customer invoice' USING ERRCODE='23514';
  END IF;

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
  PERFORM public.acct_credit_settlement_check(NEW,j.entry_date);
 END IF;
 RETURN NEW;
END $function$
"""

NEW_RECEIVABLE_JOURNAL = r"""
CREATE OR REPLACE FUNCTION public.acct_receivable_journal_fn()
 RETURNS trigger
 LANGUAGE plpgsql
AS $function$
DECLARE p public.accounting_receivableentry%ROWTYPE; s public.accounting_receivablesetup%ROWTYPE;
 debit_account uuid; credit_account uuid; cash_account uuid;
BEGIN
 IF NEW.origin<>'receivable' THEN RETURN NEW; END IF;
 IF TG_OP='INSERT' THEN
  IF NEW.independent_posting OR NEW.status<>'draft' THEN
   RAISE EXCEPTION 'Invalid customer source journal' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF OLD.status='draft' AND (
    NEW.status='cancelled' OR (NEW.entry_date,NEW.period_id,NEW.reference)
    IS DISTINCT FROM (OLD.entry_date,OLD.period_id,OLD.reference)
 ) THEN RAISE EXCEPTION 'Correct customer accounting through its source document' USING ERRCODE='23514'; END IF;
 IF NEW.status<>'posted' OR OLD.status='posted' THEN RETURN NEW; END IF;
 SELECT * INTO p FROM public.accounting_receivableentry WHERE journal_id=NEW.id AND company_id=NEW.company_id;
 IF NOT FOUND OR NEW.posted_by_id<>p.created_by_id THEN
  RAISE EXCEPTION 'Customer journal requires its source document' USING ERRCODE='23514';
 END IF;

 PERFORM public.acct_company_lock(NEW.company_id);
 PERFORM public.acct_credit_settlement_check(p,NEW.entry_date);
 IF p.reverses_id IS NOT NULL THEN RETURN NEW; END IF;

 SELECT * INTO STRICT s FROM public.accounting_receivablesetup WHERE id=p.setup_id;
 IF p.opening_id IS NOT NULL THEN
  s.revenue_account_id := (SELECT offset_account_id
   FROM public.accounting_receivableopening WHERE id=p.opening_id);
 END IF;

 cash_account=coalesce(p.bank_account_id,s.bank_account_id);
 debit_account=CASE WHEN p.kind IN ('invoice','refund','apply_credit') THEN s.receivable_account_id
                    WHEN p.kind='credit' THEN s.revenue_account_id ELSE cash_account END;
 credit_account=CASE WHEN p.kind='invoice' THEN s.revenue_account_id
                     WHEN p.kind='refund' THEN cash_account ELSE s.receivable_account_id END;
 IF (SELECT count(*) FROM public.accounting_journalline WHERE journal_id=NEW.id)<>2
    OR NOT EXISTS (SELECT 1 FROM public.accounting_journalline
                   WHERE journal_id=NEW.id AND account_id=debit_account AND debit=p.amount AND credit=0)
    OR NOT EXISTS (SELECT 1 FROM public.accounting_journalline
                   WHERE journal_id=NEW.id AND account_id=credit_account AND credit=p.amount AND debit=0) THEN
  RAISE EXCEPTION 'Customer journal does not match its source' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $function$
"""

NEW_RECEIVABLE_OPENING = r"""
CREATE OR REPLACE FUNCTION public.acct_receivable_opening_entry(n accounting_receivableentry, j accounting_journalentry, places integer)
 RETURNS void
 LANGUAGE plpgsql
AS $function$
DECLARE source public.accounting_receivableentry%ROWTYPE; refs uuid[];
BEGIN
 IF j.status<>'draft' OR j.origin<>'receivable' OR j.company_id<>n.company_id
    OR j.created_by_id<>n.created_by_id OR j.reference<>n.reference OR j.independent_posting
    OR n.amount::text='NaN' OR n.amount<>round(n.amount,places) OR btrim(n.reference)=''
    OR n.customer_id IS NULL OR NOT EXISTS (
     SELECT 1 FROM public.accounting_ledgersetup l
     JOIN public.foundation_company c ON c.id=n.company_id AND c.currency=l.currency
     WHERE l.id=j.ledger_id
    ) THEN RAISE EXCEPTION 'Invalid customer journal, amount or customer' USING ERRCODE='23514'; END IF;
 refs := ARRAY[n.invoice_id,n.target_invoice_id,
               CASE WHEN n.kind IN ('invoice','credit') THEN n.reverses_id END];
 IF EXISTS (
   SELECT 1 FROM public.accounting_receivableentry e
   JOIN public.accounting_journalentry x ON x.id=e.journal_id AND x.status='posted'
   WHERE e.company_id=n.company_id AND x.entry_date>j.entry_date
   AND (e.id=ANY(refs) OR e.invoice_id=ANY(refs) OR e.target_invoice_id=ANY(refs)
        OR e.reverses_id=ANY(refs))
 ) THEN RAISE EXCEPTION 'Customer posting dates cannot move backwards for these documents' USING ERRCODE='23514'; END IF;
 IF n.reverses_id IS NOT NULL THEN
  SELECT * INTO STRICT source FROM public.accounting_receivableentry WHERE id=n.reverses_id;
  IF source.reverses_id IS NOT NULL OR j.reverses_id IS DISTINCT FROM source.journal_id
     OR (n.kind,n.setup_id,n.fulfillment_id,n.opening_id,n.customer_id,n.customer_name,
         n.document_date,n.invoice_id,n.amount,n.reference,n.due_date,n.stock_return_id,
         n.target_invoice_id,n.bank_account_id)
        IS DISTINCT FROM
        (source.kind,source.setup_id,source.fulfillment_id,source.opening_id,source.customer_id,
         source.customer_name,source.document_date,source.invoice_id,source.amount,
         source.reference,source.due_date,source.stock_return_id,source.target_invoice_id,source.bank_account_id)
     OR EXISTS (SELECT 1 FROM public.accounting_receivableentry p
        WHERE (p.invoice_id=source.id OR p.target_invoice_id=source.id) AND p.reverses_id IS NULL
        AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id))
  THEN RAISE EXCEPTION 'Invalid customer reversal or dependent settlements' USING ERRCODE='23514'; END IF;
  PERFORM public.acct_credit_settlement_check(n,j.entry_date);
  RETURN;
 END IF;
 IF j.reverses_id IS NOT NULL THEN
  RAISE EXCEPTION 'Invalid customer journal, amount or customer' USING ERRCODE='23514';
 END IF;
 IF n.kind IN ('invoice','credit') THEN
  IF n.document_date IS NULL OR n.document_date>j.entry_date
     OR (n.kind='invoice' AND n.due_date IS NULL)
     OR EXISTS (
      SELECT 1 FROM public.accounting_receivableentry e
      WHERE e.opening_id=n.opening_id AND e.kind=n.kind AND e.reference=n.reference
        AND e.reverses_id IS NULL
     ) OR NOT EXISTS (
      SELECT 1 FROM public.accounting_receivableopening b
      JOIN public.masters_partner mp ON mp.id=n.customer_id AND mp.company_id=n.company_id
      WHERE b.id=n.opening_id AND b.company_id=n.company_id AND b.setup_id=n.setup_id
        AND b.created_by_id=n.created_by_id AND b.entry_date=j.entry_date
        AND mp.is_active AND mp.is_customer AND mp.name=n.customer_name
        AND (SELECT count(*) FROM public.accounting_receivableentry e
             WHERE e.opening_id=b.id AND e.kind=n.kind AND e.reverses_id IS NULL)
            <CASE WHEN n.kind='invoice' THEN b.invoice_count ELSE b.credit_count END
     ) THEN RAISE EXCEPTION 'Invalid or completed customer opening batch' USING ERRCODE='23514'; END IF;
  RETURN;
 END IF;
 IF n.kind IN ('collection','refund') AND EXISTS (
    SELECT 1 FROM public.accounting_receivableentry p
    WHERE p.company_id=n.company_id AND p.kind=n.kind AND p.reverses_id IS NULL
      AND p.reference=n.reference
      AND (n.allocation_token IS NULL OR p.allocation_token IS DISTINCT FROM n.allocation_token)
      AND NOT EXISTS (SELECT 1 FROM public.accounting_receivableentry r WHERE r.reverses_id=p.id)
 ) THEN RAISE EXCEPTION 'Duplicate customer invoice or collection reference' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_credit_settlement_check(n,j.entry_date);
END $function$
"""

OLD = [
    OLD_PAYABLE_ENTRY,
    OLD_PAYABLE_JOURNAL,
    OLD_RECEIVABLE_ENTRY,
    OLD_RECEIVABLE_JOURNAL,
    OLD_RECEIVABLE_OPENING,
]
NEW = [
    NEW_PAYABLE_ENTRY,
    NEW_PAYABLE_JOURNAL,
    NEW_RECEIVABLE_ENTRY,
    NEW_RECEIVABLE_JOURNAL,
    NEW_RECEIVABLE_OPENING,
]
FOREIGN_KEYS = [
    ("accounting_payableentry", "payable_entry_bank_fk"),
    ("accounting_receivableentry", "receivable_entry_bank_fk"),
]


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for table, name in FOREIGN_KEYS:
        editor.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {name} "
            "FOREIGN KEY (bank_account_id,company_id,tenant_id) "
            "REFERENCES accounting_account(id,company_id,tenant_id)"
        )
    editor.execute(HELPER, params=None)
    for sql in NEW:
        editor.execute(sql, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for sql in OLD:
        editor.execute(sql, params=None)
    editor.execute("DROP FUNCTION public.acct_settlement_bank_ok(uuid, uuid)")
    for table, name in reversed(FOREIGN_KEYS):
        editor.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")


class Migration(migrations.Migration):
    dependencies = [("accounting", "0035_settlement_bank_accounts")]
    operations = [migrations.RunPython(protect, unprotect)]
