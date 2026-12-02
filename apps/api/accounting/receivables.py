"""Customer invoice, return and settlement commands under the company ledger lock."""

from decimal import Decimal, localcontext
from uuid import uuid5
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Case, DecimalField, Exists, F, OuterRef, Q, When
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils.timezone import localdate

from foundation.access import require_permission
from foundation.services import audit
from purchasing.fulfillment import decimal_value, number
from purchasing.inventory import (
    customer_return_quantities,
    identifier,
    post_customer_return,
    reverse_document,
)
from sales.models import SalesFulfillment

from .models import Account, PayableSetup, ReceivableEntry, ReceivableSetup, StockValuationSetup
from .services import (
    LedgerConflict,
    day,
    digest,
    enabled,
    ledger_for,
    lock,
    money,
    reject_used_settlement_accounts,
    text,
)
from .settlements import (
    active,
    settlement_bank_account,
    settlement_effect,
    settlement_total,
    write_journal,
)
from .valuation import company_day, cumulative_share, rounded

ACCOUNT_KINDS = {
    "receivable_account": "asset",
    "revenue_account": "income",
    "bank_account": "asset",
}
GRANTS = {"invoice": "receivables.invoice", "collection": "receivables.collect"}
CREDIT_GRANTS = {"refund": "receivables.refund", "apply_credit": "receivables.apply_credit"}
MIN_ALLOCATIONS, MAX_ALLOCATIONS = 2, 50
MONEY = DecimalField(max_digits=38, decimal_places=4)
# Open items: fulfillment invoices and opening invoices, plus opening credits (negative balance).
DOCUMENT = Q(kind="invoice") | Q(kind="credit", opening__isnull=False)


def with_outstanding(rows, *, as_of=None):
    transactions = ReceivableEntry.objects.filter(journal__status="posted")
    if as_of is None:
        not_reversed = Q(reversal__isnull=True)
    else:
        transactions = transactions.filter(journal__entry_date__lte=as_of)
        not_reversed = ~Exists(transactions.filter(reverses_id=OuterRef("pk")))

    source_effect = Case(
        When(kind__in=CREDIT_GRANTS, then=-settlement_effect()),
        default=settlement_effect(),
        output_field=MONEY,
    )
    return rows.annotate(
        outstanding=Case(
            When(
                Q(kind="invoice", reverses__isnull=True) & not_reversed,
                then=F("amount")
                - settlement_total(transactions, "invoice_id", source_effect)
                - settlement_total(transactions, "target_invoice_id", settlement_effect()),
            ),
            When(
                Q(kind="credit", opening__isnull=False, reverses__isnull=True) & not_reversed,
                then=-F("amount") - settlement_total(transactions, "invoice_id", source_effect),
            ),
            default=None,
            output_field=MONEY,
        )
    )


def posted_documents(rows):
    return with_outstanding(active(rows).filter(DOCUMENT, journal__status="posted"))


def posted_invoices(rows):
    return posted_documents(rows).filter(kind="invoice")


def party_id(row):
    """The customer of a document or settlement, from its fulfillment or its opening data."""
    return row.customer_id or row.fulfillment.order.customer_id


def inherited(document):
    """Origin fields a settlement copies from the document it settles."""
    return {
        "fulfillment_id": document.fulfillment_id,
        "customer_id": document.customer_id,
        "customer_name": document.customer_name,
    }


def check_currency(ledger, company, document):
    if ledger.currency != company.currency or (
        document.fulfillment_id and ledger.currency != document.fulfillment.order.currency
    ):
        raise ValidationError(
            "Customer accounting requires matching company, ledger and order currency."
        )


