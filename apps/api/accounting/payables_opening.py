"""Import an independently reconciled opening supplier subledger in one transaction."""

from decimal import Decimal, localcontext
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404

from foundation.access import require_permission
from foundation.services import audit
from masters.models import Partner

from .models import Account, JournalLine, PayableEntry, PayableOpening
from .payables import company_setup, payable_reference, write_entry
from .services import LedgerConflict, code, day, digest, ledger_for, lock, money, period_for, text
from .valuation import company_day

OPENING_GRANT = "payables.opening"
MAX_OPENING_INVOICES = 500


def opening_block_reason(setup):
    if PayableEntry.objects.filter(company_id=setup.company_id).exists():
        return "This company already has supplier transactions."
    if JournalLine.objects.filter(
        company_id=setup.company_id, account_id=setup.payable_account_id, journal__status="posted"
    ).exists():
        return "The payable control account already has posted activity."
    return ""


KINDS = ("invoice", "credit")


def opening_row(line, precision):
    """Normalize one opening row: an unpaid invoice with a due date or a dateless credit."""
    kind = str(line.get("kind") or "invoice")
    if kind not in KINDS:
        raise ValidationError("Use the row type invoice or credit.")
    supplier = code(line["supplier_code"])
    reference = payable_reference(line["reference"])
    amount = money(line["amount"], precision)
    if amount <= 0:
        raise ValidationError(f"Every opening {kind} must have a positive amount.")
    due_date = line.get("due_date")
    if kind == "invoice":
        if not due_date:
            raise ValidationError("Enter the due date of every opening invoice.")
        due_date = day(due_date)
    elif due_date:
        raise ValidationError("An opening credit has no due date.")
    return kind, supplier, reference, due_date, amount


def opening_rows(rows, precision):
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_OPENING_INVOICES:
        raise ValidationError(
            f"Enter 1–{MAX_OPENING_INVOICES} opening supplier invoices and credits."
        )
    invoices, credits = {}, {}
    for line in rows:
        kind, supplier, ref, due_date, amount = opening_row(line, precision)
        target = invoices if kind == "invoice" else credits
        if (supplier, ref) in target:
            raise ValidationError(f"Each {kind} reference must occur once per supplier.")
        target[supplier, ref] = (due_date, amount)
    if not invoices:
        raise ValidationError("Enter at least one unpaid supplier invoice.")
    return invoices, credits


def active_suppliers(company, codes):
    return Partner.objects.filter(company=company, code__in=codes, is_supplier=True, is_active=True)


def opening_totals(precision, invoices, credits):
    with localcontext() as context:
        context.prec = 48
        invoice_total = sum((amount for _, amount in invoices), Decimal(0))
        credit_total = sum((amount for _, amount in credits), Decimal(0))
    return invoice_total, credit_total, invoice_total - credit_total


