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


def unpaid_invoice(line, precision):
    supplier = code(line["supplier_code"])
    reference = payable_reference(line["reference"])
    amount = money(line["amount"], precision)
    if amount <= 0:
        raise ValidationError("Every opening invoice must have a positive unpaid amount.")
    return supplier, reference, day(line["due_date"]), amount


def opening_invoices(invoices, precision):
    if not isinstance(invoices, (list, tuple)) or not 1 <= len(invoices) <= MAX_OPENING_INVOICES:
        raise ValidationError(f"Enter 1–{MAX_OPENING_INVOICES} unpaid supplier invoices.")
    normalized = {}
    for line in invoices:
        supplier, ref, due_date, amount = unpaid_invoice(line, precision)
        if (supplier, ref) in normalized:
            raise ValidationError("Each invoice reference must occur once per supplier.")
        normalized[supplier, ref] = (due_date, amount)
    return normalized


def active_suppliers(company, codes):
    return Partner.objects.filter(company=company, code__in=codes, is_supplier=True, is_active=True)


def preview_opening_invoices(company, rows):
    precision = ledger_for(company).decimal_places
    parsed = []
    issues = []
    for line, data in rows:
        try:
            supplier, reference, due_date, amount = unpaid_invoice(data, precision)
        except ValidationError as error:
            issues.extend({"line": line, "message": message} for message in error.messages)
        else:
            parsed.append((line, supplier, reference, due_date, amount))

    codes = {supplier for _, supplier, _, _, _ in parsed}
    allowed = set(active_suppliers(company, codes).values_list("code", flat=True))
    invoices = []
    seen = set()
    for line, supplier, reference, due_date, amount in parsed:
        if supplier not in allowed:
            issues.append({"line": line, "message": "Use an active supplier in this company."})
        if (supplier, reference) in seen:
            issues.append(
                {"line": line, "message": "This invoice reference repeats for the supplier."}
            )
        seen.add((supplier, reference))
        invoices.append(
            {
                "supplier_code": supplier,
                "reference": reference,
                "due_date": due_date,
                "amount": format(amount, f".{precision}f"),
            }
        )
    return invoices, issues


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
    invoices = opening_invoices(invoices, ledger.decimal_places)
    with localcontext() as context:
        context.prec = 48
        if sum((amount for _, amount in invoices.values()), Decimal(0)) != control_total:
            raise ValidationError("Invoice balances must equal the opening payable control total.")
    creation_hash = digest(
        actor,
        {
            "reference": reference,
            "entry_date": entry_date,
            "offset": str(offset_account_id),
            "total": format(control_total, ".4f"),
            "invoices": sorted(
                (supplier, ref, due_date, format(amount, ".4f"))
                for (supplier, ref), (due_date, amount) in invoices.items()
            ),
        },
    )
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
    codes = {supplier for supplier, _ in invoices}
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
    audit(
        company,
        actor,
        "payables.opening_imported",
        opening,
        invoice_count=len(invoices),
        reference=reference,
        control_total=str(control_total),
        entry_date=str(entry_date),
    )
    return opening, True
