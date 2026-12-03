"""Supplier settlement commands. All posting shares the ledger company lock."""

from decimal import Decimal, localcontext
from uuid import UUID, uuid5

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import (
    Case,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    Sum,
    When,
)
from django.http import Http404
from django.shortcuts import get_object_or_404

from foundation.access import require_permission
from foundation.services import audit
from masters.models import Partner
from purchasing.models import GoodsReceipt, ReceiptLine, StockDocument

from .models import (
    Account,
    PayableEntry,
    PayableMatch,
    PayableSetup,
    ReceivableSetup,
    StockPosting,
    StockValuationSetup,
    StockValue,
)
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
    "payable_account": "liability",
    "service_account": "expense",
    "variance_account": "expense",
    "bank_account": "asset",
}
MIN_ALLOCATIONS, MAX_ALLOCATIONS = 2, 50
GRANTS = {"bill": "payables.post", "credit": "payables.post", "payment": "payables.pay"}
CREDIT_GRANTS = {"refund": "payables.refund", "apply_credit": "payables.apply_credit"}
BALANCE = DecimalField(max_digits=38, decimal_places=4)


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
    if ReceivableSetup.objects.filter(
        company=company, receivable_account=accounts["bank_account"]
    ).exists():
        raise ValidationError("Use separate accounts for receivables and supplier settlement cash.")
    existing = PayableSetup.objects.filter(company=company).first()
    if existing:
        if any(getattr(existing, f"{key}_id") != account.pk for key, account in accounts.items()):
            raise LedgerConflict("Supplier accounting mappings are fixed after setup.")
        return existing, False
    reject_used_settlement_accounts(
        company, [account for key, account in accounts.items() if key != "bank_account"]
    )
    setup = PayableSetup.objects.create(company=company, created_by=actor, **accounts)
    audit(
        company,
        actor,
        "payables.configured",
        setup,
        **{key: str(row.pk) for key, row in accounts.items()},
    )
    return setup, True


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


def posted_entries(company_id):
    return PayableEntry.objects.filter(company_id=company_id, journal__status="posted")


def active_bills(company_id):
    return active(posted_entries(company_id).filter(kind="bill"))


def bill_balance(entries):
    effect = settlement_effect()
    source_effect = Case(
        When(kind__in=CREDIT_GRANTS, then=-effect),
        default=effect,
        output_field=BALANCE,
    )
    return ExpressionWrapper(
        F("amount")
        - settlement_total(entries, "bill_id", source_effect)
        - settlement_total(entries, "target_bill_id", effect),
        output_field=BALANCE,
    )


def bills_with_balance(company_id):
    return active_bills(company_id).annotate(outstanding=bill_balance(posted_entries(company_id)))


def credit_balance(entries):
    """Negative unapplied balance of an opening credit, matching a bill carrying credit."""
    return ExpressionWrapper(
        settlement_total(entries, "bill_id", settlement_effect()) - F("amount"),
        output_field=BALANCE,
    )


def opening_credits(company_id):
    rows = posted_entries(company_id)
    return active(rows.filter(kind="credit", opening__isnull=False)).annotate(
        outstanding=credit_balance(rows)
    )


def credit_source(company_id, pk, **filters):
    """A bill carrying available credit or an opening credit, with its signed balance."""
    for rows in (bills_with_balance(company_id), opening_credits(company_id)):
        row = rows.select_related("receipt__order").filter(pk=pk, **filters).first()
        if row:
            return row
    raise Http404


def credit_targets(company_id, bill):
    return (
        bills_with_balance(company_id)
        .exclude(pk=bill.pk)
        .filter(
            supplier_id=bill.supplier_id,
            setup_id=bill.setup_id,
            journal__ledger_id=bill.journal.ledger_id,
        )
    )


def receipt_bills(company_id, receipt_id):
    return (
        active_bills(company_id)
        .filter(
            Q(receipt_id=receipt_id, has_matches=False)
            | Q(matches__receipt_line__receipt_id=receipt_id)
        )
        .distinct()
    )


def bill_receipt_ids(bill):
    if bill.has_matches:
        return set(bill.matches.values_list("receipt_line__receipt_id", flat=True))
    return {bill.receipt_id} if bill.receipt_id else set()


def matched_quantities(company_id, line_ids):
    rows = PayableMatch.objects.filter(
        company_id=company_id, receipt_line_id__in=line_ids, bill__in=active_bills(company_id)
    )
    return dict(
        rows.order_by()
        .values("receipt_line_id")
        .annotate(total=Sum("quantity"))
        .values_list("receipt_line_id", "total")
    )


