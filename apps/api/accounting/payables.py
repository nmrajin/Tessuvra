"""Supplier settlement commands. All posting shares the ledger company lock."""

import uuid
from decimal import Decimal, localcontext

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, DecimalField, F, Sum, When
from django.shortcuts import get_object_or_404

from foundation.access import require_permission
from foundation.services import audit
from purchasing.models import GoodsReceipt, StockDocument

from .models import (
    Account,
    JournalEntry,
    JournalLine,
    PayableEntry,
    PayableSetup,
    StockPosting,
    StockValuationSetup,
)
from .services import (
    LedgerConflict,
    _post,
    day,
    digest,
    enabled,
    ledger_for,
    lock,
    money,
    period_for,
    text,
)
from .valuation import company_day, rounded

ACCOUNT_KINDS = {
    "payable_account": "liability",
    "service_account": "expense",
    "variance_account": "expense",
    "bank_account": "asset",
}
GRANTS = {"bill": "payables.post", "credit": "payables.post", "payment": "payables.pay"}


def active(rows):
    return rows.filter(reverses__isnull=True, reversal__isnull=True)


@transaction.atomic
def configure(actor, company_id, values):
    company = lock(actor, company_id, "finance.configure")
    require_permission(actor, company_id, "payables.read")
    enabled(company)
    ledger_for(company)
    accounts = {}
    for key, kind in ACCOUNT_KINDS.items():
        account = get_object_or_404(
            Account.objects, company=company, pk=values[f"{key}_id"], kind=kind, is_active=True
        )
        accounts[key] = account
    if len({account.pk for account in accounts.values()}) != len(accounts):
        raise ValidationError("Use distinct accounts for the four supplier posting roles.")
    stock = StockValuationSetup.objects.filter(company=company).first()
    if stock and (
        stock.clearing_account_id == accounts["payable_account"].pk
        or stock.inventory_account_id == accounts["bank_account"].pk
    ):
        raise ValidationError(
            "Use separate accounts for cash, inventory, receipt accrual and supplier payables."
        )
    existing = PayableSetup.objects.filter(company=company).first()
    if existing:
        if any(getattr(existing, f"{key}_id") != account.pk for key, account in accounts.items()):
            raise LedgerConflict("Supplier accounting mappings are fixed after setup.")
        return existing, False
    setup = PayableSetup.objects.create(company=company, created_by=actor, **accounts)
    audit(
        company,
        actor,
        "payables.configured",
        setup,
        **{key: str(row.pk) for key, row in accounts.items()},
    )
    return setup, True


def settlement_effect():
    return Case(
        When(reverses__isnull=True, then=F("amount")),
        default=-F("amount"),
        output_field=DecimalField(max_digits=38, decimal_places=4),
    )


def remaining(bill):
    with localcontext() as context:
        context.prec = 48
        settled = bill.settlements.aggregate(total=Sum(settlement_effect(), default=0))["total"]
        return bill.amount - settled


def source_cost(ledger, receipt):
    lines = list(
        receipt.lines.select_related("order_line", "item", "unit").order_by("order_line__position")
    )
    if not lines:
        raise LedgerConflict("The receipt has no accepted quantities.")
    accrual = Decimal(0)
    clearing = None
    if any(line.item.kind == "stock" for line in lines):
        stock = (
            StockPosting.objects.filter(receipt=receipt, is_reversal=False, finalized=True)
            .select_related("setup")
            .first()
        )
        if stock is None:
            raise LedgerConflict(
                "Activate stock valuation before receiving goods for supplier billing."
            )
        accrual, clearing = stock.clearing_delta, stock.setup.clearing_account_id
    # A service receipt records acceptance. Expense is first recognized by the supplier bill.
    service = sum(
        (
            rounded(line.quantity * line.order_line.unit_price, ledger.decimal_places)
            for line in lines
            if line.item.kind == "service"
        ),
        Decimal(0),
    )
    return accrual, service, clearing, lines


def journal_lines(row, clearing):
    if row.kind == "bill":
        return [
            (row.setup.payable_account_id, -row.amount),
            (clearing, row.accrual),
            (row.setup.service_account_id, row.service_cost),
            (row.setup.variance_account_id, row.amount - row.accrual - row.service_cost),
        ]
    if row.kind == "credit":
        return [
            (row.setup.payable_account_id, row.amount),
            (clearing, -row.accrual),
            (row.setup.variance_account_id, row.accrual - row.amount),
        ]
    return [(row.setup.payable_account_id, row.amount), (row.setup.bank_account_id, -row.amount)]


