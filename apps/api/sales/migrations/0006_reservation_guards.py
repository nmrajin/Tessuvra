from importlib import import_module

from django.db import migrations

FULFILLMENT = import_module("sales.migrations.0004_fulfillment_guards")
TABLE = "sales_salesreservation"

RELATIONS = (
    (TABLE, "sale_res_company_fk", "(company_id,tenant_id)", "foundation_company(id,tenant_id)"),
    (
        TABLE,
        "sale_res_line_fk",
        "(order_line_id,company_id,tenant_id)",
        "sales_salesorderline(id,company_id,tenant_id)",
    ),
    (
        TABLE,
        "sale_res_warehouse_fk",
        "(warehouse_id,company_id,tenant_id)",
        "purchasing_warehouse(id,company_id,tenant_id)",
    ),
    (
        TABLE,
        "sale_res_creator_fk",
        "(tenant_id,created_by_id)",
        "foundation_tenantmembership(tenant_id,user_id)",
    ),
    (
        TABLE,
        "sale_res_releaser_fk",
        "(tenant_id,released_by_id)",
        "foundation_tenantmembership(tenant_id,user_id)",
    ),
    (
        "sales_salesfulfillmentline",
        "sale_res_dispatch_fk",
        "(reservation_id,order_line_id,company_id,tenant_id)",
        "sales_salesreservation(id,order_line_id,company_id,tenant_id)",
    ),
)

CALCULATIONS = """
CREATE FUNCTION public.sales_hold_remaining(reservation uuid) RETURNS numeric LANGUAGE sql STABLE AS $$
 SELECT r.quantity-coalesce((
  SELECT sum(l.reserved_quantity)
  FROM public.sales_salesfulfillmentline l
  JOIN public.sales_salesfulfillment f ON f.id=l.fulfillment_id AND f.status='posted'
  WHERE l.reservation_id=r.id
 ),0)
 FROM public.sales_salesreservation r WHERE r.id=reservation AND r.released_at IS NULL
$$;

CREATE FUNCTION public.sales_reserved_stock(company uuid, warehouse uuid, item uuid)
RETURNS numeric LANGUAGE sql STABLE AS $$
 SELECT coalesce(sum(public.sales_hold_remaining(r.id)),0)
 FROM public.sales_salesreservation r
 JOIN public.sales_salesorderline l ON l.id=r.order_line_id
 WHERE r.company_id=company AND r.warehouse_id=warehouse AND l.item_id=item AND r.released_at IS NULL
$$;

CREATE FUNCTION public.sales_on_hand(company uuid, warehouse uuid, item uuid)
RETURNS numeric LANGUAGE sql STABLE AS $$
 SELECT coalesce(sum(m.quantity),0) FROM public.purchasing_stockmovement m
 WHERE m.company_id=company AND m.warehouse_id=warehouse AND m.item_id=item
$$;
"""

