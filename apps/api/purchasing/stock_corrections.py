"""Post documented opening stock and physical count differences under the company lock."""

from decimal import Decimal, localcontext

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404

from accounting.models import Account, StockValuationSetup
from accounting.services import money, text
from accounting.valuation import post_stock
from foundation.access import require_permission
from foundation.services import audit
from masters.models import Item

from .fulfillment import decimal_value, enabled, fingerprint, number
from .inventory import identifier, verify_available
from .models import StockDocument, StockDocumentLine, StockMovement, Warehouse
from .services import RequisitionConflict, lock_company

GRANTS = {"opening": "inventory.opening", "count": "inventory.count"}
COUNTERS = {"opening": "OB", "count": "SC"}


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
                    "last": line["last"],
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