def credit_targets(invoices, source):
    return (
        invoices.filter(kind="invoice")
        .exclude(pk=source.pk)
        .annotate(party=Coalesce("customer_id", "fulfillment__order__customer_id"))
        .filter(
            party=party_id(source),
            setup_id=source.setup_id,
            journal__ledger_id=source.journal.ledger_id,
        )
    )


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
    reject_used_settlement_accounts(
        company, [accounts["receivable_account"], accounts["revenue_account"]]
    )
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
    line_memos = ()
    income = row.opening.offset_account_id if row.opening_id else setup.revenue_account_id
    if row.kind == ReceivableEntry.Kind.INVOICE:
        signed = [(setup.receivable_account_id, row.amount), (income, -row.amount)]
    elif row.kind == ReceivableEntry.Kind.REFUND:
        cash = row.bank_account_id or setup.bank_account_id
        signed = [(setup.receivable_account_id, row.amount), (cash, -row.amount)]
    elif row.kind == ReceivableEntry.Kind.APPLICATION:
        signed = [
            (setup.receivable_account_id, row.amount),
            (setup.receivable_account_id, -row.amount),
        ]
        line_memos = (row.invoice.reference, row.target_invoice.reference)
    else:
        if row.kind == ReceivableEntry.Kind.CREDIT:
            debit = income
        elif row.kind == ReceivableEntry.Kind.SERVICE_CREDIT:
            debit = row.service_account_id
        else:
            debit = row.bank_account_id or setup.bank_account_id
        signed = [(debit, row.amount), (setup.receivable_account_id, -row.amount)]
    customer_name = row.party_name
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
        line_memos=line_memos,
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
        **({"target_invoice": str(row.target_invoice_id)} if row.target_invoice_id else {}),
    )
    return row


def repeated_entry(rows, client_token, creation_hash):
    if rows.filter(allocation_token=client_token).exists():
        raise LedgerConflict("This submission token was used for an allocated collection.")
    row = rows.filter(client_token=client_token).first()
    if row and row.creation_hash != creation_hash:
        raise LedgerConflict("This submission token was used with different details.")
    return row


def ensure_posting_date(rows, fulfillment, posting_date):
    if (
        posting_date < localdate(fulfillment.created_at, ZoneInfo(fulfillment.company.timezone))
        or rows.filter(
            Q(fulfillment=fulfillment) | Q(target_invoice__fulfillment=fulfillment),
            journal__entry_date__gt=posting_date,
        ).exists()
    ):
        raise LedgerConflict("Customer posting dates cannot move backwards for this fulfillment.")


def ensure_entry_date(rows, entry, posting_date):
    """Posting dates cannot move backwards for the document chain an entry belongs to."""
    if entry.fulfillment_id:
        return ensure_posting_date(rows, entry.fulfillment, posting_date)
    refs = {ref for ref in (entry.pk, entry.invoice_id, entry.target_invoice_id) if ref}
    if rows.filter(
        Q(pk__in=refs) | Q(invoice_id__in=refs) | Q(target_invoice_id__in=refs),
        journal__entry_date__gt=posting_date,
    ).exists():
        raise LedgerConflict("Customer posting dates cannot move backwards for this document.")


