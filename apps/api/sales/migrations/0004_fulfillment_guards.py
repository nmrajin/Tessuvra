from django.db import migrations

TABLES = ("sales_salesfulfillment", "sales_salesfulfillmentline")
RELATIONS = (
    (TABLES[0], "company", "(company_id,tenant_id)", "foundation_company(id,tenant_id)"),
    (TABLES[1], "company", "(company_id,tenant_id)", "foundation_company(id,tenant_id)"),
    (
        TABLES[0],
        "creator",
        "(tenant_id,created_by_id)",
        "foundation_tenantmembership(tenant_id,user_id)",
    ),
    (
        TABLES[0],
        "reverser",
        "(tenant_id,reversed_by_id)",
        "foundation_tenantmembership(tenant_id,user_id)",
    ),
    (
        TABLES[0],
        "order",
        "(order_id,company_id,tenant_id)",
        "sales_salesorder(id,company_id,tenant_id)",
    ),
    (
        TABLES[0],
        "warehouse",
        "(warehouse_id,company_id,tenant_id)",
        "purchasing_warehouse(id,company_id,tenant_id)",
    ),
    (
        TABLES[1],
        "header",
        "(fulfillment_id,company_id,tenant_id)",
        "sales_salesfulfillment(id,company_id,tenant_id)",
    ),
    (
        TABLES[1],
        "line",
        "(order_line_id,company_id,tenant_id)",
        "sales_salesorderline(id,company_id,tenant_id)",
    ),
)

