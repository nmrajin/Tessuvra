"""Opt-in perpetual stock cost and automatic, source-linked ledger commands.

Call only inside the purchasing service's company-locked atomic transaction.
"""

import uuid
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal, localcontext
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone

from foundation.access import require_permission
from foundation.services import audit
from purchasing.models import StockMovement

from .models import (
    Account,
    JournalEntry,
    JournalLine,
    PayableSetup,
    ReceivableSetup,
    StockPosting,
    StockValuationSetup,
    StockValue,
)
from .services import (
    LedgerConflict,
    _post,
    digest,
    enabled,
    ledger_for,
    lock,
    money,
    period_for,
    reject_used_settlement_accounts,
)

ACCOUNT_KINDS = {
    "inventory_account": "asset",
    "clearing_account": "liability",
    "issue_account": "expense",
    "variance_account": "expense",
}


def company_day(company):
    return timezone.now().astimezone(ZoneInfo(company.timezone)).date()


@transaction.atomic
def activate(actor, company_id, values):
    return activate_setup(actor, company_id, values)


def activate_setup(actor, company_id, values, *, historical=False):
    company = lock(actor, company_id, "finance.configure")
    require_permission(actor, company_id, "inventory.manage")
    require_permission(actor, company_id, "inventory.read")
    enabled(company)
    if set(values) != {f"{key}_id" for key in ACCOUNT_KINDS}:
        raise ValidationError("Select the four stock posting accounts.")
    existing = StockValuationSetup.objects.filter(company=company).first()
    if existing:
        if any(str(getattr(existing, key)) != str(value) for key, value in values.items()):
            raise LedgerConflict("Stock valuation account mappings are fixed after activation.")
        return existing, False
    if StockMovement.objects.filter(company=company).exists() != historical:
        raise LedgerConflict(
            "This company has stock history. An opening valuation migration is required; "
            "historical costs cannot be inferred."
            if not historical
            else "This company has no stock history. Use standard activation."
        )
    ledger = ledger_for(company)
    if ledger.currency != company.currency:
        raise ValidationError("Company and ledger currencies must match.")
    accounts = {}
    for key, kind in ACCOUNT_KINDS.items():
        account = get_object_or_404(Account.objects, pk=values[f"{key}_id"], company=company)
        if not account.is_active or account.kind != kind:
            raise ValidationError(f"Select an active {kind} account for {key.replace('_', ' ')}.")
        accounts[key] = account
    if len({account.pk for account in accounts.values()}) != 4:
        raise ValidationError("Use four distinct stock posting accounts.")
    payable = PayableSetup.objects.filter(company=company).first()
    if payable and (
        payable.payable_account_id == accounts["clearing_account"].pk
        or payable.bank_account_id == accounts["inventory_account"].pk
    ):
        raise ValidationError(
            "Use separate accounts for cash, inventory, receipt accrual and payables."
        )
    if (
        ReceivableSetup.objects.filter(company=company)
        .filter(
            Q(receivable_account=accounts["inventory_account"])
            | Q(bank_account=accounts["inventory_account"])
        )
        .exists()
    ):
        raise ValidationError(
            "Use separate accounts for inventory, receivables and settlement cash."
        )
    reject_used_settlement_accounts(company, accounts.values())
    row = StockValuationSetup.objects.create(
        company=company, ledger=ledger, created_by=actor, historical=historical, **accounts
    )
    audit(
        company,
        actor,
        "inventory.valuation_activated",
        row,
        currency=ledger.currency,
        **{key: str(value) for key, value in values.items()},
    )
    return row, True


def latest(company_id, warehouse_id, item_id):
    return (
        StockValue.objects.filter(company_id=company_id, warehouse_id=warehouse_id, item_id=item_id)
        .order_by("-id")
        .first()
    )


def rounded(value, precision):
    amount = value.quantize(Decimal(1).scaleb(-precision), rounding=ROUND_HALF_UP)
    money(abs(amount), precision)
    return amount


def cumulative_share(total, quantity, previous, added, precision):
    with localcontext() as context:
        context.prec = 50
        return rounded(total * (previous + added) / quantity, precision) - rounded(
            total * previous / quantity, precision
        )


def state(company, movement):
    previous = latest(company.pk, movement.warehouse_id, movement.item_id)
    return (previous.quantity_after, previous.value_after) if previous else (Decimal(0), Decimal(0))


def outbound(quantity, quantity_before, value_before, setup):
    if quantity_before < quantity or quantity_before <= 0:
        raise LedgerConflict("Stock quantity and valuation disagree. Reconcile before posting.")
    # Exhausting a bucket consumes its exact remaining value, including rounding residuals.
    return (
        value_before
        if quantity == quantity_before
        else rounded(value_before * quantity / quantity_before, setup.ledger.decimal_places)
    )


def append(posting, movement, delta):
    quantity, value = state(posting.company, movement)
    quantity += movement.quantity
    value += delta
    if quantity < 0 or value < 0 or (quantity == 0 and value != 0):
        raise LedgerConflict("This correction would leave an invalid stock valuation.")
    money(value, posting.setup.ledger.decimal_places)
    return StockValue.objects.create(
        company=posting.company,
        posting=posting,
        movement=movement,
        warehouse_id=movement.warehouse_id,
        item_id=movement.item_id,
        value_delta=delta,
        quantity_after=quantity,
        value_after=value,
    )