def collection_entry(
    actor,
    company,
    ledger,
    setup,
    rows,
    posting_date,
    invoice_id,
    reference,
    amount,
    note,
    *,
    unique_reference=True,
    bank_account_id=None,
):
    """Validate one collection against its open invoice and return the unsaved entry."""
    invoice = get_object_or_404(
        posted_invoices(rows).select_related("fulfillment__order", "fulfillment__company"),
        pk=invoice_id,
    )
    if amount > invoice.outstanding:
        raise LedgerConflict("Collection exceeds the outstanding customer invoice balance.")
    if unique_reference and active(rows).filter(kind="collection", reference=reference).exists():
        raise LedgerConflict("This collection reference has already been recorded.")
    check_currency(ledger, company, invoice)
    ensure_entry_date(rows, invoice, posting_date)
    return ReceivableEntry(
        company=company,
        setup=setup,
        **inherited(invoice),
        invoice=invoice,
        kind=ReceivableEntry.Kind.COLLECTION,
        reference=reference,
        note=note,
        amount=amount,
        bank_account_id=settlement_bank_account(company, setup.bank_account_id, bank_account_id),
        created_by=actor,
    )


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
    bank_account_id=None,
):
    if kind not in GRANTS:
        raise ValidationError("Choose a supported customer transaction.")
    if bank_account_id is not None and kind != ReceivableEntry.Kind.COLLECTION:
        raise ValidationError("Only customer collections take a cash or bank account.")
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
            **({"bank": str(bank_account_id)} if bank_account_id is not None else {}),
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
        row = collection_entry(
            actor,
            company,
            ledger,
            setup,
            rows,
            posting_date,
            source_id,
            reference,
            amount,
            note,
            bank_account_id=bank_account_id,
        )
        row.client_token, row.creation_hash = client_token, creation_hash
        return write_entry(actor, company, ledger, posting_date, row), True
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
def collect_many(
    actor,
    company_id,
    client_token,
    customer_id,
    reference,
    allocations,
    note="",
    bank_account_id=None,
):
    """Record one customer payment split across 2-50 open invoices of one customer."""
    company = lock(actor, company_id, GRANTS["collection"])
    require_permission(actor, company_id, "receivables.read")
    ledger = ledger_for(company)
    note = text(note, 1000, "Note", False)
    reference = text(reference, 100, "Payment reference").upper()
    if (
        not isinstance(allocations, (list, tuple))
        or not MIN_ALLOCATIONS <= len(allocations) <= MAX_ALLOCATIONS
        or not all(isinstance(item, dict) for item in allocations)
    ):
        raise ValidationError(
            f"Allocate the payment across {MIN_ALLOCATIONS} to {MAX_ALLOCATIONS} invoices."
        )
    customer_id = identifier(customer_id)
    if not customer_id:
        raise ValidationError("Choose the paying customer.")
    split = []
    for item in allocations:
        amount = money(item.get("amount"), ledger.decimal_places)
        if not amount:
            raise ValidationError("Every allocation needs a positive amount.")
        invoice_id = identifier(item.get("invoice_id"))
        if not invoice_id:
            raise ValidationError("Choose an invoice for every allocation.")
        split.append((invoice_id, amount))
    if len({invoice_id for invoice_id, _ in split}) != len(split):
        raise ValidationError("Allocate each invoice only once.")
    creation_hash = digest(
        actor,
        {
            "kind": "allocated_collection",
            "customer": customer_id,
            "reference": reference,
            "note": note,
            "allocations": sorted(
                (invoice_id, format(amount, ".4f")) for invoice_id, amount in split
            ),
            **({"bank": str(bank_account_id)} if bank_account_id is not None else {}),
        },
    )
    rows = ReceivableEntry.objects.filter(company=company)
    stored = rows.filter(allocation_token=client_token)
    if stored.exists():
        first = stored.first()
        if first.creation_hash != creation_hash:
            raise LedgerConflict("This submission token was used with different details.")
        order = {invoice_id: index for index, (invoice_id, _) in enumerate(split)}
        return sorted(stored, key=lambda row: order.get(str(row.invoice_id), 0)), False
    if rows.filter(client_token=client_token).exists():
        raise LedgerConflict("This submission token was used with different details.")
    enabled(company)
    setup = ReceivableSetup.objects.filter(company=company).first()
    if not setup:
        raise ValidationError("Configure customer accounting accounts first.")
    if active(rows).filter(kind="collection", reference=reference).exists():
        raise LedgerConflict("This collection reference has already been recorded.")
    posting_date = company_day(company)
    created = []
    for invoice_id, amount in split:
        row = collection_entry(
            actor,
            company,
            ledger,
            setup,
            rows,
            posting_date,
            invoice_id,
            reference,
            amount,
            note,
            unique_reference=False,
            bank_account_id=bank_account_id,
        )
        if str(party_id(row)) != customer_id:
            raise ValidationError("Every invoice must belong to the selected customer.")
        row.client_token = uuid5(client_token, str(invoice_id))
        row.allocation_token = client_token
        row.creation_hash = creation_hash
        created.append(write_entry(actor, company, ledger, posting_date, row))
    return created, True


def dispatch_return_lines(invoice):
    if not invoice.fulfillment_id:
        raise LedgerConflict("An opening invoice has no stock dispatch to return.")
    dispatch = invoice.fulfillment.stock_document
    if not dispatch or dispatch.reversed_at:
        raise LedgerConflict("This invoice has no active stock dispatch to return.")
    return dispatch.entries.select_related("item", "unit", "warehouse")


def return_options(invoice):
    entries = dispatch_return_lines(invoice)
    previous = customer_return_quantities(invoice.fulfillment.stock_document_id)
    return [
        {
            "id": line.pk,
            "item": line.snapshot["item_code"],
            "unit": line.snapshot["unit_code"],
            "quantity": line.quantity,
            "returnable": line.quantity - previous.get(line.pk, Decimal(0)),
        }
        for line in entries
    ]


