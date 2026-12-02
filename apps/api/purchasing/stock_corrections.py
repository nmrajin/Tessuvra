"""Post documented opening stock and physical count differences under the company lock."""

from decimal import Decimal, localcontext
from uuid import UUID, uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404

from accounting.models import Account, StockValuationSetup
from accounting.services import money, text
from accounting.valuation import post_stock
from foundation.access import require_permission
from foundation.models import Company
from foundation.services import audit
from masters.models import Item

from .fulfillment import decimal_value, enabled, fingerprint, number
from .inventory import identifier, verify_available
from .models import StockDocument, StockDocumentLine, StockMovement, Warehouse
from .services import RequisitionConflict, lock_company

GRANTS = {"opening": "inventory.opening", "count": "inventory.count"}
COUNTERS = {"opening": "OB", "count": "SC"}
MAX_OPENING_IMPORT = 500


def bucket_movements(company_id, warehouse_id, item_id):
    return StockMovement.objects.filter(
        company_id=company_id, warehouse_id=warehouse_id, item_id=item_id
    )


def opening_allowed(movements):
    return not movements.exclude(
        document_line__document__kind="opening",
        document_line__document__reversed_at__isnull=False,
    ).exists()


def movement_snapshot(movements):
    from django.db.models import Sum, Window

    row = (
        movements.annotate(on_hand=Window(Sum("quantity")))
        .order_by("-occurred_at", "-id")
        .values("id", "on_hand")
        .first()
    )
    return (row["id"], row["on_hand"]) if row else (None, Decimal(0))


def valuation_setup(company_id):
    return (
        StockValuationSetup.objects.filter(company_id=company_id).select_related("ledger").first()
    )


def snapshot_item(item):
    return {
        "item_code": item.code,
        "item_name": item.name,
        "unit_code": item.base_unit.code,
        "unit_name": item.base_unit.name,
        "decimal_places": item.base_unit.decimal_places,
        "kind": item.kind,
    }


def selected_lines(lines):
    if not isinstance(lines, list) or not 1 <= len(lines) <= 50:
        raise ValidationError("Supply 1–50 distinct stock items.")
    result = {}
    for line in lines:
        required = {"item_id", "expected_movement_id", "counted_quantity"}
        if not isinstance(line, dict) or not required <= line.keys() <= required | {
            "entered_value"
        }:
            raise ValidationError("Supply each item, its last movement and the counted quantity.")
        item = identifier(line["item_id"])
        if not item or item in result:
            raise ValidationError("Select each stock item once.")
        with localcontext() as context:
            context.prec = 50
            counted = decimal_value(line["counted_quantity"], 6, Decimal("1e32"), positive=False)
        entered = line.get("entered_value")
        result[item] = {
            "last": identifier(line["expected_movement_id"]),
            "counted": counted,
            "entered": money(entered, 4) if entered is not None else None,
        }
    return result


def correction_lines(company, warehouse, kind, items, inputs, setup):
    lines = []
    for item in items:
        unit = item.base_unit
        selected = inputs[str(item.pk)]
        counted, entered = selected["counted"], selected["entered"]
        movements = bucket_movements(company.pk, warehouse.pk, item.pk)
        last, before = movement_snapshot(movements)
        if (str(last) if last else None) != selected["last"]:
            raise RequisitionConflict(
                f"Stock changed for {item.code}. Reload its balance and recount."
            )
        with localcontext() as context:
            context.prec = 50
            if counted != counted.quantize(Decimal(1).scaleb(-unit.decimal_places)):
                raise ValidationError(f"{item.code} allows {unit.decimal_places} decimal places.")
            delta = counted - before
        if kind == "opening" and (before or not opening_allowed(movements)):
            raise RequisitionConflict(f"{item.code} already has stock history in this warehouse.")
        if not delta or abs(delta) >= Decimal("1e12"):
            raise ValidationError(
                f"{item.code} needs a nonzero adjustment under one trillion units."
            )
        if delta < 0:
            verify_available(company.pk, {(warehouse.pk, item.pk): -delta})
        needs_value = setup is not None and delta > 0 and before == 0
        if needs_value:
            if entered is None:
                raise ValidationError(f"Enter the total value of the added units for {item.code}.")
            entered = money(entered, setup.ledger.decimal_places)
        elif entered is not None:
            raise ValidationError(
                "An entered value is only allowed on an empty valued stock bucket."
            )
        lines.append(
            StockDocumentLine(
                company=company,
                document_kind=kind,
                position=len(lines) + 1,
                direction="in" if delta > 0 else "out",
                warehouse=warehouse,
                item=item,
                unit=unit,
                quantity=abs(delta),
                on_hand_before=before,
                counted_quantity=counted,
                entered_value=entered,
                snapshot=snapshot_item(item),
            )
        )
    return lines