def return_bill(company_id, receipt):
    bills = list(receipt_bills(company_id, receipt.pk)[:2])
    if not bills:
        return None
    if len(bills) == 1:
        bill = bills[0]
        if not bill.has_matches:
            return bill
        expected = dict(receipt.lines.order_by().values_list("pk", "quantity"))
        matched = dict(
            bill.matches.filter(receipt_line__receipt=receipt).values_list(
                "receipt_line_id", "quantity"
            )
        )
        if matched == expected:
            return bill
    raise LedgerConflict(
        "Resolve split or partial bills for this receipt before recording a supplier return."
    )


def receipt_dates(rows, receipt_ids, posting_date):
    return rows.filter(
        Q(receipt_id__in=receipt_ids)
        | Q(matches__receipt_line__receipt_id__in=receipt_ids)
        | Q(bill__matches__receipt_line__receipt_id__in=receipt_ids)
        | Q(target_bill__receipt_id__in=receipt_ids)
        | Q(target_bill__matches__receipt_line__receipt_id__in=receipt_ids)
        | Q(reverses__matches__receipt_line__receipt_id__in=receipt_ids),
        journal__entry_date__gt=posting_date,
    )


def check_bill_dates(rows, bill_ids, posting_date):
    if rows.filter(
        Q(pk__in=bill_ids)
        | Q(bill_id__in=bill_ids)
        | Q(target_bill_id__in=bill_ids)
        | Q(reverses_id__in=bill_ids),
        journal__entry_date__gt=posting_date,
        journal__status="posted",
    ).exists():
        raise LedgerConflict("Supplier posting dates cannot move backwards for these bills.")


def payable_reference(reference):
    reference = text(reference, 100, "Supplier document or payment reference").upper()
    if len(reference) > 100:
        raise ValidationError("Use a supplier reference up to 100 characters.")
    return reference


def repeated_entry(rows, client_token, creation_hash):
    if rows.filter(allocation_token=client_token).exists():
        raise LedgerConflict("This submission token was used for an allocated payment.")
    row = rows.filter(client_token=client_token).first()
    if row and row.creation_hash != creation_hash:
        raise LedgerConflict("This submission token was used with different details.")
    return row


def company_setup(company):
    enabled(company)
    setup = PayableSetup.objects.filter(company=company).first()
    if not setup:
        raise ValidationError("Configure supplier accounting accounts first.")
    return setup


def pending_returns(bill):
    credited = (
        active(posted_entries(bill.company_id))
        .filter(bill=bill, kind="credit")
        .values("stock_return_id")
    )
    return StockDocument.objects.filter(
        company_id=bill.company_id,
        receipt_id__in=bill_receipt_ids(bill),
        kind="supplier_return",
        reversed_at__isnull=True,
    ).exclude(pk__in=credited)


def journal_lines(row, clearing):
    if row.kind == "bill":
        if row.expense_account_id:
            return [
                (row.expense_account_id, row.amount),
                (row.setup.payable_account_id, -row.amount),
            ]
        if row.opening_id:
            return [
                (row.opening.offset_account_id, row.amount),
                (row.setup.payable_account_id, -row.amount),
            ]
        return [
            (row.setup.payable_account_id, -row.amount),
            (clearing, row.accrual),
            (row.setup.service_account_id, row.service_cost),
            (row.setup.variance_account_id, row.amount - row.accrual - row.service_cost),
        ]
    if row.kind == "credit":
        if row.opening_id:
            return [
                (row.setup.payable_account_id, row.amount),
                (row.opening.offset_account_id, -row.amount),
            ]
        return [
            (row.setup.payable_account_id, row.amount),
            (clearing, -row.accrual),
            (row.setup.variance_account_id, row.accrual - row.amount),
        ]
    if row.kind == "refund":
        return [
            (row.bank_account_id or row.setup.bank_account_id, row.amount),
            (row.setup.payable_account_id, -row.amount),
        ]
    if row.kind == "apply_credit":
        return [
            (row.setup.payable_account_id, row.amount),
            (row.setup.payable_account_id, -row.amount),
        ]
    if row.kind == "service_credit":
        return [
            (row.setup.payable_account_id, row.amount),
            (row.service_account_id, -row.amount),
        ]
    return [
        (row.setup.payable_account_id, row.amount),
        (row.bank_account_id or row.setup.bank_account_id, -row.amount),
    ]