SQL = """
CREATE FUNCTION public.sales_guard_fulfillment() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE line_count integer; stock_count integer;
BEGIN
 IF TG_OP='DELETE' THEN
  RAISE EXCEPTION 'Sales fulfillment is retained' USING ERRCODE='23514';
 END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF TG_OP='INSERT' THEN
  IF NEW.status<>'building' OR NOT EXISTS (
   SELECT 1 FROM public.sales_salesorder WHERE id=NEW.order_id
   AND company_id=NEW.company_id AND status='confirmed'
  ) THEN RAISE EXCEPTION 'Fulfillment requires a confirmed order' USING ERRCODE='23514'; END IF;
  RETURN NEW;
 END IF;
 IF (to_jsonb(OLD)-ARRAY['status','reversed_at','reversed_by_id','reversal_reason','is_reversed'])
    IS DISTINCT FROM
    (to_jsonb(NEW)-ARRAY['status','reversed_at','reversed_by_id','reversal_reason','is_reversed']) THEN
  RAISE EXCEPTION 'Fulfillment details are immutable' USING ERRCODE='23514';
 END IF;
 IF OLD.status='posted' AND NEW.status='reversed' THEN RETURN NEW; END IF;
 IF OLD.status<>'building' OR NEW.status<>'posted' THEN
  RAISE EXCEPTION 'Invalid sales fulfillment transition' USING ERRCODE='23514';
 END IF;
 IF NOT EXISTS (SELECT 1 FROM public.sales_salesorder WHERE id=NEW.order_id AND status='confirmed') THEN
  RAISE EXCEPTION 'Fulfillment requires a confirmed order' USING ERRCODE='23514';
 END IF;
 SELECT count(*), count(*) FILTER (WHERE ol.snapshot->>'kind'='stock')
 INTO line_count, stock_count
 FROM public.sales_salesfulfillmentline l
 JOIN public.sales_salesorderline ol ON ol.id=l.order_line_id
 WHERE l.fulfillment_id=NEW.id;
 IF line_count NOT BETWEEN 1 AND 50 OR (stock_count>0) IS DISTINCT FROM (NEW.stock_document_id IS NOT NULL) THEN
  RAISE EXCEPTION 'Fulfillment needs valid lines and a matching stock issue' USING ERRCODE='23514';
 END IF;
 IF EXISTS (
  SELECT 1 FROM public.sales_salesfulfillmentline l JOIN public.sales_salesorderline ol ON ol.id=l.order_line_id
  WHERE l.fulfillment_id=NEW.id AND l.quantity + COALESCE((
   SELECT sum(prior.quantity) FROM public.sales_salesfulfillmentline prior
   JOIN public.sales_salesfulfillment doc ON doc.id=prior.fulfillment_id
   WHERE prior.order_line_id=l.order_line_id AND doc.status='posted'
  ),0)>ol.quantity
 ) THEN RAISE EXCEPTION 'Fulfillment exceeds the remaining order quantity' USING ERRCODE='23514'; END IF;
 IF stock_count>0 AND (
  NOT EXISTS (SELECT 1 FROM public.purchasing_stockdocument
   WHERE id=NEW.stock_document_id AND company_id=NEW.company_id AND kind='issue' AND reversed_at IS NULL)
  OR stock_count<>(SELECT count(*) FROM public.purchasing_stockdocumentline WHERE document_id=NEW.stock_document_id)
  OR EXISTS (
   SELECT ol.item_id,ol.unit_id,l.quantity FROM public.sales_salesfulfillmentline l
   JOIN public.sales_salesorderline ol ON ol.id=l.order_line_id
   WHERE l.fulfillment_id=NEW.id AND ol.snapshot->>'kind'='stock'
   EXCEPT ALL
   SELECT s.item_id,s.unit_id,s.quantity FROM public.purchasing_stockdocumentline s
   JOIN public.purchasing_stockmovement m ON m.document_line_id=s.id
   WHERE s.document_id=NEW.stock_document_id AND s.warehouse_id=NEW.warehouse_id
   AND s.direction='out' AND m.kind='stock_out' AND m.quantity=-s.quantity
  )
 ) THEN RAISE EXCEPTION 'Stock issue does not match fulfillment' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.sales_guard_fulfillment_line() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'Fulfillment lines are retained' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF NEW.quantity::text='NaN' OR NOT EXISTS (
  SELECT 1 FROM public.sales_salesfulfillment f
  JOIN public.sales_salesorderline l ON l.order_id=f.order_id
  JOIN public.masters_unit u ON u.id=l.unit_id
  JOIN public.masters_item i ON i.id=l.item_id
  WHERE f.id=NEW.fulfillment_id AND f.status='building' AND f.company_id=NEW.company_id
  AND l.id=NEW.order_line_id AND l.snapshot->>'kind'=i.kind
  AND NEW.quantity=round(NEW.quantity,u.decimal_places)
 ) THEN RAISE EXCEPTION 'Fulfillment line must belong to the open document order' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.sales_guard_fulfilled_cancel() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM public.acct_company_lock(NEW.company_id);
 IF EXISTS (
  SELECT 1 FROM public.sales_salesfulfillment WHERE order_id=NEW.id AND status='posted'
 ) THEN RAISE EXCEPTION 'Reverse active fulfillment before cancelling' USING ERRCODE='23514'; END IF;
 RETURN NEW;
END $$;

CREATE TRIGGER sales_fulfillment_guard BEFORE INSERT OR UPDATE OR DELETE ON public.sales_salesfulfillment
FOR EACH ROW EXECUTE FUNCTION public.sales_guard_fulfillment();
CREATE TRIGGER sales_fulfillment_line_guard BEFORE INSERT OR UPDATE OR DELETE ON public.sales_salesfulfillmentline
FOR EACH ROW EXECUTE FUNCTION public.sales_guard_fulfillment_line();
CREATE TRIGGER sales_fulfilled_cancel_guard BEFORE UPDATE ON public.sales_salesorder
FOR EACH ROW WHEN (OLD.status='confirmed' AND NEW.status='cancelled')
EXECUTE FUNCTION public.sales_guard_fulfilled_cancel();
"""


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for table in TABLES:
        editor.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        editor.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        predicate = "tenant_id = NULLIF(current_setting('tessuvra.tenant_id', true), '')::uuid"
        editor.execute(
            f"CREATE POLICY tenant_isolation ON {table} USING ({predicate}) WITH CHECK ({predicate})"
        )
    for table, name, columns, target in RELATIONS:
        editor.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT sale_delivery_{name}_{table} "
            f"FOREIGN KEY {columns} REFERENCES {target}"
        )
    # A linked issue and its delivery must have the same reversal state at commit.
    editor.execute("""
        ALTER TABLE sales_salesfulfillment ADD CONSTRAINT sale_delivery_issue_state_fk
        FOREIGN KEY (stock_document_id,company_id,tenant_id,is_reversed)
        REFERENCES purchasing_stockdocument(id,company_id,tenant_id,is_reversed)
        DEFERRABLE INITIALLY DEFERRED
    """)
    editor.execute(SQL, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for trigger, table, function in (
        ("sales_fulfillment_guard", TABLES[0], "sales_guard_fulfillment"),
        ("sales_fulfillment_line_guard", TABLES[1], "sales_guard_fulfillment_line"),
        ("sales_fulfilled_cancel_guard", "sales_salesorder", "sales_guard_fulfilled_cancel"),
    ):
        editor.execute(f"DROP TRIGGER {trigger} ON {table}")
        editor.execute(f"DROP FUNCTION public.{function}()")
    editor.execute(
        "ALTER TABLE sales_salesfulfillment DROP CONSTRAINT sale_delivery_issue_state_fk"
    )
    for table, name, _, _ in reversed(RELATIONS):
        editor.execute(f"ALTER TABLE {table} DROP CONSTRAINT sale_delivery_{name}_{table}")
    for table in TABLES:
        editor.execute(f"DROP POLICY tenant_isolation ON {table}")
        editor.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        editor.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [("sales", "0003_salesfulfillment_salesfulfillmentline_and_more")]
    operations = [migrations.RunPython(protect, unprotect)]
