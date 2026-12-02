"""Shared helpers for posted customer and supplier documents."""

import uuid
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import Case, DecimalField, F, OuterRef, Subquery, Sum, Value, When
from django.db.models.functions import Coalesce

from .models import (
    Account,
    JournalEntry,
    JournalLine,
    PayableSetup,
    ReceivableSetup,
    StockValuationSetup,
)
from .services import _post, money, period_for


def control_account_ids(company):
    """Accounts mapped to payables, receivables or stock valuation roles other than cash."""
    ids = set()
    payable = PayableSetup.objects.filter(company=company).first()
    if payable:
        ids |= {payable.payable_account_id, payable.service_account_id, payable.variance_account_id}
    receivable = ReceivableSetup.objects.filter(company=company).first()
    if receivable:
        ids |= {receivable.receivable_account_id, receivable.revenue_account_id}
    stock = StockValuationSetup.objects.filter(company=company).first()
    if stock:
        ids |= {
            stock.inventory_account_id,
            stock.clearing_account_id,
            stock.issue_account_id,
            stock.variance_account_id,
        }
    return ids


def settlement_bank_account(company, default_id, requested_id):
    """Resolve the cash or bank account a payment, collection or refund posts to."""
    if requested_id is None or str(requested_id) == str(default_id):
        return default_id
    account = Account.objects.filter(company=company, pk=requested_id).first()
    if not account or account.kind != "asset" or not account.is_active:
        raise ValidationError("Choose an active cash or bank asset account of this company.")
    if account.pk in control_account_ids(company):
        raise ValidationError(
            "Control, inventory, accrual and revenue accounts cannot receive settlements."
        )
    return account.pk


def active(rows):
    return rows.filter(reverses__isnull=True, reversal__isnull=True)


def settlement_effect():
    return Case(
        When(reverses__isnull=True, then=F("amount")),
        default=-F("amount"),
        output_field=DecimalField(max_digits=38, decimal_places=4),
    )


def settlement_total(entries, field, effect):
    total = DecimalField(max_digits=38, decimal_places=4)
    amounts = (
        entries.filter(**{field: OuterRef("pk")})
        .order_by()
        .values(field)
        .annotate(total=Sum(effect, output_field=total))
        .values("total")
    )
    return Coalesce(Subquery(amounts, output_field=total), Value(Decimal(0)), output_field=total)


def write_journal(
    actor,
    company,
    ledger,
    posting_date,
    row,
    *,
    origin,
    description,
    signed,
    source,
    line_memos=(),
    attach_sources=None,
):
    journal = JournalEntry.objects.create(
        company=company,
        ledger=ledger,
        period=period_for(company, posting_date),
        entry_date=posting_date,
        reference=row.reference,
        description=row.note or description,
        client_token=uuid.uuid4(),
        creation_hash=row.creation_hash,
        independent_posting=False,
        preparer_ids=[str(actor.pk)],
        created_by=actor,
        updated_by=actor,
        origin=origin,
        reverses=source.journal if source else None,
    )
    row.journal = journal
    row.save()
    if attach_sources:
        attach_sources()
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
        for position, (account, amount) in enumerate(
            ((account, amount) for account, amount in signed if amount), 1
        ):
            money(abs(amount), ledger.decimal_places)
            JournalLine.objects.create(
                company=company,
                journal=journal,
                position=position,
                account_id=account,
                debit=max(Decimal(0), amount),
                credit=max(Decimal(0), -amount),
                memo=line_memos[position - 1] if line_memos else "",
            )
    return _post(actor, journal)