GUARDS = """
CREATE FUNCTION public.sales_guard_reservation() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE source_item uuid; places int; ordered numeric; held numeric; delivered numeric;
BEGIN
 IF TG_OP='DELETE' THEN RAISE EXCEPTION 'Sales reservations are retained' USING ERRCODE='23514'; END IF;
 PERFORM public.acct_company_lock(NEW.company_id);
 IF TG_OP='UPDATE' THEN
  IF OLD.released_at IS NOT NULL OR NEW.released_at IS NULL OR btrim(NEW.release_reason)=''
     OR (to_jsonb(OLD)-ARRAY['released_at','released_by_id','release_reason'])
         IS DISTINCT FROM (to_jsonb(NEW)-ARRAY['released_at','released_by_id','release_reason']) THEN
   RAISE EXCEPTION 'Reservations allow one release and retain their original details' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
 END IF;
 SELECT l.item_id,u.decimal_places,l.quantity INTO source_item,places,ordered
 FROM public.sales_salesorderline l
 JOIN public.sales_salesorder o ON o.id=l.order_id AND o.status='confirmed'
 JOIN public.masters_item i ON i.id=l.item_id AND i.kind='stock' AND i.is_active
 JOIN public.masters_unit u ON u.id=l.unit_id AND u.is_active
 WHERE l.id=NEW.order_line_id AND l.company_id=NEW.company_id AND l.snapshot->>'kind'='stock';
 IF source_item IS NULL OR NEW.released_at IS NOT NULL OR NEW.quantity::text='NaN'
    OR NEW.quantity<>round(NEW.quantity,places) OR NOT EXISTS (
     SELECT 1 FROM public.purchasing_warehouse
     WHERE id=NEW.warehouse_id AND company_id=NEW.company_id AND is_active
    ) THEN RAISE EXCEPTION 'Reservation needs a confirmed stock line and active warehouse' USING ERRCODE='23514'; END IF;
 SELECT coalesce(sum(public.sales_hold_remaining(r.id)),0) INTO held
 FROM public.sales_salesreservation r WHERE r.order_line_id=NEW.order_line_id AND r.released_at IS NULL;
 SELECT coalesce(sum(l.quantity),0) INTO delivered FROM public.sales_salesfulfillmentline l
 JOIN public.sales_salesfulfillment f ON f.id=l.fulfillment_id AND f.status='posted'
 WHERE l.order_line_id=NEW.order_line_id;
 IF NEW.quantity+held+delivered>ordered OR
    NEW.quantity+public.sales_reserved_stock(NEW.company_id,NEW.warehouse_id,source_item)>
    public.sales_on_hand(NEW.company_id,NEW.warehouse_id,source_item) THEN
  RAISE EXCEPTION 'Reservation exceeds available stock or remaining order quantity' USING ERRCODE='23514';
 END IF;
 RETURN NEW;
END $$;

CREATE FUNCTION public.sales_lock_stock_with_reservations() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM public.acct_company_lock(NEW.company_id);
 RETURN NEW;
END $$;

CREATE FUNCTION public.sales_check_reserved_bucket(company uuid, warehouse uuid, item uuid)
RETURNS void LANGUAGE plpgsql AS $$
DECLARE held numeric;
BEGIN
 held := public.sales_reserved_stock(company, warehouse, item);
 IF held>0 AND held>public.sales_on_hand(company, warehouse, item) THEN
  RAISE EXCEPTION 'Movement takes stock held by a sales reservation' USING ERRCODE='23514';
 END IF;
END $$;

-- An issue and its fulfillment are written in one transaction. Check the balance
-- after both. The invoking role keeps its privileges and original row's tenant.
CREATE FUNCTION public.sales_guard_reserved_stock() RETURNS trigger LANGUAGE plpgsql
SET tessuvra.tenant_id TO '' AS $$
BEGIN
 PERFORM set_config('tessuvra.tenant_id',NEW.tenant_id::text,true);
 PERFORM public.sales_check_reserved_bucket(NEW.company_id,NEW.warehouse_id,NEW.item_id);
 RETURN NULL;
END $$;

CREATE FUNCTION public.sales_guard_restored_reservation() RETURNS trigger LANGUAGE plpgsql
SET tessuvra.tenant_id TO '' AS $$
DECLARE bucket uuid;
BEGIN
 PERFORM set_config('tessuvra.tenant_id',NEW.tenant_id::text,true);
 FOR bucket IN
  SELECT ol.item_id FROM public.sales_salesfulfillmentline l
  JOIN public.sales_salesorderline ol ON ol.id=l.order_line_id
  JOIN public.sales_salesreservation r ON r.id=l.reservation_id AND r.released_at IS NULL
  WHERE l.fulfillment_id=NEW.id
 LOOP
  PERFORM public.sales_check_reserved_bucket(NEW.company_id, NEW.warehouse_id, bucket);
 END LOOP;
 RETURN NULL;
END $$;

CREATE TRIGGER sales_reservation_guard BEFORE INSERT OR UPDATE OR DELETE ON public.sales_salesreservation
FOR EACH ROW EXECUTE FUNCTION public.sales_guard_reservation();
CREATE TRIGGER sales_reservation_stock_lock BEFORE INSERT ON public.purchasing_stockmovement
FOR EACH ROW WHEN (NEW.quantity<0) EXECUTE FUNCTION public.sales_lock_stock_with_reservations();
CREATE CONSTRAINT TRIGGER sales_reservation_stock_guard AFTER INSERT ON public.purchasing_stockmovement
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.quantity<0) EXECUTE FUNCTION public.sales_guard_reserved_stock();
CREATE CONSTRAINT TRIGGER sales_reservation_restore_guard AFTER UPDATE ON public.sales_salesfulfillment
DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (OLD.status='posted' AND NEW.status='reversed')
EXECUTE FUNCTION public.sales_guard_restored_reservation();
"""