@transaction.atomic
def post_correction(
    actor,
    company_id,
    kind,
    client_token,
    warehouse_id,
    lines,
    reason,
    reference="",
    offset_account_id=None,
    import_token=None,
):
    if kind not in GRANTS:
        raise ValidationError("Choose opening stock or a physical count adjustment.")
    company = lock_company(actor, company_id, GRANTS[kind])
    for permission in ("inventory.read", "catalog.read"):
        require_permission(actor, company_id, permission)
    reason = text(reason, 1000, "Reason")
    reference = text(reference, 160, "Business reference", False)
    warehouse_id, offset_account_id = map(identifier, (warehouse_id, offset_account_id))
    inputs = selected_lines(lines)
    digest = fingerprint(
        actor,
        {
            "kind": kind,
            "warehouse": warehouse_id,
            "lines": {
                key: {
                    "last": "import" if import_token else line["last"],
                    "counted": format(line["counted"], ".6f"),
                    "entered": format(line["entered"], ".4f")
                    if line["entered"] is not None
                    else None,
                }
                for key, line in inputs.items()
            },
            "offset": offset_account_id,
            "reason": reason,
            "reference": reference,
            **({"import": str(import_token)} if import_token else {}),
        },
    )
    docs = StockDocument.objects.filter(company=company)
    existing = docs.filter(client_token=client_token).first()
    if existing:
        if existing.creation_hash != digest:
            raise RequisitionConflict("This stock token was already used with different content.")
        return existing, False
    enabled(company, "inventory")
    setup = valuation_setup(company_id)
    if setup:
        require_permission(actor, company_id, "finance.read")
    if bool(offset_account_id) != bool(setup and kind == "opening"):
        raise ValidationError("Select an opening equity account only for valued opening stock.")
    if offset_account_id:
        get_object_or_404(
            Account.objects, company=company, pk=offset_account_id, kind="equity", is_active=True
        )
    warehouse = get_object_or_404(
        Warehouse.objects, company=company, pk=warehouse_id, is_active=True
    )
    items = list(
        Item.objects.filter(
            pk__in=inputs,
            company=company,
            kind="stock",
            is_active=True,
            base_unit__is_active=True,
        )
        .select_related("base_unit")
        .order_by("id")
    )
    if len(items) != len(inputs):
        raise ValidationError("Select active stock items with active base units from this company.")
    entries = correction_lines(company, warehouse, kind, items, inputs, setup)
    row = docs.create(
        company=company,
        kind=kind,
        number=number(company, COUNTERS[kind]),
        client_token=client_token,
        creation_hash=digest,
        reason=reason,
        reference=reference,
        created_by=actor,
        offset_account_id=offset_account_id,
        import_token=import_token,
    )
    for line in entries:
        line.document = row
    StockDocumentLine.objects.bulk_create(entries)
    StockMovement.objects.bulk_create(
        [
            StockMovement(
                company=company,
                document_line=line,
                warehouse=warehouse,
                item=line.item,
                unit=line.unit,
                kind="stock_" + line.direction,
                actor=actor,
                quantity=line.quantity if line.direction == "in" else -line.quantity,
            )
            for line in entries
        ]
    )
    post_stock(actor, company, row)
    audit(company, actor, "inventory.document_posted", row, kind=kind, number=row.number)
    return row, True


