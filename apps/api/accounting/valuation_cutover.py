"""Initialize valuation from an itemized snapshot of pre-existing on-hand stock."""

from decimal import Decimal, localcontext

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Sum
from django.shortcuts import get_object_or_404

from foundation.access import require_permission
from foundation.services import audit
from purchasing.models import StockMovement

from .models import Account, JournalLine, StockPosting, StockValuationSetup, StockValue
from .services import LedgerConflict, _post, digest, ledger_for, lock, money, period_for, text
from .valuation import activate_setup, company_day, journal_draft

MAX_BUCKETS = 5000


def snapshot(company_id):
    movements = StockMovement.objects.filter(company_id=company_id)
    last = movements.order_by("-occurred_at", "-id").values_list("id", flat=True).first()
    buckets = list(
        movements.values(
            "warehouse_id", "item_id", "warehouse__code", "item__code", "item__base_unit__code"
        )
        .annotate(quantity=Sum("quantity"))
        .exclude(quantity=0)
        .order_by("warehouse__code", "item__code")[: MAX_BUCKETS + 1]
    )
    if len(buckets) > MAX_BUCKETS:
        raise LedgerConflict("The company exceeds the 5,000 warehouse item cutover limit.")
    if any(row["quantity"] < 0 for row in buckets):
        raise LedgerConflict("Reconcile negative warehouse balances before activating valuation.")
    return last, buckets


@transaction.atomic
def cutover(actor, company_id, *, accounts, last_movement_id, reference, offset_id, buckets):
    company = lock(actor, company_id, "finance.configure")
    require_permission(actor, company_id, "inventory.manage")
    require_permission(actor, company_id, "inventory.read")
    ledger = ledger_for(company)
    reference = text(reference, 160, "Cutover reference")
    if len(buckets) > MAX_BUCKETS:
        raise ValidationError("Use at most 5,000 warehouse items in a valuation cutover.")
    values = {}
    for row in buckets:
        key = (str(row["warehouse_id"]), str(row["item_id"]))
        if key in values:
            raise ValidationError("Supply one value per warehouse item.")
        values[key] = money(row["total_value"], ledger.decimal_places)
    creation_hash = digest(
        actor,
        {
            "reference": reference,
            "offset": offset_id,
            "accounts": accounts,
            "snapshot": last_movement_id,
            "values": [[*key, format(value, ".4f")] for key, value in sorted(values.items())],
        },
    )
    existing = StockPosting.objects.filter(company=company, is_cutover=True, finalized=True).first()
    if existing and existing.cutover_hash == creation_hash:
        return existing.setup, False
    if existing or StockValuationSetup.objects.filter(company=company).exists():
        raise LedgerConflict("Stock valuation is already active.")
    last, current = snapshot(company_id)
    if last is None:
        raise LedgerConflict("This company has no stock history. Use standard activation.")
    if str(last) != str(last_movement_id):
        raise LedgerConflict(
            "Stock changed after this snapshot. Reload and verify the values again."
        )
    keys = {(str(row["warehouse_id"]), str(row["item_id"])) for row in current}
    if keys != set(values):
        raise ValidationError("Supply a verified total value for every warehouse item on hand.")
    offset = get_object_or_404(
        Account.objects, company=company, pk=offset_id, kind="equity", is_active=True
    )
    date = company_day(company)
    period_for(company, date)
    setup, _ = activate_setup(actor, company_id, accounts, historical=True)
    with localcontext() as context:
        context.prec = 50
        total = money(sum(values.values(), Decimal(0)), ledger.decimal_places)
        previous = JournalLine.objects.filter(
            company=company,
            account=setup.inventory_account,
            journal__status="posted",
            journal__entry_date__lte=date,
        ).aggregate(total=Sum(F("debit") - F("credit"), default=0))["total"]
        delta = total - previous
        journal = journal_draft(
            actor,
            company,
            setup,
            reference,
            setup.pk,
            date,
            {setup.inventory_account_id: delta, offset.pk: -delta},
        )
        posting = StockPosting.objects.create(
            company=company,
            setup=setup,
            created_by=actor,
            posting_date=date,
            journal=journal,
            is_cutover=True,
            cutover_offset=offset,
            cutover_reference=reference,
            cutover_hash=creation_hash,
        )
        rows = []
        for bucket in current:
            warehouse, item = bucket["warehouse_id"], bucket["item_id"]
            value = values[(str(warehouse), str(item))]
            rows.append(
                StockValue(
                    company=company,
                    posting=posting,
                    warehouse_id=warehouse,
                    item_id=item,
                    quantity_after=bucket["quantity"],
                    value_after=value,
                    value_delta=value,
                )
            )
        StockValue.objects.bulk_create(rows)
        if journal:
            _post(actor, journal)
        posting.finalized = True
        posting.save(update_fields=["finalized"])
    audit(
        company,
        actor,
        "inventory.valuation_cutover",
        posting,
        reference=reference,
        buckets=len(current),
    )
    return setup, True
