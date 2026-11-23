"""Customer invoice and collection commands under the company ledger lock."""

from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils.timezone import localdate

from foundation.access import require_permission
from foundation.services import audit
from purchasing.fulfillment import number
from sales.models import SalesFulfillment

from .models import Account, PayableSetup, ReceivableEntry, ReceivableSetup, StockValuationSetup
from .services import LedgerConflict, day, digest, enabled, ledger_for, lock, money, text
from .settlements import active, remaining, write_journal
from .valuation import company_day, rounded

ACCOUNT_KINDS = {
    "receivable_account": "asset",
    "revenue_account": "income",
    "bank_account": "asset",
}
GRANTS = {"invoice": "receivables.invoice", "collection": "receivables.collect"}


@transaction.atomic
def configure(actor, company_id, values):
    company = lock(actor, company_id, "finance.configure")
    require_permission(actor, company_id, "receivables.read")
    enabled(company)
    ledger_for(company)
    accounts = {
        key: get_object_or_404(
            Account.objects, company=company, pk=values[f"{key}_id"], kind=kind, is_active=True
        )
        for key, kind in ACCOUNT_KINDS.items()
    }
    if len({account.pk for account in accounts.values()}) != len(ACCOUNT_KINDS):
        raise ValidationError("Use distinct customer receivable, revenue and bank accounts.")
    if (
        StockValuationSetup.objects.filter(
            company=company,
            inventory_account__in=[accounts["receivable_account"], accounts["bank_account"]],
        ).exists()
        or PayableSetup.objects.filter(
            company=company, bank_account=accounts["receivable_account"]
        ).exists()
    ):
        raise ValidationError(
            "Use separate accounts for receivables, inventory and settlement cash."
        )
    existing = ReceivableSetup.objects.filter(company=company).first()
    if existing:
        if any(getattr(existing, f"{key}_id") != account.pk for key, account in accounts.items()):
            raise LedgerConflict("Customer accounting mappings are fixed after setup.")
        return existing, False
    setup = ReceivableSetup.objects.create(company=company, created_by=actor, **accounts)
    audit(
        company,
        actor,
        "receivables.configured",
        setup,
        **{key: str(account.pk) for key, account in accounts.items()},
    )
    return setup, True


def invoice_lines(fulfillment, precision):
    with localcontext() as context:
        context.prec = 50
        return [
            {
                "item": line.order_line.snapshot["item_code"],
                "unit": line.order_line.snapshot["unit_code"],
                "quantity": line.quantity,
                "unit_price": line.order_line.unit_price,
                "amount": rounded(line.quantity * line.order_line.unit_price, precision),
            }
            for line in fulfillment.lines.select_related("order_line")
        ]


def invoice_total(lines, precision):
    with localcontext() as context:
        context.prec = 50
        return money(sum((line["amount"] for line in lines), Decimal(0)), precision)


def write_entry(actor, company, ledger, posting_date, row, source=None):
    setup = row.setup
    signed = (
        [(setup.receivable_account_id, row.amount), (setup.revenue_account_id, -row.amount)]
        if row.kind == ReceivableEntry.Kind.INVOICE
        else [(setup.bank_account_id, row.amount), (setup.receivable_account_id, -row.amount)]
    )
    customer_name = row.fulfillment.order.customer_snapshot["name"]
    journal = write_journal(
        actor,
        company,
        ledger,
        posting_date,
        row,
        origin="receivable",
        description=f"{row.get_kind_display()} · {customer_name}",
        signed=signed,
        source=source,
    )
    audit(
        company,
        actor,
        "receivables.reversed" if source else "receivables.posted",
        row,
        kind=row.kind,
        journal=str(journal.pk),
        reference=row.reference,
        amount=str(row.amount),
    )
    return row


def repeated_entry(rows, client_token, creation_hash):
    row = rows.filter(client_token=client_token).first()
    if row and row.creation_hash != creation_hash:
        raise LedgerConflict("This submission token was used with different details.")
    return row


def ensure_posting_date(rows, fulfillment, posting_date):
    if (
        posting_date < localdate(fulfillment.created_at, ZoneInfo(fulfillment.company.timezone))
        or rows.filter(fulfillment=fulfillment, journal__entry_date__gt=posting_date).exists()
    ):
        raise LedgerConflict("Customer posting dates cannot move backwards for this fulfillment.")