def check_correction_reversal(row):
    originals = StockMovement.objects.filter(
        document_line__document=row, kind__in=["stock_in", "stock_out"]
    )
    for original in originals:
        later = bucket_movements(row.company_id, original.warehouse_id, original.item_id).filter(
            Q(occurred_at__gt=original.occurred_at)
            | Q(occurred_at=original.occurred_at, id__gt=original.pk),
        )
        if later.filter(
            Q(document_line__isnull=False, document_line__document__reversed_at__isnull=True)
            | Q(receipt_line__isnull=False, receipt_line__receipt__reversed_at__isnull=True)
        ).exists():
            raise RequisitionConflict(
                "Reverse later active movements for these warehouse items first."
            )


def plan_opening_rows(company, rows, setup, *, check_state=True):
    """Validate (line, row) pairs against current stock without writing anything.

    Returns (results, plans): one result per row with its errors, and one plan per valid row.
    A replay passes check_state=False so already-posted buckets and later deactivations do not
    hide the stored documents.
    """
    places = setup.ledger.decimal_places if setup else None
    wanted = {str(row.get("warehouse_code", "")).strip().lower() for _, row in rows}
    warehouses = {
        found.code.lower(): found
        for found in Warehouse.objects.annotate(folded=Lower("code")).filter(
            company=company, folded__in=wanted, **({"is_active": True} if check_state else {})
        )
    }
    wanted = {str(row.get("item_code", "")).strip().lower() for _, row in rows}
    items = {
        found.code.lower(): found
        for found in Item.objects.annotate(folded=Lower("code"))
        .filter(
            company=company,
            folded__in=wanted,
            kind="stock",
            **({"is_active": True, "base_unit__is_active": True} if check_state else {}),
        )
        .select_related("base_unit")
    }
    results, plans, seen = [], [], set()
    for line, row in rows:
        errors = []
        warehouse = warehouses.get(str(row.get("warehouse_code", "")).strip().lower())
        item = items.get(str(row.get("item_code", "")).strip().lower())
        if not warehouse:
            errors.append("Use an active warehouse code from this company.")
        if not item:
            errors.append("Use an active stock item code with an active base unit.")
        quantity = value = None
        try:
            with localcontext() as context:
                context.prec = 50
                quantity = decimal_value(row.get("quantity"), 6, Decimal("1e12"))
                if item and quantity != quantity.quantize(
                    Decimal(1).scaleb(-item.base_unit.decimal_places)
                ):
                    raise ValidationError(
                        f"{item.code} allows {item.base_unit.decimal_places} decimal places."
                    )
        except ValidationError as error:
            errors.extend(error.messages)
        raw_value = row.get("value")
        if setup is None:
            if raw_value is not None:
                errors.append("Leave the value empty when stock valuation is not active.")
        elif raw_value is None:
            errors.append("Enter the total value of the opening units.")
        else:
            try:
                value = money(raw_value, places)
            except ValidationError as error:
                errors.extend(error.messages)
        last = None
        if warehouse and item:
            if (warehouse.pk, item.pk) in seen:
                errors.append("This warehouse and item already appear earlier in the file.")
            seen.add((warehouse.pk, item.pk))
            if check_state:
                movements = bucket_movements(company.pk, warehouse.pk, item.pk)
                last, before = movement_snapshot(movements)
                if before or not opening_allowed(movements):
                    errors.append("This item already has stock history in this warehouse.")
        results.append(
            {
                "line": line,
                "warehouse_code": warehouse.code if warehouse else str(row.get("warehouse_code")),
                "item_code": item.code if item else str(row.get("item_code")),
                "quantity": format(quantity, ".6f") if quantity is not None else None,
                "value": format(value, f".{places}f") if value is not None else None,
                "errors": errors,
            }
        )
        if not errors:
            plans.append((warehouse, item, quantity, value, last))
    return results, plans


