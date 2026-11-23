from django.db import migrations

TABLES = ("sales_salesorder", "sales_salesorderline")
RELATIONS = (
    [
        (table, "company", "(company_id,tenant_id)", "foundation_company(id,tenant_id)")
        for table in TABLES
    ]
    + [
        (
            TABLES[0],
            actor,
            f"(tenant_id,{actor}_id)",
            "foundation_tenantmembership(tenant_id,user_id)",
        )
        for actor in ("created_by", "cancelled_by")
    ]
    + [
        (
            TABLES[0],
            "customer",
            "(customer_id,company_id,tenant_id)",
            "masters_partner(id,company_id,tenant_id)",
        ),
        (
            TABLES[1],
            "order",
            "(order_id,company_id,tenant_id)",
            "sales_salesorder(id,company_id,tenant_id)",
        ),
        (
            TABLES[1],
            "item_unit",
            "(item_id,unit_id,company_id,tenant_id)",
            "masters_item(id,base_unit_id,company_id,tenant_id)",
        ),
    ]
)

SQL = """
CREATE FUNCTION public.sales_guard_order() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE line_count integer; last_position integer; document_total numeric;
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Sales orders are retained' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF TG_OP='INSERT' THEN
  IF NEW.status<>'building' OR NEW.version<>1 OR NEW.total::text='NaN'
     OR NOT EXISTS (SELECT 1 FROM public.masters_partner WHERE id=NEW.customer_id
                    AND company_id=NEW.company_id AND is_customer AND is_active)
     OR NEW.currency IS DISTINCT FROM (SELECT currency FROM public.foundation_company WHERE id=NEW.company_id) THEN
   RAISE EXCEPTION 'Invalid sales order header' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 IF (to_jsonb(OLD)-ARRAY['status','version','cancelled_at','cancelled_by_id','cancellation_reason'])
    IS DISTINCT FROM
    (to_jsonb(NEW)-ARRAY['status','version','cancelled_at','cancelled_by_id','cancellation_reason']) THEN
  RAISE EXCEPTION 'Sales order details are immutable' USING ERRCODE='23514';
 END IF;
 IF OLD.status='building' AND NEW.status='confirmed' AND OLD.version=NEW.version THEN
  SELECT count(*),max(position),sum(amount) INTO line_count,last_position,document_total
  FROM public.sales_salesorderline WHERE order_id=NEW.id;
  IF NOT (line_count BETWEEN 1 AND 50) OR last_position<>line_count
     OR document_total IS DISTINCT FROM NEW.total THEN
   RAISE EXCEPTION 'Sales totals must match the confirmed lines' USING ERRCODE='23514';
  END IF;
 ELSIF NOT (OLD.status='confirmed' AND NEW.status='cancelled' AND NEW.version=OLD.version+1) THEN
  RAISE EXCEPTION 'Invalid sales order transition' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.sales_guard_line() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE places integer;
BEGIN
 IF TG_OP<>'INSERT' THEN RAISE EXCEPTION 'Sales order lines are retained' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 SELECT u.decimal_places INTO places FROM public.masters_unit u JOIN public.masters_item i
 ON i.base_unit_id=u.id WHERE i.id=NEW.item_id AND u.id=NEW.unit_id AND i.is_active AND u.is_active;
 IF NOT FOUND OR NEW.quantity::text='NaN' OR NEW.unit_price::text='NaN' OR NEW.amount::text='NaN'
    OR NEW.quantity<>round(NEW.quantity,places) OR NEW.amount<>round(NEW.quantity*NEW.unit_price,4)
    OR NOT EXISTS (SELECT 1 FROM public.sales_salesorder WHERE id=NEW.order_id
                   AND company_id=NEW.company_id AND status='building') THEN
  RAISE EXCEPTION 'Invalid sales line or order already confirmed' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE TRIGGER sales_order_guard BEFORE INSERT OR UPDATE OR DELETE ON public.sales_salesorder
FOR EACH ROW EXECUTE FUNCTION public.sales_guard_order();
CREATE TRIGGER sales_line_guard BEFORE INSERT OR UPDATE OR DELETE ON public.sales_salesorderline
FOR EACH ROW EXECUTE FUNCTION public.sales_guard_line();
"""


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for table, name, columns, target in RELATIONS:
        editor.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {table}_{name}_fk FOREIGN KEY {columns} REFERENCES {target} DEFERRABLE INITIALLY IMMEDIATE"
        )
    for table in TABLES:
        editor.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        editor.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        predicate = "tenant_id = NULLIF(current_setting('tessuvra.tenant_id', true), '')::uuid"
        editor.execute(
            f"CREATE POLICY tenant_isolation ON {table} USING ({predicate}) WITH CHECK ({predicate})"
        )
    editor.execute(SQL, params=None)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    for suffix, table in zip(("order", "line"), TABLES, strict=True):
        editor.execute(f"DROP TRIGGER sales_{suffix}_guard ON {table}")
        editor.execute(f"DROP FUNCTION public.sales_guard_{suffix}()")
    for table, name, _, _ in reversed(RELATIONS):
        editor.execute(f"ALTER TABLE {table} DROP CONSTRAINT {table}_{name}_fk")
    for table in TABLES:
        editor.execute(f"DROP POLICY tenant_isolation ON {table}")
        editor.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        editor.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [
        ("sales", "0001_initial"),
        ("purchasing", "0009_remove_documentcounter_procurement_counter_kind_and_more"),
        ("accounting", "0006_payable_guards"),
    ]
    operations = [migrations.RunPython(protect, unprotect)]