@transaction.atomic
def post_return(actor, company_id, invoice_id, client_token, lines, note):
    company = lock(actor, company_id, "receivables.return")
    require_permission(actor, company_id, "receivables.read")
    note = text(note, 1000, "Return reason")
    if not isinstance(lines, list) or not 1 <= len(lines) <= 50:
        raise ValidationError("Supply between one and fifty returned lines.")
    quantities = {}
    for line in lines:
        if not isinstance(line, dict) or set(line) != {"dispatch_line_id", "quantity"}:
            raise ValidationError("Select a dispatched line and quantity.")
        line_id = identifier(line["dispatch_line_id"])
        if not line_id or line_id in quantities:
            raise ValidationError("Select distinct dispatched stock lines.")
        quantities[line_id] = decimal_value(line["quantity"], 6, Decimal("1e12"))
    creation_hash = digest(
        actor,
        {
            "credit": str(invoice_id),
            "note": note,
            "quantities": {key: format(qty, ".6f") for key, qty in quantities.items()},
        },
    )
    rows = ReceivableEntry.objects.filter(company=company)
    repeat = repeated_entry(rows, client_token, creation_hash)
    if repeat:
        return repeat, False
    enabled(company)
    invoice = get_object_or_404(
        active(rows)
        .filter(kind="invoice", journal__status="posted")
        .select_related(
            "fulfillment__stock_document", "fulfillment__company", "journal__ledger", "setup"
        ),
        pk=invoice_id,
    )
    selected = list(dispatch_return_lines(invoice).filter(pk__in=quantities))
    if len(selected) != len(quantities):
        raise ValidationError("Select stock lines from the invoiced dispatch.")
    quantities = {line.pk: quantities[str(line.pk)] for line in selected}
    ledger = invoice.journal.ledger
    if company.currency != ledger.currency:
        raise ValidationError("Customer accounting requires matching company and ledger currency.")
    posting_date = company_day(company)
    ensure_posting_date(rows, invoice.fulfillment, posting_date)
    reference = number(company, "CN")
    returned, previous = post_customer_return(
        actor,
        company,
        invoice.fulfillment.stock_document,
        selected,
        quantities,
        f"{invoice.reference} / {reference}",
        note,
        creation_hash,
    )
    prices = {
        line.order_line.item_id: line.order_line.unit_price
        for line in invoice.fulfillment.lines.select_related("order_line")
    }
    precision = ledger.decimal_places
    with localcontext() as context:
        context.prec = 50
        amount = money(
            sum(
                (
                    cumulative_share(
                        rounded(line.quantity * prices[line.item_id], precision),
                        line.quantity,
                        previous.get(line.pk, Decimal(0)),
                        quantities[line.pk],
                        precision,
                    )
                    for line in selected
                ),
                Decimal(0),
            ),
            precision,
        )
    if amount <= 0:
        raise ValidationError("These quantities have no creditable invoice amount.")
    row = ReceivableEntry(
        company=company,
        setup=invoice.setup,
        fulfillment=invoice.fulfillment,
        invoice=invoice,
        stock_return=returned,
        kind="credit",
        reference=reference,
        note=note,
        amount=amount,
        client_token=client_token,
        creation_hash=creation_hash,
        created_by=actor,
    )
    return write_entry(actor, company, ledger, posting_date, row), True