def write_entry(actor, company, ledger, posting_date, row, clearing=None, source=None):
    journal = JournalEntry.objects.create(
        company=company,
        ledger=ledger,
        period=period_for(company, posting_date),
        entry_date=posting_date,
        reference=row.reference,
        description=row.note or f"{row.get_kind_display()} · {row.supplier_name}",
        client_token=uuid.uuid4(),
        creation_hash=row.creation_hash,
        independent_posting=False,
        preparer_ids=[str(actor.pk)],
        created_by=actor,
        updated_by=actor,
        origin="payable",
        reverses=source.journal if source else None,
    )
    row.journal = journal
    row.save()
    if source:
        for line in source.journal.lines.all():
            JournalLine.objects.create(
                company=company,
                journal=journal,
                position=line.position,
                account_id=line.account_id,
                debit=line.credit,
                credit=line.debit,
                snapshot=line.snapshot,
                memo=line.memo,
            )
    else:
        for position, (account, signed) in enumerate(
            ((account, signed) for account, signed in journal_lines(row, clearing) if signed), 1
        ):
            money(abs(signed), ledger.decimal_places)
            JournalLine.objects.create(
                company=company,
                journal=journal,
                position=position,
                account_id=account,
                debit=max(Decimal(0), signed),
                credit=max(Decimal(0), -signed),
            )
    _post(actor, journal)
    audit(
        company,
        actor,
        "payables.reversed" if source else "payables.posted",
        row,
        kind=row.kind,
        journal=str(journal.pk),
        amount=str(row.amount),
        reference=row.reference,
    )
    return row


@transaction.atomic
def post(
    actor, company_id, kind, source_id, client_token, reference, amount, note="", due_date=None
):
    if kind not in GRANTS:
        raise ValidationError("Choose a supported supplier transaction.")
    company = lock(actor, company_id, GRANTS[kind])
    require_permission(actor, company_id, "payables.read")
    ledger = ledger_for(company)
    reference = text(reference, 100, "Supplier document or payment reference").upper()
    note = text(note, 1000, "Note", False)
    amount = money(amount, ledger.decimal_places)
    if not amount or len(reference) > 100:
        raise ValidationError("Enter a positive amount and a reference up to 100 characters.")
    due_date = day(due_date) if due_date else None
    creation_hash = digest(
        actor,
        {
            "kind": kind,
            "source": str(source_id),
            "reference": reference,
            "amount": format(amount, ".4f"),
            "note": note,
            "due": due_date,
        },
    )
    rows = PayableEntry.objects.filter(company=company)
    repeated = rows.filter(client_token=client_token).first()
    if repeated:
        if repeated.creation_hash != creation_hash:
            raise LedgerConflict("This submission token was used with different details.")
        return repeated, False
    enabled(company)
    setup = PayableSetup.objects.filter(company=company).first()
    if not setup:
        raise ValidationError("Configure supplier accounting accounts first.")
    posting_date = company_day(company)
    with localcontext() as context:
        context.prec = 48
        source_bill = stock_return = clearing = None
        accrual = service = Decimal(0)
        if kind == "bill":
            if not due_date:
                raise ValidationError("Enter the supplier invoice due date.")
            receipt = get_object_or_404(
                GoodsReceipt.objects.select_related("order"), company=company, pk=source_id
            )
            if receipt.reversed_at or active(rows).filter(receipt=receipt, kind="bill").exists():
                raise LedgerConflict("Select an active receipt without a supplier bill.")
            accrual, service, clearing, _ = source_cost(ledger, receipt)
        else:
            if due_date:
                raise ValidationError("Only supplier bills have a due date.")
            if kind == "credit":
                stock_return = get_object_or_404(
                    StockDocument.objects, company=company, pk=source_id, kind="supplier_return"
                )
                if (
                    stock_return.reversed_at
                    or active(rows).filter(stock_return=stock_return).exists()
                ):
                    raise LedgerConflict("Select an active supplier return without a credit note.")
                source_bill = (
                    active(rows).filter(receipt_id=stock_return.receipt_id, kind="bill").first()
                )
                if not source_bill:
                    raise LedgerConflict("Post the supplier bill before recording its credit note.")
                stock = get_object_or_404(
                    StockPosting.objects.select_related("setup"),
                    document=stock_return,
                    is_reversal=False,
                    finalized=True,
                )
                accrual, clearing = -stock.clearing_delta, stock.setup.clearing_account_id
            else:
                source_bill = get_object_or_404(active(rows).filter(kind="bill"), pk=source_id)
                if amount > remaining(source_bill):
                    raise LedgerConflict("Payment exceeds the outstanding supplier bill balance.")
                credited = (
                    active(rows).filter(bill=source_bill, kind="credit").values("stock_return_id")
                )
                if (
                    StockDocument.objects.filter(
                        receipt_id=source_bill.receipt_id,
                        kind="supplier_return",
                        reversed_at__isnull=True,
                    )
                    .exclude(pk__in=credited)
                    .exists()
                ):
                    raise LedgerConflict(
                        "Record the credit notes for active supplier returns before paying."
                    )
            receipt = source_bill.receipt
        if ledger.currency != receipt.order.currency or company.currency != ledger.currency:
            raise ValidationError(
                "Supplier accounting requires a matching order and ledger currency."
            )
        if clearing == setup.payable_account_id:
            raise ValidationError(
                "Use separate accounts for supplier payables and receipt accrual."
            )
        if rows.filter(receipt=receipt, journal__entry_date__gt=posting_date).exists():
            raise LedgerConflict("Supplier posting dates cannot move backwards for this receipt.")
        supplier_id = receipt.order.supplier_id
        if active(rows).filter(supplier_id=supplier_id, kind=kind, reference=reference).exists():
            raise LedgerConflict("This supplier reference has already been recorded.")
        row = PayableEntry(
            company=company,
            setup=setup,
            supplier_id=supplier_id,
            supplier_name=receipt.order.supplier_snapshot["name"],
            receipt=receipt,
            bill=source_bill,
            stock_return=stock_return,
            kind=kind,
            reference=reference,
            note=note,
            amount=amount,
            accrual=accrual,
            service_cost=service,
            due_date=due_date,
            client_token=client_token,
            creation_hash=creation_hash,
            created_by=actor,
        )
        return write_entry(actor, company, ledger, posting_date, row, clearing), True