FULFILLMENT_CHECK = """
 IF EXISTS (
  SELECT 1 FROM public.sales_salesfulfillmentline l
  JOIN public.sales_salesorderline ol ON ol.id=l.order_line_id
  LEFT JOIN public.sales_salesreservation r ON r.order_line_id=l.order_line_id
    AND r.warehouse_id=NEW.warehouse_id AND r.released_at IS NULL
  WHERE l.fulfillment_id=NEW.id AND (
   l.reserved_quantity<>least(l.quantity,coalesce(public.sales_hold_remaining(r.id),0))
   OR (l.reserved_quantity>0 AND l.reservation_id IS DISTINCT FROM r.id)
   OR l.quantity-l.reserved_quantity+coalesce((
    SELECT sum(public.sales_hold_remaining(h.id)) FROM public.sales_salesreservation h
    WHERE h.order_line_id=l.order_line_id AND h.released_at IS NULL
   ),0)+coalesce((
    SELECT sum(prior.quantity) FROM public.sales_salesfulfillmentline prior
    JOIN public.sales_salesfulfillment f ON f.id=prior.fulfillment_id AND f.status='posted'
    WHERE prior.order_line_id=l.order_line_id
   ),0)>ol.quantity
  )
 ) THEN RAISE EXCEPTION 'Fulfillment must honor the order and warehouse reservations' USING ERRCODE='23514'; END IF;
"""

CANCEL_CHECK = """
 IF EXISTS (
  SELECT 1 FROM public.sales_salesreservation r
  JOIN public.sales_salesorderline l ON l.id=r.order_line_id
  WHERE l.order_id=NEW.id AND r.released_at IS NULL
 ) THEN RAISE EXCEPTION 'Release reservations before cancelling the order' USING ERRCODE='23514'; END IF;
"""

TRIGGERS = (
    ("sales_reservation_guard", TABLE, "sales_guard_reservation"),
    (
        "sales_reservation_stock_lock",
        "purchasing_stockmovement",
        "sales_lock_stock_with_reservations",
    ),
    ("sales_reservation_stock_guard", "purchasing_stockmovement", "sales_guard_reserved_stock"),
    (
        "sales_reservation_restore_guard",
        "sales_salesfulfillment",
        "sales_guard_restored_reservation",
    ),
)


def replace_fulfillment_functions(editor, updated):
    for name, marker, check in (
        ("sales_guard_fulfillment", " IF stock_count>0 AND (", FULFILLMENT_CHECK),
        ("sales_guard_fulfilled_cancel", " RETURN NEW;", CANCEL_CHECK),
    ):
        start = FULFILLMENT.SQL.index(f"CREATE FUNCTION public.{name}(")
        end = FULFILLMENT.SQL.index("END $$;", start) + len("END $$;")
        sql = FULFILLMENT.SQL[start:end].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
        if updated:
            assert sql.count(marker) == 1
            sql = sql.replace(marker, check + marker)
        editor.execute(sql, params=None)


def protect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    editor.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    editor.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    predicate = "tenant_id = NULLIF(current_setting('tessuvra.tenant_id', true), '')::uuid"
    editor.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} USING ({predicate}) WITH CHECK ({predicate})"
    )
    for table, name, columns, target in RELATIONS:
        editor.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {name} FOREIGN KEY {columns} REFERENCES {target}"
        )
    editor.execute(CALCULATIONS, params=None)
    editor.execute(GUARDS, params=None)
    replace_fulfillment_functions(editor, True)


def unprotect(apps, editor):
    if editor.connection.vendor != "postgresql":
        return
    replace_fulfillment_functions(editor, False)
    for trigger, table, function in reversed(TRIGGERS):
        editor.execute(f"DROP TRIGGER {trigger} ON {table}")
        editor.execute(f"DROP FUNCTION public.{function}()")
    for name, args in (
        ("sales_check_reserved_bucket", "uuid, uuid, uuid"),
        ("sales_on_hand", "uuid, uuid, uuid"),
        ("sales_reserved_stock", "uuid, uuid, uuid"),
        ("sales_hold_remaining", "uuid"),
    ):
        editor.execute(f"DROP FUNCTION public.{name}({args})")
    for table, name, _, _ in reversed(RELATIONS):
        editor.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    editor.execute(f"DROP POLICY tenant_isolation ON {TABLE}")
    editor.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    editor.execute(f"ALTER TABLE {TABLE} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [("sales", "0005_sales_stock_reservations")]
    operations = [migrations.RunPython(protect, unprotect)]