@transaction.atomic
def settle_credit(
    actor,
    company_id,
    kind,
    invoice_id,
    client_token,
    *,
    amount,
    note="",
    reference="",
    target_id=None,
    bank_account_id=None,
):
    if kind not in CREDIT_GRANTS:
        raise ValidationError("Choose a supported customer credit settlement.")
    if bank_account_id is not None and kind != ReceivableEntry.Kind.REFUND:
        raise ValidationError("Only customer refunds take a cash or bank account.")
    company = lock(actor, company_id, CREDIT_GRANTS[kind])
    require_permission(actor, company_id, "receivables.read")
    ledger = ledger_for(company)
    note = text(note, 1000, "Note", False)
    amount = money(amount, ledger.decimal_places)
    if not amount:
        raise ValidationError("Enter a positive amount.")
    reference = text(
        reference, 100, "Refund reference", kind == ReceivableEntry.Kind.REFUND
    ).upper()
    if len(reference) > 100:
        raise ValidationError("Use a refund reference up to 100 characters.")
    if bool(target_id) != (kind == ReceivableEntry.Kind.APPLICATION):
        raise ValidationError("Select another invoice when applying customer credit.")
    creation_hash = digest(
        actor,
        {
            "kind": kind,
            "invoice": str(invoice_id),
            "target": str(target_id) if target_id else None,
            "note": note,
            "amount": format(amount, ".4f"),
            "reference": reference,
            **({"bank": str(bank_account_id)} if bank_account_id is not None else {}),
        },
    )
    rows = ReceivableEntry.objects.filter(company=company)
    repeat = repeated_entry(rows, client_token, creation_hash)
    if repeat:
        return repeat, False
    enabled(company)
    documents = posted_documents(rows).select_related(
        "fulfillment__order", "fulfillment__company", "setup"
    )
    invoice = get_object_or_404(documents, pk=invoice_id)
    if amount > -invoice.outstanding:
        raise LedgerConflict("The amount exceeds the available invoice credit.")
    posting_date = company_day(company)
    ensure_entry_date(rows, invoice, posting_date)
    check_currency(ledger, company, invoice)
    target = None
    if kind == ReceivableEntry.Kind.APPLICATION:
        target = get_object_or_404(credit_targets(documents, invoice), pk=target_id)
        if amount > target.outstanding:
            raise LedgerConflict("Credit exceeds the destination invoice balance.")
        ensure_entry_date(rows, target, posting_date)
        reference = number(company, "CA")
    elif active(rows).filter(kind=kind, reference=reference).exists():
        raise LedgerConflict("This refund reference has already been recorded.")
    row = ReceivableEntry(
        company=company,
        setup=invoice.setup,
        **inherited(invoice),
        invoice=invoice,
        target_invoice=target,
        kind=kind,
        reference=reference,
        note=note,
        amount=amount,
        bank_account_id=(
            settlement_bank_account(company, invoice.setup.bank_account_id, bank_account_id)
            if kind == ReceivableEntry.Kind.REFUND
            else None
        ),
        client_token=client_token,
        creation_hash=creation_hash,
        created_by=actor,
    )
    return write_entry(actor, company, ledger, posting_date, row), True


SERVICE_CREDIT_GRANT = "receivables.service_credit"


def service_credit_account(company, account_id):
    """An active revenue or expense account that is not a payable, receivable or stock control."""
    account = Account.objects.filter(company=company, pk=account_id).first()
    reserved = set()
    if payable := PayableSetup.objects.filter(company=company).first():
        reserved |= {payable.payable_account_id, payable.service_account_id}
        reserved.add(payable.variance_account_id)
    if receivable := ReceivableSetup.objects.filter(company=company).first():
        reserved.add(receivable.receivable_account_id)
    if stock := StockValuationSetup.objects.filter(company=company).first():
        reserved |= {
            stock.inventory_account_id,
            stock.clearing_account_id,
            stock.issue_account_id,
            stock.variance_account_id,
        }
    if (
        not account
        or not account.is_active
        or account.kind not in ("income", "expense")
        or account.pk in reserved
    ):
        raise ValidationError(
            "Select an active revenue or expense account that is not a control account."
        )
    return account


@transaction.atomic
def post_service_credit(actor, company_id, invoice_id, client_token, *, amount, account_id, note):
    """Credit one open invoice without a stock return: debit the chosen account."""
    company = lock(actor, company_id, SERVICE_CREDIT_GRANT)
    require_permission(actor, company_id, "receivables.read")
    ledger = ledger_for(company)
    note = text(note, 1000, "Service credit reason")
    amount = money(amount, ledger.decimal_places)
    if not amount:
        raise ValidationError("Enter a positive amount.")
    creation_hash = digest(
        actor,
        {
            "kind": "service_credit",
            "invoice": str(invoice_id),
            "account": str(account_id),
            "amount": format(amount, ".4f"),
            "note": note,
        },
    )
    rows = ReceivableEntry.objects.filter(company=company)
    repeat = repeated_entry(rows, client_token, creation_hash)
    if repeat:
        return repeat, False
    enabled(company)
    invoice = get_object_or_404(
        posted_invoices(rows).select_related("fulfillment__order", "fulfillment__company", "setup"),
        pk=invoice_id,
    )
    account = service_credit_account(company, account_id)
    if amount > invoice.outstanding:
        raise LedgerConflict("The service credit exceeds the outstanding invoice balance.")
    check_currency(ledger, company, invoice)
    posting_date = company_day(company)
    ensure_entry_date(rows, invoice, posting_date)
    row = ReceivableEntry(
        company=company,
        setup=invoice.setup,
        **inherited(invoice),
        invoice=invoice,
        service_account=account,
        kind=ReceivableEntry.Kind.SERVICE_CREDIT,
        reference=number(company, "CN"),
        note=note,
        amount=amount,
        client_token=client_token,
        creation_hash=creation_hash,
        created_by=actor,
    )
    return write_entry(actor, company, ledger, posting_date, row), True