@transaction.atomic
def post(
    actor,
    company_id,
    kind,
    source_id,
    client_token,
    note="",
    due_date=None,
    reference="",
    amount=None,
):
    if kind not in GRANTS:
        raise ValidationError("Choose a supported customer transaction.")
    company = lock(actor, company_id, GRANTS[kind])
    require_permission(actor, company_id, "receivables.read")
    ledger = ledger_for(company)
    note = text(note, 1000, "Note", False)
    if kind == ReceivableEntry.Kind.INVOICE:
        due_date = day(due_date)
        if reference or amount is not None:
            raise ValidationError("Customer invoice amounts come from the selected fulfillment.")
    else:
        reference = text(reference, 100, "Payment reference").upper()
        amount = money(amount, ledger.decimal_places)
        if not amount or len(reference) > 100 or due_date:
            raise ValidationError(
                "Enter a positive collection with a reference up to 100 characters."
            )
    creation_hash = digest(
        actor,
        {
            "kind": kind,
            "source": str(source_id),
            "note": note,
            "due": due_date,
            "reference": reference,
            "amount": format(amount, ".4f") if amount is not None else None,
        },
    )
    rows = ReceivableEntry.objects.filter(company=company)
    repeat = repeated_entry(rows, client_token, creation_hash)
    if repeat:
        return repeat, False
    enabled(company)
    setup = ReceivableSetup.objects.filter(company=company).first()
    if not setup:
        raise ValidationError("Configure customer accounting accounts first.")
    posting_date = company_day(company)
    invoice = None
    if kind == ReceivableEntry.Kind.INVOICE:
        fulfillment = get_object_or_404(
            SalesFulfillment.objects.select_related("order", "company"),
            company=company,
            pk=source_id,
            status=SalesFulfillment.Status.POSTED,
        )
        if active(rows).filter(fulfillment=fulfillment, kind="invoice").exists():
            raise LedgerConflict("This fulfillment already has an active customer invoice.")
        if due_date < posting_date:
            raise ValidationError("The invoice due date must be on or after the posting date.")
        amount = invoice_total(
            invoice_lines(fulfillment, ledger.decimal_places), ledger.decimal_places
        )
        if not amount:
            raise ValidationError("This fulfillment has no invoiceable amount.")
        reference = number(company, "CI")
    else:
        invoice = get_object_or_404(
            active(rows)
            .filter(kind="invoice", journal__status="posted")
            .select_related("fulfillment__order", "fulfillment__company"),
            pk=source_id,
        )
        fulfillment = invoice.fulfillment
        if amount > remaining(invoice):
            raise LedgerConflict("Collection exceeds the outstanding customer invoice balance.")
        if active(rows).filter(kind="collection", reference=reference).exists():
            raise LedgerConflict("This collection reference has already been recorded.")
    if ledger.currency != company.currency or ledger.currency != fulfillment.order.currency:
        raise ValidationError(
            "Customer accounting requires matching company, ledger and order currency."
        )
    ensure_posting_date(rows, fulfillment, posting_date)
    row = ReceivableEntry(
        company=company,
        setup=setup,
        fulfillment=fulfillment,
        invoice=invoice,
        kind=kind,
        reference=reference,
        note=note,
        amount=amount,
        due_date=due_date,
        client_token=client_token,
        creation_hash=creation_hash,
        created_by=actor,
    )
    return write_entry(actor, company, ledger, posting_date, row), True


@transaction.atomic
def reverse(actor, company_id, record_id, client_token, note):
    company = lock(actor, company_id, "receivables.reverse")
    require_permission(actor, company_id, "receivables.read")
    rows = ReceivableEntry.objects.filter(company=company).select_related(
        "journal__ledger", "setup", "fulfillment__order", "fulfillment__company"
    )
    source = get_object_or_404(rows, pk=record_id, reverses__isnull=True, journal__status="posted")
    note = text(note, 1000, "Reversal reason")
    creation_hash = digest(actor, {"reverse": str(record_id), "note": note})
    repeat = repeated_entry(rows, client_token, creation_hash)
    if repeat:
        return repeat, False
    if rows.filter(reverses=source).exists():
        raise LedgerConflict("This customer transaction has already been reversed.")
    if active(source.settlements.all()).exists():
        raise LedgerConflict("Reverse active collections before reversing this invoice.")
    posting_date = company_day(company)
    ensure_posting_date(rows, source.fulfillment, posting_date)
    row = ReceivableEntry(
        company=company,
        setup=source.setup,
        fulfillment=source.fulfillment,
        invoice_id=source.invoice_id,
        kind=source.kind,
        reference=source.reference,
        note=note,
        amount=source.amount,
        due_date=source.due_date,
        reverses=source,
        client_token=client_token,
        creation_hash=creation_hash,
        created_by=actor,
    )
    return write_entry(actor, company, source.journal.ledger, posting_date, row, source), True


def check_fulfillment_reversal(company, fulfillment):
    if active(
        ReceivableEntry.objects.filter(company=company, fulfillment=fulfillment, kind="invoice")
    ).exists():
        raise LedgerConflict(
            "Reverse the active customer invoice before correcting this fulfillment."
        )