def preview_opening_invoices(company, rows):
    precision = ledger_for(company).decimal_places
    parsed = []
    issues = []
    for line, data in rows:
        try:
            kind, supplier, reference, due_date, amount = opening_row(data, precision)
        except ValidationError as error:
            issues.extend({"line": line, "message": message} for message in error.messages)
        else:
            parsed.append((line, kind, supplier, reference, due_date, amount))

    codes = {row[2] for row in parsed}
    allowed = set(active_suppliers(company, codes).values_list("code", flat=True))
    invoices = []
    seen = set()
    invoice_total = credit_total = Decimal(0)
    for line, kind, supplier, reference, due_date, amount in parsed:
        if supplier not in allowed:
            issues.append({"line": line, "message": "Use an active supplier in this company."})
        if (kind, supplier, reference) in seen:
            issues.append(
                {"line": line, "message": f"This {kind} reference repeats for the supplier."}
            )
        seen.add((kind, supplier, reference))
        if kind == "invoice":
            invoice_total += amount
        else:
            credit_total += amount
        invoices.append(
            {
                "supplier_code": supplier,
                "reference": reference,
                "kind": kind,
                "due_date": due_date,
                "amount": format(amount, f".{precision}f"),
            }
        )
    if parsed and not issues and invoice_total <= credit_total:
        issues.append(
            {
                "line": 1,
                "message": "The net opening payable (invoices minus credits) must be positive.",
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
    return invoices, totals, issues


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
    invoices,
):
    company = lock(actor, company_id, OPENING_GRANT)
    require_permission(actor, company_id, "payables.read")
    ledger = ledger_for(company)
    reference = text(reference, 100, "Opening batch reference")
    entry_date = day(entry_date)
    control_total = money(control_total, ledger.decimal_places)
    invoices, credits = opening_rows(invoices, ledger.decimal_places)
    if len(invoices) + len(credits) > MAX_OPENING_INVOICES:
        raise ValidationError(
            f"Import at most {MAX_OPENING_INVOICES} opening invoices and credits together."
        )
    invoice_total, credit_total, net = opening_totals(
        ledger.decimal_places, invoices.values(), credits.values()
    )
    if net <= 0:
        raise ValidationError("The net opening payable (invoices minus credits) must be positive.")
    if net != control_total:
        raise ValidationError(
            "Invoices minus credits must equal the opening payable control total."
        )
    hashed = {
        "reference": reference,
        "entry_date": entry_date,
        "offset": str(offset_account_id),
        "total": format(control_total, ".4f"),
        "invoices": sorted(
            (supplier, ref, due_date, format(amount, ".4f"))
            for (supplier, ref), (due_date, amount) in invoices.items()
        ),
    }
    if credits:
        hashed["credits"] = sorted(
            (supplier, ref, format(amount, ".4f"))
            for (supplier, ref), (_, amount) in credits.items()
        )
    creation_hash = digest(actor, hashed)
    existing = PayableOpening.objects.filter(company=company).first()
    if existing:
        if existing.client_token == client_token and existing.creation_hash == creation_hash:
            return existing, False
        raise LedgerConflict("This company already has an opening supplier balance batch.")
    setup = company_setup(company)
    if issue := opening_block_reason(setup):
        raise LedgerConflict(issue)
    if entry_date > company_day(company):
        raise ValidationError("The opening date must be today or earlier.")
    if ledger.currency != company.currency:
        raise ValidationError(
            "Supplier accounting requires a matching company and ledger currency."
        )
    period_for(company, entry_date)
    offset = get_object_or_404(
        Account.objects,
        company=company,
        pk=offset_account_id,
        kind="equity",
        is_active=True,
    )
    codes = {supplier for supplier, _ in (*invoices, *credits)}
    suppliers = {supplier.code: supplier for supplier in active_suppliers(company, codes)}
    if missing := sorted(codes - suppliers.keys()):
        raise ValidationError(f"Use active company supplier codes. Check {', '.join(missing[:5])}.")
    opening = PayableOpening.objects.create(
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
    for (supplier_code, bill_ref), (due_date, amount) in sorted(invoices.items()):
        supplier = suppliers[supplier_code]
        row = PayableEntry(
            company=company,
            setup=setup,
            opening=opening,
            supplier=supplier,
            supplier_name=supplier.name,
            kind="bill",
            reference=bill_ref,
            note=f"Opening balance · {reference}",
            due_date=due_date,
            amount=amount,
            client_token=uuid4(),
            creation_hash=creation_hash,
            created_by=actor,
        )
        write_entry(actor, company, ledger, entry_date, row)
    for (supplier_code, credit_ref), (_, amount) in sorted(credits.items()):
        supplier = suppliers[supplier_code]
        row = PayableEntry(
            company=company,
            setup=setup,
            opening=opening,
            supplier=supplier,
            supplier_name=supplier.name,
            kind="credit",
            reference=credit_ref,
            note=f"Opening supplier credit · {reference}",
            amount=amount,
            client_token=uuid4(),
            creation_hash=creation_hash,
            created_by=actor,
        )
        write_entry(actor, company, ledger, entry_date, row)
    audit(
        company,
        actor,
        "payables.opening_imported",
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