def preview_opening_rows(actor, company_id, rows):
    """Report per-row problems and the valuation requirement for an opening stock file."""
    for permission in (GRANTS["opening"], "inventory.read", "catalog.read"):
        require_permission(actor, company_id, permission)
    company = get_object_or_404(Company.objects, pk=company_id, is_active=True)
    enabled(company, "inventory")
    setup = valuation_setup(company_id)
    if setup:
        require_permission(actor, company_id, "finance.read")
    results, _ = plan_opening_rows(company, rows, setup)
    return results, setup


def opening_row_token(client_token, warehouse, item):
    return uuid5(client_token, f"{warehouse.pk}:{item.pk}")


@transaction.atomic
def import_opening_stock(actor, company_id, client_token, rows, offset_account_id=None):
    """Post every row as its own opening document, or none of them, under one company lock."""
    company = lock_company(actor, company_id, GRANTS["opening"])
    for permission in ("inventory.read", "catalog.read"):
        require_permission(actor, company_id, permission)
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_OPENING_IMPORT:
        raise ValidationError(f"Import 1 to {MAX_OPENING_IMPORT} opening stock rows.")
    client_token = UUID(str(client_token))
    offset_account_id = identifier(offset_account_id)
    numbered = list(enumerate(rows, 1))
    docs = StockDocument.objects.filter(company=company, import_token=client_token)
    replay = docs.exists()
    enabled(company, "inventory")
    setup = valuation_setup(company_id)
    if setup:
        require_permission(actor, company_id, "finance.read")
    if not replay:
        if bool(offset_account_id) != bool(setup):
            raise ValidationError("Select an opening equity account only for valued opening stock.")
        if offset_account_id:
            get_object_or_404(
                Account.objects,
                company=company,
                pk=offset_account_id,
                kind="equity",
                is_active=True,
            )
    results, plans = plan_opening_rows(company, numbered, setup, check_state=not replay)
    failed = [result for result in results if result["errors"]]
    if failed and replay:
        raise RequisitionConflict("This import token was already used with different content.")
    if failed:
        messages = [f"Row {r['line']}: {message}" for r in failed for message in r["errors"]]
        if len(messages) > 100:
            messages = [*messages[:100], f"{len(messages) - 100} more problems not shown."]
        raise ValidationError({"rows": messages})
    if replay:
        tokens = {opening_row_token(client_token, warehouse, item) for warehouse, item, *_ in plans}
        if tokens != set(docs.values_list("client_token", flat=True)):
            raise RequisitionConflict("This import token was already used with different content.")
    posted = []
    created = False
    for warehouse, item, quantity, value, last in plans:
        line = {
            "item_id": str(item.pk),
            "expected_movement_id": str(last) if last else None,
            "counted_quantity": format(quantity, "f"),
        }
        if value is not None:
            line["entered_value"] = format(value, "f")
        row, new = post_correction(
            actor,
            company_id,
            "opening",
            opening_row_token(client_token, warehouse, item),
            warehouse.pk,
            [line],
            "Opening stock import",
            f"Import {client_token}",
            offset_account_id,
            import_token=client_token,
        )
        posted.append(row)
        created = created or new
    if created:
        audit(
            company,
            actor,
            "inventory.opening_imported",
            company,
            count=len(posted),
            import_token=str(client_token),
        )
    return posted, created


