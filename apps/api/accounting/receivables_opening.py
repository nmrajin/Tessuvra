"""Import an independently reconciled opening customer subledger in one transaction."""

from decimal import Decimal, localcontext
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404

from foundation.access import require_permission
from foundation.services import audit
from masters.models import Partner

from .models import Account, JournalLine, ReceivableEntry, ReceivableOpening, ReceivableSetup
from .receivables import write_entry
from .services import (
    LedgerConflict,
    code,
    day,
    digest,
    enabled,
    ledger_for,
    lock,
    money,
    period_for,
    text,
)
from .valuation import company_day

OPENING_GRANT = "receivables.import_opening"
MAX_OPENING_DOCUMENTS = 500
KINDS = ("invoice", "credit")


def opening_block_reason(setup):
    if ReceivableEntry.objects.filter(company_id=setup.company_id).exists():
        return "This company already has customer transactions."
    if JournalLine.objects.filter(
        company_id=setup.company_id,
        account_id=setup.receivable_account_id,
        journal__status="posted",
    ).exists():
        return "The receivable control account already has posted activity."
    return ""


def company_setup(company):
    enabled(company)
    setup = ReceivableSetup.objects.filter(company=company).first()
    if not setup:
        raise ValidationError("Configure customer accounting accounts first.")
    return setup


def receivable_reference(reference):
    return text(reference, 100, "Customer document reference").upper()


def opening_row(line, precision):
    """Normalize one opening row: an invoice with a due date or a dateless credit."""
    kind = str(line.get("kind") or "invoice")
    if kind not in KINDS:
        raise ValidationError("Use the row type invoice or credit.")
    customer = code(line["customer_code"])
    reference = receivable_reference(line["reference"])
    amount = money(line["amount"], precision)
    if amount <= 0:
        raise ValidationError(f"Every opening {kind} must have a positive amount.")
    document_date = line.get("document_date")
    if not document_date:
        raise ValidationError(f"Enter the date of every opening {kind}.")
    document_date = day(document_date)
    due_date = line.get("due_date")
    if kind == "invoice":
        if not due_date:
            raise ValidationError("Enter the due date of every opening invoice.")
        due_date = day(due_date)
    elif due_date:
        raise ValidationError("An opening credit has no due date.")
    return kind, customer, reference, document_date, due_date, amount


def opening_rows(rows, precision):
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_OPENING_DOCUMENTS:
        raise ValidationError(
            f"Enter 1–{MAX_OPENING_DOCUMENTS} opening customer invoices and credits."
        )
    invoices, credits = {}, {}
    for line in rows:
        kind, customer, ref, document_date, due_date, amount = opening_row(line, precision)
        target = invoices if kind == "invoice" else credits
        if ref in target:
            raise ValidationError(f"Each {kind} reference must occur once in the company.")
        target[ref] = (customer, document_date, due_date, amount)
    if not invoices:
        raise ValidationError("Enter at least one unpaid customer invoice.")
    return invoices, credits


def active_customers(company, codes):
    return Partner.objects.filter(company=company, code__in=codes, is_customer=True, is_active=True)


def opening_totals(documents):
    with localcontext() as context:
        context.prec = 48
        return sum((document[3] for document in documents), Decimal(0))


def preview_opening_documents(company, rows):
    precision = ledger_for(company).decimal_places
    today = company_day(company)
    parsed = []
    issues = []
    for line, data in rows:
        try:
            row = opening_row(data, precision)
        except ValidationError as error:
            issues.extend({"line": line, "message": message} for message in error.messages)
        else:
            parsed.append((line, *row))

    codes = {row[2] for row in parsed}
    allowed = set(active_customers(company, codes).values_list("code", flat=True))
    documents = []
    seen = set()
    invoice_total = credit_total = Decimal(0)
    for line, kind, customer, reference, document_date, due_date, amount in parsed:
        if customer not in allowed:
            issues.append({"line": line, "message": "Use an active customer in this company."})
        if document_date > today:
            issues.append({"line": line, "message": "The document date cannot be in the future."})
        if (kind, reference) in seen:
            issues.append({"line": line, "message": f"This {kind} reference repeats."})
        seen.add((kind, reference))
        if kind == "invoice":
            invoice_total += amount
        else:
            credit_total += amount
        documents.append(
            {
                "customer_code": customer,
                "reference": reference,
                "kind": kind,
                "document_date": document_date,
                "due_date": due_date,
                "amount": format(amount, f".{precision}f"),
            }
        )
    if parsed and not issues and invoice_total <= credit_total:
        issues.append(
            {
                "line": 1,
                "message": "The net opening receivable (invoices minus credits) must be positive.",
            }
        )
    totals = {
        key: format(value, f".{precision}f")
        for key, value in (
            ("invoice_total", invoice_total),
            ("credit_total", credit_total),
            ("net_total", invoice_total - credit_total),
        )
    }
    return documents, totals, issues