def check_credit_funding_reversal(rows, invoice_id, amount):
    if active(rows.filter(invoice_id=invoice_id, kind__in=CREDIT_GRANTS)).exists():
        balance = posted_invoices(rows).get(pk=invoice_id).outstanding
        with localcontext() as context:
            context.prec = 48
            if balance + amount > 0:
                raise LedgerConflict(
                    "Reverse the refunds or credit applications funded by this invoice first."
                )


@transaction.atomic
def reverse(actor, company_id, record_id, client_token, note):
    company = lock(actor, company_id, "receivables.reverse")
    require_permission(actor, company_id, "receivables.read")
    rows = ReceivableEntry.objects.filter(company=company).select_related(
        "journal__ledger",
        "setup",
        "fulfillment__order",
        "fulfillment__company",
        "stock_return",
        "target_invoice__fulfillment__company",
    )
    source = get_object_or_404(rows, pk=record_id, reverses__isnull=True, journal__status="posted")
    note = text(note, 1000, "Reversal reason")
    creation_hash = digest(actor, {"reverse": str(record_id), "note": note})
    repeat = repeated_entry(rows, client_token, creation_hash)
    if repeat:
        return repeat, False
    if rows.filter(reverses=source).exists():
        raise LedgerConflict("This customer transaction has already been reversed.")
    if (
        active(source.settlements.all()).exists()
        or active(source.credit_applications.all()).exists()
    ):
        raise LedgerConflict("Reverse active customer transactions before reversing this invoice.")
    if source.kind in ("credit", "collection", "service_credit") and source.invoice_id:
        check_credit_funding_reversal(rows, source.invoice_id, source.amount)
    elif source.kind == ReceivableEntry.Kind.APPLICATION:
        check_credit_funding_reversal(rows, source.target_invoice_id, source.amount)
    if (
        source.kind == ReceivableEntry.Kind.CREDIT
        and not source.opening_id
        and active(rows)
        .filter(
            Q(created_at__gt=source.created_at) | Q(created_at=source.created_at, id__gt=source.id),
            invoice_id=source.invoice_id,
            target_invoice_id=source.target_invoice_id,
            kind="credit",
        )
        .exists()
    ):
        raise LedgerConflict("Reverse newer customer returns for this invoice first.")
    posting_date = company_day(company)
    ensure_entry_date(rows, source, posting_date)
    if source.target_invoice_id:
        ensure_entry_date(rows, source.target_invoice, posting_date)
    row = ReceivableEntry(
        company=company,
        setup=source.setup,
        fulfillment=source.fulfillment,
        opening_id=source.opening_id,
        customer_id=source.customer_id,
        customer_name=source.customer_name,
        document_date=source.document_date,
        invoice_id=source.invoice_id,
        target_invoice_id=source.target_invoice_id,
        stock_return_id=source.stock_return_id,
        bank_account_id=source.bank_account_id,
        service_account_id=source.service_account_id,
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
    write_entry(actor, company, source.journal.ledger, posting_date, row, source)
    if source.stock_return_id:
        reverse_document(
            actor, company.pk, source.stock_return_id, source.stock_return.version, note
        )
    return row, True


def check_fulfillment_reversal(company, fulfillment):
    if active(
        ReceivableEntry.objects.filter(company=company, fulfillment=fulfillment, kind="invoice")
    ).exists():
        raise LedgerConflict(
            "Reverse the active customer invoice before correcting this fulfillment."
        )


def check_stock_return_reversal(company, stock_return):
    if active(ReceivableEntry.objects.filter(company=company, stock_return=stock_return)).exists():
        raise LedgerConflict("Reverse the linked credit note to correct this customer return.")