@transaction.atomic
def reverse(actor, company_id, record_id, client_token, note):
    company = lock(actor, company_id, "payables.reverse")
    require_permission(actor, company_id, "payables.read")
    rows = PayableEntry.objects.filter(company=company).select_related("journal__ledger", "setup")
    source = get_object_or_404(rows, pk=record_id, reverses__isnull=True)
    note = text(note, 1000, "Reversal reason")
    creation_hash = digest(actor, {"reverse": str(record_id), "note": note})
    repeat = rows.filter(client_token=client_token).first()
    if repeat:
        if repeat.creation_hash != creation_hash:
            raise LedgerConflict("This submission token was used with different details.")
        return repeat, False
    if rows.filter(reverses=source).exists():
        raise LedgerConflict("This transaction has already been reversed.")
    if active(source.settlements.all()).exists():
        raise LedgerConflict(
            "Reverse the active credit notes and payments before reversing the bill."
        )
    posting_date = company_day(company)
    if rows.filter(receipt=source.receipt, journal__entry_date__gt=posting_date).exists():
        raise LedgerConflict("Supplier posting dates cannot move backwards for this receipt.")
    row = PayableEntry(
        company=company,
        setup=source.setup,
        supplier_id=source.supplier_id,
        supplier_name=source.supplier_name,
        receipt_id=source.receipt_id,
        bill_id=source.bill_id,
        stock_return_id=source.stock_return_id,
        kind=source.kind,
        reference=source.reference,
        note=note,
        amount=source.amount,
        accrual=source.accrual,
        service_cost=source.service_cost,
        due_date=source.due_date,
        reverses=source,
        client_token=client_token,
        creation_hash=creation_hash,
        created_by=actor,
    )
    return write_entry(
        actor, company, source.journal.ledger, posting_date, row, source=source
    ), True


def check_source_reversal(company, **source):
    if active(PayableEntry.objects.filter(company=company, **source)).exists():
        raise LedgerConflict(
            "Reverse the linked supplier accounting records before correcting this stock source."
        )