def batch_hash(actor, reference, entry_date, offset_account_id, control_total, invoices, credits):
    hashed = {
        "reference": reference,
        "entry_date": entry_date,
        "offset": str(offset_account_id),
        "total": format(control_total, ".4f"),
        "invoices": sorted(
            (customer, ref, document_date, due_date, format(amount, ".4f"))
            for ref, (customer, document_date, due_date, amount) in invoices.items()
        ),
    }
    if credits:
        hashed["credits"] = sorted(
            (customer, ref, document_date, format(amount, ".4f"))
            for ref, (customer, document_date, _, amount) in credits.items()
        )
    return digest(actor, hashed)


@transaction.atomic
def import_opening(
    actor,
    company_id,
    *,
    client_token,
    reference,
    entry_date,
    offset_account_id,
    control_total,
    documents,
):
    company = lock(actor, company_id, OPENING_GRANT)
    require_permission(actor, company_id, "receivables.read")
    ledger = ledger_for(company)
    reference = text(reference, 100, "Opening batch reference")
    entry_date = day(entry_date)
    control_total = money(control_total, ledger.decimal_places)
    invoices, credits = opening_rows(documents, ledger.decimal_places)
    if len(invoices) + len(credits) > MAX_OPENING_DOCUMENTS:
        raise ValidationError(
            f"Import at most {MAX_OPENING_DOCUMENTS} opening invoices and credits together."
        )
    invoice_total = opening_totals(invoices.values())
    credit_total = opening_totals(credits.values())
    net = invoice_total - credit_total
    if net <= 0:
        raise ValidationError(
            "The net opening receivable (invoices minus credits) must be positive."
        )
    if net != control_total:
        raise ValidationError(
            "Invoices minus credits must equal the opening receivable control total."
        )
    creation_hash = batch_hash(
        actor, reference, entry_date, offset_account_id, control_total, invoices, credits
    )
    existing = ReceivableOpening.objects.filter(company=company).first()
    if existing:
        if existing.client_token == client_token and existing.creation_hash == creation_hash:
            return existing, False
        raise LedgerConflict("This company already has an opening customer balance batch.")
    setup = company_setup(company)
    if issue := opening_block_reason(setup):
        raise LedgerConflict(issue)
    if entry_date > company_day(company):
        raise ValidationError("The opening date must be today or earlier.")
    if ledger.currency != company.currency:
        raise ValidationError(
            "Customer accounting requires a matching company and ledger currency."
        )
    period_for(company, entry_date)
    offset = get_object_or_404(
        Account.objects,
        company=company,
        pk=offset_account_id,
        kind="equity",
        is_active=True,
    )
    for ref, (_, document_date, _, _) in (*invoices.items(), *credits.items()):
        if document_date > entry_date:
            raise ValidationError(f"The date of {ref} cannot be after the opening date.")
    codes = {customer for customer, *_ in (*invoices.values(), *credits.values())}
    customers = {customer.code: customer for customer in active_customers(company, codes)}
    if missing := sorted(codes - customers.keys()):
        raise ValidationError(f"Use active company customer codes. Check {', '.join(missing[:5])}.")
    opening = ReceivableOpening.objects.create(
        company=company,
        setup=setup,
        offset_account=offset,
        entry_date=entry_date,
        reference=reference,
        control_total=control_total,
        invoice_count=len(invoices),
        credit_count=len(credits),
        client_token=client_token,
        creation_hash=creation_hash,
        created_by=actor,
    )
    for kind, rows, label in (
        ("invoice", invoices, "Opening balance"),
        ("credit", credits, "Opening customer credit"),
    ):
        for ref, (customer_code, document_date, due_date, amount) in sorted(rows.items()):
            customer = customers[customer_code]
            row = ReceivableEntry(
                company=company,
                setup=setup,
                opening=opening,
                customer=customer,
                customer_name=customer.name,
                document_date=document_date,
                kind=kind,
                reference=ref,
                note=f"{label} · {reference}",
                due_date=due_date,
                amount=amount,
                client_token=uuid4(),
                creation_hash=creation_hash,
                created_by=actor,
            )
            write_entry(actor, company, ledger, entry_date, row)
    audit(
        company,
        actor,
        "receivables.opening_imported",
        opening,
        invoice_count=len(invoices),
        credit_count=len(credits),
        invoice_total=str(invoice_total),
        credit_total=str(credit_total),
        reference=reference,
        control_total=str(control_total),
        entry_date=str(entry_date),
    )
    return opening, True