def journal_draft(actor, company, setup, reference, source_id, posting_date, signed, original=None):
    nonzero = [(account, amount) for account, amount in signed.items() if amount]
    if not nonzero:
        return None
    for _, amount in nonzero:
        money(abs(amount), setup.ledger.decimal_places)
    row = JournalEntry.objects.create(
        company=company,
        ledger=setup.ledger,
        period=period_for(company, posting_date),
        entry_date=posting_date,
        reference=reference,
        description=f"Stock {'reversal ' if original else ''}{reference}",
        client_token=uuid.uuid4(),
        creation_hash=digest(actor, {"stock": str(source_id), "reversal": bool(original)}),
        independent_posting=False,
        preparer_ids=[str(actor.pk)],
        created_by=actor,
        updated_by=actor,
        origin="stock",
        reverses=original.journal if original else None,
    )
    if original:
        for line in original.journal.lines.all():
            JournalLine.objects.create(
                company=company,
                journal=row,
                position=line.position,
                account=line.account,
                debit=line.credit,
                credit=line.debit,
                memo=line.memo,
                snapshot=line.snapshot,
            )
    else:
        for position, (account, amount) in enumerate(nonzero, 1):
            JournalLine.objects.create(
                company=company,
                journal=row,
                position=position,
                account_id=account,
                debit=max(amount, Decimal(0)),
                credit=max(-amount, Decimal(0)),
                memo=reference,
            )
    return row


def signed_accounts(setup, kind, inventory_delta, clearing_delta, offset_account_id=None):
    result = defaultdict(Decimal)
    result[setup.inventory_account_id] += inventory_delta
    if kind == "receipt":
        result[setup.clearing_account_id] -= clearing_delta
    elif kind == "opening":
        result[offset_account_id] -= inventory_delta
    elif kind in ("issue", "customer_return", "count"):
        result[setup.issue_account_id] -= inventory_delta
    elif kind == "supplier_return":
        result[setup.clearing_account_id] -= clearing_delta
        result[setup.variance_account_id] += clearing_delta - inventory_delta
    if sum(result.values(), Decimal(0)):
        raise LedgerConflict("Stock posting accounts do not balance.")
    return result


def require_reversible_cost(company, source, *, receipt=False):
    key = {"receipt": source} if receipt else {"document": source}
    if (
        StockValuationSetup.objects.filter(company=company, historical=True).exists()
        and not StockPosting.objects.filter(company=company, is_reversal=False, **key).exists()
    ):
        raise LedgerConflict("This movement predates stock valuation and has no cost to reverse.")


def post_stock(actor, company, source, *, receipt=False, reversal=False):
    """Value movements already appended by the authorized stock command, or roll it all back."""
    if (
        receipt
        and not StockMovement.objects.filter(company=company, receipt_line__receipt=source).exists()
    ):
        return None  # Service-only fulfillment has no stock-accounting prerequisites.
    setup = StockValuationSetup.objects.select_related("ledger").filter(company=company).first()
    if not setup:
        return None
    # Decimal operations on quantities/prices can exceed Python's default 28 digits.
    with localcontext() as context:
        context.prec = 50
        return _post_stock(actor, company, setup, source, receipt=receipt, reversal=reversal)