def write_entry(actor, company, ledger, posting_date, row, clearing=None, source=None, matches=()):
    def attach_matches():
        for match in matches:
            match.bill = row
        PayableMatch.objects.bulk_create(matches)

    journal = write_journal(
        actor,
        company,
        ledger,
        posting_date,
        row,
        origin="payable",
        description=f"{row.get_kind_display()} · {row.supplier_name}",
        signed=journal_lines(row, clearing) if source is None else (),
        source=source,
        line_memos=(
            (f"Apply to bill {row.target_bill.reference}", f"Credit from bill {row.bill.reference}")
            if row.kind == "apply_credit" and source is None
            else ()
        ),
        attach_sources=attach_matches if matches else None,
    )
    audit(
        company,
        actor,
        "payables.reversed" if source else "payables.posted",
        row,
        kind=row.kind,
        journal=str(journal.pk),
        amount=str(row.amount),
        reference=row.reference,
        **(
            {"bill": str(row.bill_id), "target_bill": str(row.target_bill_id)}
            if row.target_bill_id
            else {}
        ),
    )
    return row


def payment_entry(
    company,
    ledger,
    setup,
    rows,
    posting_date,
    bill_id,
    reference,
    amount,
    note,
    actor,
    *,
    unique_reference=True,
    bank_account_id=None,
):
    """Validate one payment against its open supplier bill and return the unsaved entry."""
    bill = get_object_or_404(bills_with_balance(company.pk), pk=bill_id)
    if amount > bill.outstanding:
        raise LedgerConflict("Payment exceeds the outstanding supplier bill balance.")
    if pending_returns(bill).exists():
        raise LedgerConflict("Record the credit notes for active supplier returns before paying.")
    receipt = bill.receipt
    if company.currency != ledger.currency or (
        receipt and ledger.currency != receipt.order.currency
    ):
        raise ValidationError("Supplier accounting requires a matching order and ledger currency.")
    check_bill_dates(rows, [bill.pk], posting_date)
    if receipt_dates(rows, bill_receipt_ids(bill), posting_date).exists():
        raise LedgerConflict("Supplier posting dates cannot move backwards for this receipt.")
    supplier_id = receipt.order.supplier_id if receipt else bill.supplier_id
    supplier_name = receipt.order.supplier_snapshot["name"] if receipt else bill.supplier_name
    if (
        unique_reference
        and active(rows)
        .filter(supplier_id=supplier_id, kind="payment", reference=reference)
        .exists()
    ):
        raise LedgerConflict("This supplier reference has already been recorded.")
    return PayableEntry(
        company=company,
        setup=setup,
        supplier_id=supplier_id,
        supplier_name=supplier_name,
        receipt=receipt,
        bill=bill,
        kind="payment",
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
    reference,
    amount,
    note="",
    due_date=None,
    bank_account_id=None,
):
    if kind not in GRANTS:
        raise ValidationError("Choose a supported supplier transaction.")
    if bank_account_id is not None and kind != "payment":
        raise ValidationError("Only supplier payments take a cash or bank account.")
    company = lock(actor, company_id, GRANTS[kind])
    require_permission(actor, company_id, "payables.read")
    ledger = ledger_for(company)
    reference = payable_reference(reference)
    note = text(note, 1000, "Note", False)
    amount = money(amount, ledger.decimal_places)
    if not amount:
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
            **({"bank": str(bank_account_id)} if bank_account_id is not None else {}),
        },
    )
    rows = PayableEntry.objects.filter(company=company)
    repeated = repeated_entry(rows, client_token, creation_hash)
    if repeated:
        return repeated, False
    setup = company_setup(company)
    posting_date = company_day(company)
    if kind == "payment":
        with localcontext() as context:
            context.prec = 48
            row = payment_entry(
                company,
                ledger,
                setup,
                rows,
                posting_date,
                source_id,
                reference,
                amount,
                note,
                actor,
                bank_account_id=bank_account_id,
            )
        row.client_token, row.creation_hash = client_token, creation_hash
        return write_entry(actor, company, ledger, posting_date, row), True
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
            if receipt.reversed_at or receipt_bills(company_id, receipt.pk).exists():
                raise LedgerConflict("Select an active receipt without a supplier bill.")
            accrual, service, clearing, _ = source_cost(ledger, receipt)
        else:
            if due_date:
                raise ValidationError("Only supplier bills have a due date.")
            stock_return = get_object_or_404(
                StockDocument.objects, company=company, pk=source_id, kind="supplier_return"
            )
            if stock_return.reversed_at or active(rows).filter(stock_return=stock_return).exists():
                raise LedgerConflict("Select an active supplier return without a credit note.")
            source_bill = return_bill(company_id, stock_return.receipt)
            if not source_bill:
                raise LedgerConflict("Post the supplier bill before recording its credit note.")
            stock = get_object_or_404(
                StockPosting.objects.select_related("setup"),
                document=stock_return,
                is_reversal=False,
                finalized=True,
            )
            accrual, clearing = -stock.clearing_delta, stock.setup.clearing_account_id
            receipt = stock_return.receipt
        if company.currency != ledger.currency or (
            receipt and ledger.currency != receipt.order.currency
        ):
            raise ValidationError(
                "Supplier accounting requires a matching order and ledger currency."
            )
        if clearing == setup.payable_account_id:
            raise ValidationError(
                "Use separate accounts for supplier payables and receipt accrual."
            )
        touched = bill_receipt_ids(source_bill) if source_bill else {receipt.pk}
        if source_bill:
            check_bill_dates(rows, [source_bill.pk], posting_date)
        if receipt_dates(rows, touched, posting_date).exists():
            raise LedgerConflict("Supplier posting dates cannot move backwards for this receipt.")
        supplier_id = receipt.order.supplier_id if receipt else source_bill.supplier_id
        supplier_name = (
            receipt.order.supplier_snapshot["name"] if receipt else source_bill.supplier_name
        )
        if active(rows).filter(supplier_id=supplier_id, kind=kind, reference=reference).exists():
            raise LedgerConflict("This supplier reference has already been recorded.")
        row = PayableEntry(
            company=company,
            setup=setup,
            supplier_id=supplier_id,
            supplier_name=supplier_name,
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
def pay_many(
    actor,
    company_id,
    client_token,
    supplier_id,
    reference,
    allocations,
    note="",
    bank_account_id=None,
):
    """Record one supplier payment split across 2-50 open bills of one supplier."""
    from purchasing.inventory import identifier

    company = lock(actor, company_id, GRANTS["payment"])
    require_permission(actor, company_id, "payables.read")
    ledger = ledger_for(company)
    note = text(note, 1000, "Note", False)
    reference = payable_reference(reference)
    if (
        not isinstance(allocations, (list, tuple))
        or not MIN_ALLOCATIONS <= len(allocations) <= MAX_ALLOCATIONS
        or not all(isinstance(item, dict) for item in allocations)
    ):
        raise ValidationError(
            f"Allocate the payment across {MIN_ALLOCATIONS} to {MAX_ALLOCATIONS} bills."
        )
    supplier_id = identifier(supplier_id)
    if not supplier_id:
        raise ValidationError("Choose the supplier being paid.")
    split = []
    for item in allocations:
        amount = money(item.get("amount"), ledger.decimal_places)
        if not amount:
            raise ValidationError("Every allocation needs a positive amount.")
        bill_id = identifier(item.get("bill_id"))
        if not bill_id:
            raise ValidationError("Choose a bill for every allocation.")
        split.append((bill_id, amount))
    if len({bill_id for bill_id, _ in split}) != len(split):
        raise ValidationError("Allocate each bill only once.")
    creation_hash = digest(
        actor,
        {
            "kind": "allocated_payment",
            "supplier": supplier_id,
            "reference": reference,
            "note": note,
            "allocations": sorted((bill_id, format(amount, ".4f")) for bill_id, amount in split),
            **({"bank": str(bank_account_id)} if bank_account_id is not None else {}),
        },
    )
    rows = PayableEntry.objects.filter(company=company)
    stored = rows.filter(allocation_token=client_token)
    if stored.exists():
        if stored.first().creation_hash != creation_hash:
            raise LedgerConflict("This submission token was used with different details.")
        order = {bill_id: index for index, (bill_id, _) in enumerate(split)}
        return sorted(stored, key=lambda row: order.get(str(row.bill_id), 0)), False
    if rows.filter(client_token=client_token).exists():
        raise LedgerConflict("This submission token was used with different details.")
    setup = company_setup(company)
    if active(rows).filter(supplier_id=supplier_id, kind="payment", reference=reference).exists():
        raise LedgerConflict("This supplier reference has already been recorded.")
    posting_date = company_day(company)
    created = []
    with localcontext() as context:
        context.prec = 48
        for bill_id, amount in split:
            row = payment_entry(
                company,
                ledger,
                setup,
                rows,
                posting_date,
                bill_id,
                reference,
                amount,
                note,
                actor,
                unique_reference=False,
                bank_account_id=bank_account_id,
            )
            if str(row.supplier_id) != supplier_id:
                raise ValidationError("Every bill must belong to the selected supplier.")
            row.client_token = uuid5(client_token, str(bill_id))
            row.allocation_token = client_token
            row.creation_hash = creation_hash
            created.append(write_entry(actor, company, ledger, posting_date, row))
    return created, True


UNMATCHED_GRANT = "payables.post_unmatched"


def reserved_accounts(company, setup):
    """Accounts mapped as control, cash, stock or receivable roles never take a direct bill."""
    reserved = {setup.payable_account_id, setup.bank_account_id}
    stock = StockValuationSetup.objects.filter(company=company).first()
    if stock:
        reserved |= {
            stock.inventory_account_id,
            stock.clearing_account_id,
            stock.issue_account_id,
            stock.variance_account_id,
        }
    receivable = ReceivableSetup.objects.filter(company=company).first()
    if receivable:
        reserved |= {
            receivable.receivable_account_id,
            receivable.revenue_account_id,
            receivable.bank_account_id,
        }
    return reserved


@transaction.atomic
def post_unmatched_bill(
    actor,
    company_id,
    client_token,
    supplier_id,
    reference,
    amount,
    due_date,
    expense_account_id,
    note="",
):
    """Bill a supplier without a receipt: debit an expense account, credit payable control."""
    company = lock(actor, company_id, UNMATCHED_GRANT)
    require_permission(actor, company_id, "payables.read")
    ledger = ledger_for(company)
    reference = payable_reference(reference)
    amount = money(amount, ledger.decimal_places)
    if not amount:
        raise ValidationError("Enter a positive amount.")
    due_date, note = day(due_date), text(note, 1000, "Note", False)
    creation_hash = digest(
        actor,
        {
            "kind": "unmatched_bill",
            "supplier": str(supplier_id),
            "reference": reference,
            "amount": format(amount, ".4f"),
            "due": due_date,
            "expense": str(expense_account_id),
            "note": note,
        },
    )
    rows = PayableEntry.objects.filter(company=company)
    if repeat := repeated_entry(rows, client_token, creation_hash):
        return repeat, False
    setup = company_setup(company)
    if company.currency != ledger.currency:
        raise ValidationError("Supplier accounting requires a matching ledger currency.")
    supplier = Partner.objects.filter(
        company=company, pk=supplier_id, is_supplier=True, is_active=True
    ).first()
    if not supplier:
        raise ValidationError("Select an active supplier in this company.")
    account = Account.objects.filter(company=company, pk=expense_account_id).first()
    if (
        not account
        or not account.is_active
        or account.kind != "expense"
        or account.pk in reserved_accounts(company, setup)
    ):
        raise ValidationError("Select an active expense account that is not a control account.")
    if active(rows).filter(supplier_id=supplier.pk, kind="bill", reference=reference).exists():
        raise LedgerConflict("This supplier reference has already been recorded.")
    bill = PayableEntry(
        company=company,
        setup=setup,
        supplier=supplier,
        supplier_name=supplier.name,
        expense_account=account,
        kind="bill",
        reference=reference,
        note=note,
        amount=amount,
        due_date=due_date,
        client_token=client_token,
        creation_hash=creation_hash,
        created_by=actor,
    )
    return write_entry(actor, company, ledger, company_day(company), bill), True


def matched_lines(company, ledger, selected):
    lines = list(
        ReceiptLine.objects.filter(company=company, pk__in=selected)
        .select_related("receipt__order", "item", "unit", "order_line")
        .order_by("receipt_id", "order_line__position")
    )
    if len(lines) != len(selected):
        raise ValidationError("Select receipt lines from this company.")
    receipts = {line.receipt_id: line.receipt for line in lines}
    anchor = lines[0].receipt
    supplier = anchor.order.supplier_id
    if (
        any(
            receipt.reversed_at
            or receipt.order.supplier_id != supplier
            or receipt.order.currency != ledger.currency
            for receipt in receipts.values()
        )
        or company.currency != ledger.currency
    ):
        raise ValidationError(
            "Use active receipts for one supplier in the company ledger currency."
        )
    if active_bills(company.pk).filter(receipt_id__in=receipts, has_matches=False).exists():
        raise LedgerConflict("A selected receipt already has a full supplier bill.")
    if StockDocument.objects.filter(
        company=company, receipt_id__in=receipts, kind="supplier_return", reversed_at__isnull=True
    ).exists():
        raise LedgerConflict("Use the whole-receipt workflow for a receipt with an active return.")

    already = matched_quantities(company.pk, [line.pk for line in lines])
    costs = {
        line_id: (cost, clearing)
        for line_id, cost, clearing in StockValue.objects.filter(
            company=company,
            movement__receipt_line_id__in=selected,
            movement__kind="receipt",
            posting__finalized=True,
        ).values_list(
            "movement__receipt_line_id", "value_delta", "posting__setup__clearing_account_id"
        )
    }
    matches = []
    clearing_account = None
    for line in lines:
        quantity = selected[line.pk]
        previous = already.get(line.pk, Decimal(0))
        if quantity != quantity.quantize(Decimal(1).scaleb(-line.unit.decimal_places)):
            raise ValidationError("A matched quantity exceeds the item's unit precision.")
        if previous + quantity > line.quantity:
            raise LedgerConflict("A matched quantity exceeds the unbilled receipt quantity.")
        decimals = ledger.decimal_places
        if line.item.kind == "stock":
            if line.pk not in costs:
                raise LedgerConflict("Stock lines require a finalized receipt valuation.")
            total, clearing_account = costs[line.pk]
        else:
            total = rounded(line.quantity * line.order_line.unit_price, decimals)
        allocated = cumulative_share(total, line.quantity, previous, quantity, decimals)
        matches.append(
            PayableMatch(
                company=company,
                receipt_line=line,
                quantity=quantity,
                accrual=allocated if line.item.kind == "stock" else Decimal(0),
                service_cost=allocated if line.item.kind == "service" else Decimal(0),
            )
        )
    return anchor, set(receipts), clearing_account, matches


@transaction.atomic
def post_matched_bill(actor, company_id, client_token, reference, amount, due_date, lines, note=""):
    from purchasing.fulfillment import decimal_value

    company = lock(actor, company_id, "payables.post")
    require_permission(actor, company_id, "payables.read")
    ledger = ledger_for(company)
    reference, amount = payable_reference(reference), money(amount, ledger.decimal_places)
    due_date, note = day(due_date), text(note, 1000, "Note", False)
    if not amount or not isinstance(lines, (list, tuple)) or not 1 <= len(lines) <= 50:
        raise ValidationError("Supply a positive invoice total and 1–50 receipt lines.")

    selected = {}
    for line in lines:
        try:
            line_id = UUID(str(line["receipt_line_id"]))
            quantity = line["quantity"]
        except (KeyError, TypeError, ValueError) as error:
            raise ValidationError("Each match requires a receipt line and quantity.") from error
        if line_id in selected:
            raise ValidationError("Select each receipt line once.")
        selected[line_id] = decimal_value(quantity, 6, Decimal("1e12"))
    creation_hash = digest(
        actor,
        {
            "kind": "matched_bill",
            "reference": reference,
            "amount": format(amount, ".4f"),
            "due": due_date,
            "note": note,
            "lines": sorted((str(key), format(qty, ".6f")) for key, qty in selected.items()),
        },
    )
    rows = PayableEntry.objects.filter(company=company)
    if repeat := repeated_entry(rows, client_token, creation_hash):
        return repeat, False
    setup = company_setup(company)
    posting_date = company_day(company)
    with localcontext() as context:
        context.prec = 48
        anchor, receipts, clearing, matches = matched_lines(company, ledger, selected)
        if (
            active_bills(company_id)
            .filter(supplier_id=anchor.order.supplier_id, reference=reference)
            .exists()
        ):
            raise LedgerConflict("This supplier reference has already been recorded.")
        if receipt_dates(rows, receipts, posting_date).exists():
            raise LedgerConflict(
                "Supplier posting dates cannot move backwards for a matched receipt."
            )
        bill = PayableEntry(
            company=company,
            setup=setup,
            supplier_id=anchor.order.supplier_id,
            supplier_name=anchor.order.supplier_snapshot["name"],
            receipt=anchor,
            has_matches=True,
            kind="bill",
            reference=reference,
            note=note,
            amount=amount,
            due_date=due_date,
            accrual=money(sum(line.accrual for line in matches), ledger.decimal_places),
            service_cost=money(sum(line.service_cost for line in matches), ledger.decimal_places),
            client_token=client_token,
            creation_hash=creation_hash,
            created_by=actor,
        )
        return write_entry(
            actor, company, ledger, posting_date, bill, clearing, matches=matches
        ), True


def later_match_exists(bill):
    original = bill.matches.filter(
        receipt_line_id=OuterRef("receipt_line_id"), pk__lt=OuterRef("pk")
    )
    return (
        PayableMatch.objects.filter(bill__in=active_bills(bill.company_id))
        .filter(Exists(original))
        .exists()
    )


@transaction.atomic
def settle_credit(
    actor,
    company_id,
    kind,
    bill_id,
    client_token,
    *,
    amount,
    note="",
    reference="",
    target_id=None,
    bank_account_id=None,
):
    from purchasing.fulfillment import number

    if kind not in CREDIT_GRANTS or bool(target_id) != (kind == "apply_credit"):
        raise ValidationError("Select a supported supplier credit settlement.")
    if bank_account_id is not None and kind != "refund":
        raise ValidationError("Only supplier refunds take a cash or bank account.")
    company = lock(actor, company_id, CREDIT_GRANTS[kind])
    require_permission(actor, company_id, "payables.read")
    ledger = ledger_for(company)
    amount = money(amount, ledger.decimal_places)
    if not amount:
        raise ValidationError("Enter a positive amount.")
    note = text(note, 1000, "Note", False)
    reference = payable_reference(reference) if kind == "refund" else ""
    fingerprint = digest(
        actor,
        {
            "kind": kind,
            "bill": str(bill_id),
            "target": str(target_id) if target_id else None,
            "amount": format(amount, ".4f"),
            "reference": reference,
            "note": note,
            **({"bank": str(bank_account_id)} if bank_account_id is not None else {}),
        },
    )
    rows = PayableEntry.objects.filter(company=company)
    if replay := repeated_entry(rows, client_token, fingerprint):
        return replay, False
    setup = company_setup(company)
    bill = credit_source(company_id, bill_id, setup=setup, journal__ledger=ledger)
    if ledger.currency != company.currency or (
        bill.receipt_id and ledger.currency != bill.receipt.order.currency
    ):
        raise ValidationError("Supplier accounting requires a matching order and ledger currency.")
    if amount > -bill.outstanding:
        raise LedgerConflict("The amount exceeds the available supplier credit.")
    target = None
    receipts = bill_receipt_ids(bill)
    if kind == "apply_credit":
        target = get_object_or_404(credit_targets(company_id, bill), pk=target_id)
        if amount > target.outstanding:
            raise LedgerConflict("The amount exceeds the destination bill balance.")
        if pending_returns(target).exists():
            raise LedgerConflict("Record the destination bill's pending return credits first.")
        receipts |= bill_receipt_ids(target)
        reference = number(company, "SA")
    elif active(rows).filter(kind=kind, supplier_id=bill.supplier_id, reference=reference).exists():
        raise LedgerConflict("This supplier refund reference has already been recorded.")
    posting_date = company_day(company)
    check_bill_dates(rows, [bill.pk, target_id] if target_id else [bill.pk], posting_date)
    if receipt_dates(rows, receipts, posting_date).exists():
        raise LedgerConflict("Supplier posting dates cannot move backwards for these bills.")
    row = PayableEntry(
        company=company,
        setup=setup,
        bill=bill,
        target_bill=target,
        receipt_id=bill.receipt_id,
        supplier_id=bill.supplier_id,
        supplier_name=bill.supplier_name,
        kind=kind,
        reference=reference,
        amount=amount,
        note=note,
        bank_account_id=(
            settlement_bank_account(company, setup.bank_account_id, bank_account_id)
            if kind == "refund"
            else None
        ),
        client_token=client_token,
        creation_hash=fingerprint,
        created_by=actor,
    )
    return write_entry(actor, company, ledger, posting_date, row), True


SERVICE_CREDIT_GRANT = "payables.service_credit"


def service_credit_account(company, account_id):
    """An active expense or revenue account that is not a payable, receivable or stock control."""
    account = Account.objects.filter(company=company, pk=account_id).first()
    reserved = set()
    if payable := PayableSetup.objects.filter(company=company).first():
        reserved.add(payable.payable_account_id)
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
def post_service_credit(
    actor, company_id, bill_id, client_token, *, reference, amount, account_id, note
):
    """Credit one open supplier bill without a stock return: credit the chosen account."""
    company = lock(actor, company_id, SERVICE_CREDIT_GRANT)
    require_permission(actor, company_id, "payables.read")
    ledger = ledger_for(company)
    reference = payable_reference(reference)
    note = text(note, 1000, "Service credit reason")
    amount = money(amount, ledger.decimal_places)
    if not amount:
        raise ValidationError("Enter a positive amount.")
    creation_hash = digest(
        actor,
        {
            "kind": "service_credit",
            "bill": str(bill_id),
            "account": str(account_id),
            "reference": reference,
            "amount": format(amount, ".4f"),
            "note": note,
        },
    )
    rows = PayableEntry.objects.filter(company=company)
    if repeat := repeated_entry(rows, client_token, creation_hash):
        return repeat, False
    setup = company_setup(company)
    with localcontext() as context:
        context.prec = 48
        bill = get_object_or_404(
            bills_with_balance(company_id).select_related("receipt__order"),
            pk=bill_id,
            setup=setup,
            journal__ledger=ledger,
        )
        account = service_credit_account(company, account_id)
        if amount > bill.outstanding:
            raise LedgerConflict(
                "The service credit exceeds the outstanding supplier bill balance."
            )
        if pending_returns(bill).exists():
            raise LedgerConflict(
                "Record the credit notes for active supplier returns before a service credit."
            )
        if ledger.currency != company.currency or (
            bill.receipt_id and ledger.currency != bill.receipt.order.currency
        ):
            raise ValidationError(
                "Supplier accounting requires a matching order and ledger currency."
            )
        if (
            active(rows)
            .filter(supplier_id=bill.supplier_id, kind="service_credit", reference=reference)
            .exists()
        ):
            raise LedgerConflict("This supplier reference has already been recorded.")
        posting_date = company_day(company)
        check_bill_dates(rows, [bill.pk], posting_date)
        if receipt_dates(rows, bill_receipt_ids(bill), posting_date).exists():
            raise LedgerConflict("Supplier posting dates cannot move backwards for this receipt.")
        row = PayableEntry(
            company=company,
            setup=setup,
            bill=bill,
            receipt_id=bill.receipt_id,
            supplier_id=bill.supplier_id,
            supplier_name=bill.supplier_name,
            service_account=account,
            kind="service_credit",
            reference=reference,
            note=note,
            amount=amount,
            client_token=client_token,
            creation_hash=creation_hash,
            created_by=actor,
        )
        return write_entry(actor, company, ledger, posting_date, row), True


def check_credit_funding_reversal(company_id, source):
    if (
        source.kind not in ("credit", "payment", "apply_credit", "service_credit")
        or source.opening_id
    ):
        return
    funded = source.target_bill_id if source.kind == "apply_credit" else source.bill_id
    if active(posted_entries(company_id).filter(bill_id=funded, kind__in=CREDIT_GRANTS)).exists():
        balance = bills_with_balance(company_id).get(pk=funded).outstanding
        with localcontext() as context:
            context.prec = 48
            if balance + source.amount > 0:
                raise LedgerConflict(
                    "Reverse the refunds or credit applications funded by this bill first."
                )


@transaction.atomic
def reverse(actor, company_id, record_id, client_token, note):
    company = lock(actor, company_id, "payables.reverse")
    require_permission(actor, company_id, "payables.read")
    rows = PayableEntry.objects.filter(company=company).select_related("journal__ledger", "setup")
    source = get_object_or_404(rows, pk=record_id, reverses__isnull=True, journal__status="posted")
    note = text(note, 1000, "Reversal reason")
    creation_hash = digest(actor, {"reverse": str(record_id), "note": note})
    repeat = rows.filter(client_token=client_token).first()
    if repeat:
        if repeat.creation_hash != creation_hash:
            raise LedgerConflict("This submission token was used with different details.")
        return repeat, False
    if rows.filter(reverses=source).exists():
        raise LedgerConflict("This transaction has already been reversed.")
    if (
        active(source.settlements.all()).exists()
        or active(source.credit_applications.all()).exists()
    ):
        raise LedgerConflict(
            "Reverse the active credit notes and payments, refunds and applications "
            "before reversing the bill."
        )
    posting_date = company_day(company)
    bill = source if source.kind == "bill" or source.opening_id else source.bill
    if source.has_matches and later_match_exists(source):
        raise LedgerConflict("Reverse later matched bills for these receipt lines first.")
    check_credit_funding_reversal(company_id, source)
    check_bill_dates(
        rows, [bill.pk, source.target_bill_id] if source.target_bill_id else [bill.pk], posting_date
    )
    receipts = bill_receipt_ids(bill)
    if source.target_bill_id:
        receipts |= bill_receipt_ids(source.target_bill)
    if receipt_dates(rows, receipts, posting_date).exists():
        raise LedgerConflict("Supplier posting dates cannot move backwards for this receipt.")
    row = PayableEntry(
        company=company,
        setup=source.setup,
        supplier_id=source.supplier_id,
        supplier_name=source.supplier_name,
        receipt_id=source.receipt_id,
        opening_id=source.opening_id,
        expense_account_id=source.expense_account_id,
        bank_account_id=source.bank_account_id,
        service_account_id=source.service_account_id,
        has_matches=source.has_matches,
        bill_id=source.bill_id,
        target_bill_id=source.target_bill_id,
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


def check_source_reversal(company, *, receipt=None, stock_return=None):
    linked = (
        receipt_bills(company.pk, receipt.pk)
        if receipt
        else active(PayableEntry.objects.filter(company=company, stock_return=stock_return))
    )
    if linked.exists():
        raise LedgerConflict(
            "Reverse the linked supplier accounting records before correcting this stock source."
        )