def plan_count_rows(company, rows, setup, *, check_state=True):
    """Validate (line, row) pairs of a count sheet against current stock without writing.

    Returns (results, plans): one result per row, and one plan per valid row, including
    unchanged rows. A replay passes check_state=False so posted counts and later changes do
    not hide the stored documents. Rows may carry expected_movement_id (import only).
    """
    from sales.reservations import stock_reservations

    places = setup.ledger.decimal_places if setup else None
    wanted = {str(row.get("warehouse_code", "")).strip().lower() for _, row in rows}
    warehouses = {
        found.code.lower(): found
        for found in Warehouse.objects.annotate(folded=Lower("code")).filter(
            company=company, folded__in=wanted, **({"is_active": True} if check_state else {})
        )
    }
    wanted = {str(row.get("item_code", "")).strip().lower() for _, row in rows}
    items = {
        found.code.lower(): found
        for found in Item.objects.annotate(folded=Lower("code"))
        .filter(
            company=company,
            folded__in=wanted,
            kind="stock",
            **({"is_active": True, "base_unit__is_active": True} if check_state else {}),
        )
        .select_related("base_unit")
    }
    results, plans, seen = [], [], set()
    for line, row in rows:
        errors = []
        warehouse = warehouses.get(str(row.get("warehouse_code", "")).strip().lower())
        item = items.get(str(row.get("item_code", "")).strip().lower())
        if not warehouse:
            errors.append("Use an active warehouse code from this company.")
        if not item:
            errors.append("Use an active stock item code with an active base unit.")
        counted = value = None
        try:
            with localcontext() as context:
                context.prec = 50
                counted = decimal_value(
                    row.get("counted_quantity"), 6, Decimal("1e12"), positive=False
                )
                if item and counted != counted.quantize(
                    Decimal(1).scaleb(-item.base_unit.decimal_places)
                ):
                    raise ValidationError(
                        f"{item.code} allows {item.base_unit.decimal_places} decimal places."
                    )
        except ValidationError as error:
            errors.extend(error.messages)
        raw_value = row.get("value")
        if raw_value is not None:
            if setup is None:
                errors.append("Leave the value empty when stock valuation is not active.")
            else:
                try:
                    value = money(raw_value, places)
                except ValidationError as error:
                    errors.extend(error.messages)
        last = before = reserved = delta = None
        needs_value = False
        if warehouse and item:
            if (warehouse.pk, item.pk) in seen:
                errors.append("This warehouse and item already appear earlier in the file.")
            seen.add((warehouse.pk, item.pk))
            if check_state:
                movements = bucket_movements(company.pk, warehouse.pk, item.pk)
                last, before = movement_snapshot(movements)
                reserved = stock_reservations(company.pk, warehouse.pk, item.pk)
                expected = row.get("expected_movement_id", "unset")
                if expected != "unset" and (str(last) if last else None) != (
                    str(expected) if expected else None
                ):
                    errors.append(
                        f"Stock changed for {item.code} since the sheet was previewed. "
                        "Preview and recount."
                    )
                if counted is not None:
                    delta = counted - before
                    if abs(delta) >= Decimal("1e12"):
                        errors.append("The difference must be under one trillion units.")
                    elif delta < 0 and before - reserved < -delta:
                        errors.append(
                            f"Counted {format(counted, 'f')} is below the {format(reserved, 'f')} "
                            f"reserved for sales orders (on hand {format(before, 'f')})."
                        )
                    needs_value = setup is not None and delta > 0 and before == 0
                    if needs_value and raw_value is None:
                        errors.append("Enter the total value of the added units.")
                    elif not needs_value and raw_value is not None and setup is not None:
                        errors.append(
                            "A value is only allowed when counting stock into an empty "
                            "valued bucket."
                        )
        results.append(
            {
                "line": line,
                "warehouse_code": warehouse.code if warehouse else str(row.get("warehouse_code")),
                "item_code": item.code if item else str(row.get("item_code")),
                "on_hand": format(before, ".6f") if before is not None else None,
                "reserved": format(reserved, ".6f") if reserved is not None else None,
                "counted": format(counted, ".6f") if counted is not None else None,
                "difference": format(delta, ".6f") if delta is not None else None,
                "no_change": delta == 0 if delta is not None else False,
                "value_required": needs_value,
                "value": format(value, f".{places}f") if value is not None else None,
                "last_movement_id": last,
                "errors": errors,
            }
        )
        if not errors:
            plans.append((warehouse, item, counted, value, last, delta))
    return results, plans