def _post_stock(actor, company, setup, source, *, receipt, reversal):
    key = {"receipt": source} if receipt else {"document": source}
    if StockPosting.objects.filter(company=company, is_reversal=reversal, **key).exists():
        raise LedgerConflict("This stock transaction has already been valued.")
    posting_date = company_day(company)
    if not reversal:
        enabled(company)
    if setup.ledger.currency != company.currency or (
        receipt and source.order.currency != setup.ledger.currency
    ):
        raise ValidationError(
            "Stock valuation requires matching company, order and ledger currencies."
        )
    # Even free stock/warehouse transfers require an open business posting date.
    period_for(company, posting_date)
    if StockPosting.objects.filter(company=company, posting_date__gt=posting_date).exists():
        raise LedgerConflict(
            "Stock posting dates cannot move backwards. Check company timezone and clock."
        )
    kind = "receipt" if receipt else source.kind
    movements = list(
        StockMovement.objects.filter(
            company=company,
            **(
                {"receipt_line__receipt": source, "kind": "reversal" if reversal else "receipt"}
                if receipt
                else {
                    "document_line__document": source,
                    "kind__in": ["undo_in", "undo_out"] if reversal else ["stock_in", "stock_out"],
                }
            ),
        )
        .select_related(
            "receipt_line__order_line",
            "document_line__receipt_line",
            "document_line__dispatch_line",
        )
        .order_by("receipt_line__order_line__position" if receipt else "document_line__position")
    )
    if not movements:
        return None  # Service-only receipts have no inventory or automatic journal.
    original = None
    calculated = []
    clearing = Decimal(0)
    if reversal:
        original = (
            StockPosting.objects.select_related("journal")
            .filter(company=company, is_reversal=False, **key)
            .first()
        )
        if not original:
            raise LedgerConflict(
                "This movement predates stock valuation and has no cost to reverse."
            )
        originals = list(original.entries.select_related("movement").order_by("id"))
        last_by_bucket = {(entry.warehouse_id, entry.item_id): entry for entry in originals}
        for (warehouse, item), entry in last_by_bucket.items():
            if StockValue.objects.filter(
                company=company,
                warehouse_id=warehouse,
                item_id=item,
                posting_id__gt=original.pk,
                posting__is_reversal=False,
                posting__reversal_posting__isnull=True,
            ).exists():
                raise LedgerConflict(
                    "Reverse later active movements for these warehouse items first."
                )
            current = latest(company.pk, warehouse, item)
            if (current.quantity_after, current.value_after) != (
                entry.quantity_after,
                entry.value_after,
            ):
                raise LedgerConflict(
                    "Stock valuation has dependent changes; reconcile before reversal."
                )
        by_source = {(m.receipt_line_id, m.document_line_id): m for m in movements}
        for entry in reversed(originals):
            movement = by_source[(entry.movement.receipt_line_id, entry.movement.document_line_id)]
            calculated.append((movement, -entry.value_delta))
        clearing = -original.clearing_delta
    else:
        # Simulate each bucket in source-line order before writing the immutable header.
        buckets, transferred = {}, {}
        previous_returns = {}
        if kind == "customer_return":
            from purchasing.inventory import customer_return_quantities

            dispatch_id = movements[0].document_line.dispatch_line.document_id
            previous_returns = customer_return_quantities(dispatch_id, exclude=source.pk)
        for movement in movements:
            bucket = (movement.warehouse_id, movement.item_id)
            quantity, value = buckets.get(bucket, state(company, movement))
            if receipt:
                delta = rounded(
                    movement.quantity * movement.receipt_line.order_line.unit_price,
                    setup.ledger.decimal_places,
                )
                clearing += delta
            elif movement.quantity < 0:
                delta = -outbound(-movement.quantity, quantity, value, setup)
                transferred[movement.item_id] = -delta
                if kind == "supplier_return":
                    receipt_line = movement.document_line.receipt_line
                    received_value = StockValue.objects.filter(
                        movement__receipt_line=receipt_line, movement__kind="receipt"
                    ).first()
                    if not received_value:
                        raise LedgerConflict("The original receipt predates stock valuation.")
                    # Allocate the original receipt value cumulatively, preserving its last cent.
                    prior = StockMovement.objects.filter(
                        company=company,
                        document_line__receipt_line=receipt_line,
                        document_line__document__reversed_at__isnull=True,
                        kind="stock_out",
                    ).exclude(document_line__document=source)
                    already = -sum(prior.values_list("quantity", flat=True), Decimal(0))
                    clearing -= rounded(
                        received_value.value_delta
                        * (already - movement.quantity)
                        / receipt_line.quantity,
                        setup.ledger.decimal_places,
                    ) - rounded(
                        received_value.value_delta * already / receipt_line.quantity,
                        setup.ledger.decimal_places,
                    )
            elif kind == "customer_return":
                dispatch = movement.document_line.dispatch_line
                original_value = StockValue.objects.filter(
                    movement__document_line=dispatch, movement__kind="stock_out"
                ).first()
                if not original_value:
                    raise LedgerConflict("The original dispatch predates stock valuation.")
                delta = cumulative_share(
                    -original_value.value_delta,
                    dispatch.quantity,
                    previous_returns.get(dispatch.pk, Decimal(0)),
                    movement.quantity,
                    setup.ledger.decimal_places,
                )
            elif kind in ("opening", "count"):
                delta = (
                    rounded(value * movement.quantity / quantity, setup.ledger.decimal_places)
                    if quantity
                    else movement.document_line.entered_value
                )
            else:
                delta = transferred[movement.item_id]
            buckets[bucket] = (quantity + movement.quantity, value + delta)
            calculated.append((movement, delta))
    inventory_delta = sum((delta for _, delta in calculated), Decimal(0))
    signed = signed_accounts(
        setup,
        kind,
        inventory_delta,
        clearing,
        source.offset_account_id if kind == "opening" else None,
    )
    journal = journal_draft(
        actor, company, setup, source.number, source.pk, posting_date, signed, original
    )
    posting = StockPosting.objects.create(
        company=company,
        setup=setup,
        **key,
        is_reversal=reversal,
        reverses=original,
        journal=journal,
        clearing_delta=clearing,
        posting_date=posting_date,
        created_by=actor,
    )
    for movement, delta in calculated:
        append(posting, movement, delta)
    if journal:
        _post(actor, journal)
    posting.finalized = True
    posting.save(update_fields=["finalized"])
    audit(
        company,
        actor,
        "inventory.valued",
        posting,
        source=source.number,
        journal=str(journal.pk) if journal else None,
        inventory_delta=str(inventory_delta),
        clearing_delta=str(clearing),
        reversal=reversal,
    )
    return posting