def preview_count_rows(actor, company_id, rows):
    """Report per-row differences and problems for a physical count sheet."""
    for permission in (GRANTS["count"], "inventory.read", "catalog.read"):
        require_permission(actor, company_id, permission)
    company = get_object_or_404(Company.objects, pk=company_id, is_active=True)
    enabled(company, "inventory")
    setup = valuation_setup(company_id)
    if setup:
        require_permission(actor, company_id, "finance.read")
    results, _ = plan_count_rows(company, rows, setup)
    return results, setup


def count_document_token(client_token, warehouse, chunk=0):
    return uuid5(client_token, f"{warehouse.pk}:{chunk}" if chunk else f"{warehouse.pk}")


@transaction.atomic
def import_count_sheet(actor, company_id, client_token, reason, rows):
    """Post changed sheet rows as one count document per warehouse, or none, under one lock.

    Returns (documents, created, posted_rows, skipped_rows).
    """
    from foundation.models import AuditEvent

    company = lock_company(actor, company_id, GRANTS["count"])
    for permission in ("inventory.read", "catalog.read"):
        require_permission(actor, company_id, permission)
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_OPENING_IMPORT:
        raise ValidationError(f"Import 1 to {MAX_OPENING_IMPORT} count rows.")
    client_token = UUID(str(client_token))
    reason = text(reason, 1000, "Reason")
    numbered = list(enumerate(rows, 1))
    docs = StockDocument.objects.filter(company=company, import_token=client_token)
    replay = docs.exists()
    enabled(company, "inventory")
    setup = valuation_setup(company_id)
    if setup:
        require_permission(actor, company_id, "finance.read")
    results, plans = plan_count_rows(company, numbered, setup, check_state=not replay)
    failed = [result for result in results if result["errors"]]
    if failed and replay:
        raise RequisitionConflict("This import token was already used with different content.")
    if failed:
        messages = [f"Row {r['line']}: {message}" for r in failed for message in r["errors"]]
        if len(messages) > 100:
            messages = [*messages[:100], f"{len(messages) - 100} more problems not shown."]
        raise ValidationError({"rows": messages})
    sheet = fingerprint(
        actor,
        {
            "reason": reason,
            "rows": sorted(
                [
                    str(warehouse.pk),
                    str(item.pk),
                    format(counted, ".6f"),
                    format(value, ".4f") if value is not None else None,
                    str(row.get("expected_movement_id") or ""),
                ]
                for (warehouse, item, counted, value, *_), (_, row) in zip(
                    plans, numbered, strict=True
                )
            ),
        },
    )
    if replay:
        event = AuditEvent.objects.filter(
            company=company,
            action="inventory.count_imported",
            metadata__import_token=str(client_token),
        ).first()
        if not event or event.metadata.get("sheet") != sheet:
            raise RequisitionConflict("This import token was already used with different content.")
        stored = list(docs.order_by("number"))
        return stored, False, event.metadata["rows_posted"], event.metadata["rows_skipped"]
    changed = [plan for plan in plans if plan[5] != 0]
    skipped = len(plans) - len(changed)
    groups = {}
    for plan in changed:
        groups.setdefault(plan[0], []).append(plan)
    posted = []
    for warehouse, group in groups.items():
        for chunk, start in enumerate(range(0, len(group), 50)):
            lines = [
                {
                    "item_id": str(item.pk),
                    "expected_movement_id": str(last) if last else None,
                    "counted_quantity": format(counted, "f"),
                    **({"entered_value": format(value, "f")} if value is not None else {}),
                }
                for _, item, counted, value, last, _ in group[start : start + 50]
            ]
            row, _ = post_correction(
                actor,
                company_id,
                "count",
                count_document_token(client_token, warehouse, chunk),
                warehouse.pk,
                lines,
                reason,
                f"Import {client_token}",
                None,
                import_token=client_token,
            )
            posted.append(row)
    if posted:
        audit(
            company,
            actor,
            "inventory.count_imported",
            company,
            documents=len(posted),
            rows_posted=len(changed),
            rows_skipped=skipped,
            import_token=str(client_token),
            sheet=sheet,
        )
    return posted, bool(posted), len(changed), skipped
