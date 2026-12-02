"""Company-serialized, exact-decimal manual general ledger commands."""

import hashlib
import json
import re
import uuid
from contextlib import contextmanager
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied

from foundation.access import require_permission
from foundation.models import Company
from foundation.services import audit, current_revision

from .models import (
    Account,
    AccountingPeriod,
    BankStatement,
    JournalCounter,
    JournalEntry,
    JournalLine,
    LedgerSetup,
    PayableEntry,
    ReceivableEntry,
)


class LedgerConflict(APIException):
    status_code = 409
    default_code = "ledger_conflict"
    default_detail = "The ledger record changed. Reload before continuing."


def reject_used_settlement_accounts(company, accounts):
    """Control and stock mappings cannot take an account that already received settlements."""
    ids = [account.pk for account in accounts]
    if (
        PayableEntry.objects.filter(company=company, bank_account_id__in=ids).exists()
        or ReceivableEntry.objects.filter(company=company, bank_account_id__in=ids).exists()
    ):
        raise ValidationError(
            "An account that already carries supplier or customer settlements "
            "cannot also be a control, inventory, accrual or revenue account."
        )


def lock(actor, company_id, grant):
    require_permission(actor, company_id, grant)
    company = get_object_or_404(Company.objects.select_for_update(), pk=company_id, is_active=True)
    require_permission(actor, company_id, grant)
    require_permission(actor, company_id, "finance.read")
    return company


def version(row, expected):
    if row.version != expected:
        raise LedgerConflict()


@contextmanager
def report_scope(actor, company_id):
    """Keep report totals, account labels and page rows consistent with concurrent posting."""
    with transaction.atomic():
        require_permission(actor, company_id, "finance.read")
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM foundation_company WHERE id=%s FOR SHARE", [str(company_id)]
                )
                if not cursor.fetchone():
                    raise ValidationError("Company unavailable.")
        member = require_permission(actor, company_id, "finance.read")
        yield member


def ledger_for(company):
    row = LedgerSetup.objects.filter(company=company).first()
    if not row:
        raise ValidationError("Set up the company ledger first.")
    return row


def enabled(company):
    revision = current_revision(company)
    if not revision or "finance" not in revision.payload["modules"]:
        raise PermissionDenied("General ledger posting is disabled for this company.")


def day(value):
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ValidationError("Use an ISO journal date.") from None


def text(value, maximum, label, required=True):
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        raise ValidationError(
            f"{label} must contain {'1' if required else '0'}–{maximum} characters."
        )
    return value.strip()


def code(value):
    result = text(value, 32, "Code").upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9._-]{0,31}", result):
        raise ValidationError("Use letters, digits, dots, underscores or hyphens for codes.")
    return result


def money(value, precision):
    try:
        with localcontext() as context:
            context.prec = 40
            amount = Decimal(str(value))
            if (
                not amount.is_finite()
                or amount < 0
                or amount >= Decimal("1e20")
                or amount != amount.quantize(Decimal(1).scaleb(-precision))
            ):
                raise InvalidOperation
        return amount
    except (ValueError, TypeError, InvalidOperation):
        raise ValidationError(
            f"Use a nonnegative amount with at most {precision} decimal places."
        ) from None


def period_for(company, entry_date):
    period = AccountingPeriod.objects.filter(
        company=company, starts_on__lte=entry_date, ends_on__gte=entry_date
    ).first()
    if not period or period.is_closed:
        raise LedgerConflict("The journal date must fall in an open accounting period.")
    return period


def digest(actor, values):
    return hashlib.sha256(
        json.dumps({"actor": str(actor.pk), **values}, sort_keys=True, default=str).encode()
    ).hexdigest()


@transaction.atomic
def save_setup(actor, company_id, expected_version, decimal_places, independent_posting):
    company = lock(actor, company_id, "finance.configure")
    if (
        type(decimal_places) is not int
        or not 0 <= decimal_places <= 4
        or type(independent_posting) is not bool
    ):
        raise ValidationError(
            "Choose 0–4 posting decimal places and an independent-posting policy."
        )
    row = LedgerSetup.objects.filter(company=company).first()
    if row:
        version(row, expected_version)
        if row.decimal_places != decimal_places:
            raise ValidationError("Ledger currency and precision are fixed after setup.")
        row.version += 1
    else:
        if expected_version != 0:
            raise LedgerConflict()
        currency = company.currency.upper()
        if not re.fullmatch("[A-Z]{3}", currency):
            raise ValidationError("Set a three-letter company currency before ledger setup.")
        row = LedgerSetup(company=company, currency=currency, decimal_places=decimal_places)
    row.independent_posting, row.updated_by = independent_posting, actor
    row.full_clean()
    row.save()
    audit(
        company,
        actor,
        "finance.setup_saved",
        row,
        version=row.version,
        independent_posting=independent_posting,
        decimal_places=row.decimal_places,
        currency=row.currency,
    )
    return row


def account_fields(values):
    """Validate and normalize the fields shared by single saves and chart imports."""
    if (
        set(values) != {"code", "name", "kind", "is_active"}
        or type(values["is_active"]) is not bool
    ):
        raise ValidationError("Supply only account code, name, kind and active state.")
    if values["kind"] not in Account.Kind.values:
        raise ValidationError("Choose a valid account kind.")
    return {
        "code": code(values["code"]),
        "name": text(values["name"], 160, "Account name"),
        "kind": values["kind"],
        "is_active": values["is_active"],
    }


@transaction.atomic
def save_account(actor, company_id, values, record_id=None, expected_version=None):
    company = lock(actor, company_id, "finance.accounts")
    fields = account_fields(values)
    row = (
        get_object_or_404(Account.objects, pk=record_id, company=company)
        if record_id
        else Account(company=company)
    )
    if record_id:
        version(row, expected_version)
        if fields["code"] != row.code or fields["kind"] != row.kind:
            raise ValidationError("Account codes and classifications are fixed after creation.")
        row.version += 1
    row.code, row.name, row.kind, row.is_active, row.updated_by = (
        fields["code"],
        fields["name"],
        fields["kind"],
        fields["is_active"],
        actor,
    )
    if not row.is_active:
        from .models import PayableSetup, ReceivableSetup, StockValuationSetup

        if any(
            StockValuationSetup.objects.filter(company=company, **{field: row.pk}).exists()
            for field in [
                "inventory_account_id",
                "clearing_account_id",
                "issue_account_id",
                "variance_account_id",
            ]
        ):
            raise ValidationError("Active stock valuation accounts cannot be archived.")
        if (
            PayableSetup.objects.filter(company=company)
            .filter(
                Q(payable_account=row)
                | Q(bank_account=row)
                | Q(service_account=row)
                | Q(variance_account=row)
            )
            .exists()
        ):
            raise ValidationError("Active supplier posting accounts cannot be archived.")
        if (
            ReceivableSetup.objects.filter(company=company)
            .filter(Q(receivable_account=row) | Q(revenue_account=row) | Q(bank_account=row))
            .exists()
        ):
            raise ValidationError("Active customer posting accounts cannot be archived.")
    row.full_clean()
    row.save()
    audit(
        company, actor, "finance.account_saved", row, version=row.version, is_active=row.is_active
    )
    return row


@transaction.atomic
def save_period(actor, company_id, values, record_id=None, expected_version=None):
    company = lock(actor, company_id, "finance.periods")
    if set(values) != {"code", "name", "starts_on", "ends_on"}:
        raise ValidationError("Unsupported accounting-period field.")
    start, end = day(values["starts_on"]), day(values["ends_on"])
    row = (
        get_object_or_404(AccountingPeriod.objects, company=company, pk=record_id)
        if record_id
        else AccountingPeriod(company=company)
    )
    if record_id:
        version(row, expected_version)
        if code(values["code"]) != row.code:
            raise ValidationError("Period codes are fixed after creation.")
        if (row.starts_on, row.ends_on) != (start, end):
            if row.is_closed:
                raise LedgerConflict("Reopen the period before changing its dates.")
            if JournalEntry.objects.filter(period=row).exists():
                raise ValidationError("Used period dates are fixed.")
        row.version += 1
    if (
        start > end
        or AccountingPeriod.objects.filter(company=company, starts_on__lte=end, ends_on__gte=start)
        .exclude(pk=row.pk)
        .exists()
    ):
        raise ValidationError("Accounting periods require valid, non-overlapping inclusive dates.")
    row.code, row.name, row.starts_on, row.ends_on, row.updated_by = (
        code(values["code"]),
        text(values["name"], 160, "Period name"),
        start,
        end,
        actor,
    )
    row.full_clean()
    row.save()
    audit(company, actor, "finance.period_saved", row, version=row.version)
    return row


def period_close_items(period):
    drafts = JournalEntry.objects.filter(
        company_id=period.company_id, period=period, status="draft"
    )
    statements = BankStatement.objects.filter(
        company_id=period.company_id,
        status="open",
        starts_on__lte=period.ends_on,
        ends_on__gte=period.starts_on,
    )
    return drafts, statements


@transaction.atomic
def set_period_state(actor, company_id, record_id, expected_version, is_closed, note):
    company = lock(actor, company_id, "finance.periods")
    row = get_object_or_404(AccountingPeriod.objects, company=company, pk=record_id)
    version(row, expected_version)
    note = text(note, 1000, "Period state reason")
    if type(is_closed) is not bool:
        raise ValidationError("Choose an open or closed period state.")
    if row.is_closed == is_closed:
        return row
    if is_closed:
        drafts, statements = period_close_items(row)
        if drafts.exists():
            raise LedgerConflict("Post, move or cancel journal drafts before closing this period.")
        if statements.exists():
            raise LedgerConflict(
                "Reconcile or void open bank statements that overlap this period before closing."
            )
    row.is_closed, row.updated_by = is_closed, actor
    row.version += 1
    row.save()
    audit(
        company,
        actor,
        "finance.period_closed" if is_closed else "finance.period_reopened",
        row,
        version=row.version,
        note=note,
    )
    return row


def normalize(ledger, values):
    if set(values) != {"entry_date", "description", "reference", "lines"}:
        raise ValidationError("Unsupported journal field.")
    result = {
        "entry_date": day(values["entry_date"]),
        "description": text(values["description"], 1000, "Description"),
        "reference": text(values["reference"], 160, "Reference", False),
    }
    if not isinstance(values["lines"], list) or not 2 <= len(values["lines"]) <= 100:
        raise ValidationError("Supply 2–100 one-sided journal lines.")
    rows = []
    for line in values["lines"]:
        if set(line) != {"account_id", "debit", "credit", "memo"}:
            raise ValidationError("Unsupported journal-line field.")
        try:
            account_id = str(uuid.UUID(str(line["account_id"])))
        except (ValueError, TypeError, AttributeError):
            raise ValidationError("Select valid company accounts.") from None
        debit, credit = (
            money(line["debit"], ledger.decimal_places),
            money(line["credit"], ledger.decimal_places),
        )
        if (debit > 0) == (credit > 0):
            raise ValidationError(
                "Each line needs one positive debit or credit, with zero on the other side."
            )
        rows.append(
            {
                "account_id": account_id,
                "debit": format(debit, ".4f"),
                "credit": format(credit, ".4f"),
                "memo": text(line["memo"], 500, "Line memo", False),
            }
        )
    return {**result, "lines": rows}


@transaction.atomic
def save_journal(
    actor, company_id, values, record_id=None, expected_version=None, client_token=None
):
    company = lock(actor, company_id, "finance.draft")
    ledger = ledger_for(company)
    values = normalize(ledger, values)
    creation_hash = digest(actor, values)
    if not record_id:
        if not client_token:
            raise ValidationError("Supply a journal retry token.")
        existing = JournalEntry.objects.filter(company=company, client_token=client_token).first()
        if existing:
            if existing.creation_hash != creation_hash:
                raise LedgerConflict("This journal token was already used with different content.")
            return existing, False
    enabled(company)
    row = (
        get_object_or_404(JournalEntry.objects, pk=record_id, company=company)
        if record_id
        else JournalEntry(
            company=company,
            ledger=ledger,
            client_token=client_token,
            creation_hash=creation_hash,
            created_by=actor,
            independent_posting=ledger.independent_posting,
            preparer_ids=[str(actor.pk)],
        )
    )
    if record_id:
        version(row, expected_version)
        if row.status != "draft" or row.reverses_id or row.origin != "manual":
            raise LedgerConflict("Only manual journal drafts can be edited.")
        row.version += 1
        row.preparer_ids = list(dict.fromkeys([*row.preparer_ids, str(actor.pk)]))
    account_ids = {line["account_id"] for line in values["lines"]}
    if Account.objects.filter(company=company, pk__in=account_ids, is_active=True).count() != len(
        account_ids
    ):
        raise ValidationError("Select active accounts from this company.")
    row.period = period_for(company, values["entry_date"])
    for field in ["entry_date", "reference", "description"]:
        setattr(row, field, values[field])
    row.updated_by = actor
    row.save()
    row.lines.all().delete()
    for position, line in enumerate(values["lines"], 1):
        JournalLine.objects.create(company=company, journal=row, position=position, **line)
    audit(company, actor, "finance.journal_saved", row, version=row.version)
    return row, not bool(record_id)


def totals(lines):
    with localcontext() as context:
        context.prec = 40
        return sum((Decimal(line.debit) for line in lines), Decimal(0)), sum(
            (Decimal(line.credit) for line in lines), Decimal(0)
        )


def _post(actor, row):
    period_for(row.company, row.entry_date)
    if row.independent_posting and str(actor.pk) in row.preparer_ids:
        raise PermissionDenied("An independent finance poster must post this journal.")
    lines = list(row.lines.select_related("account"))
    debit, credit = totals(lines)
    if not 2 <= len(lines) <= 100 or debit <= 0 or debit != credit:
        raise ValidationError(
            "A posted journal must have 2–100 lines with equal, positive debit and credit totals."
        )
    for line in lines:
        money(line.debit, row.ledger.decimal_places)
        money(line.credit, row.ledger.decimal_places)
        if not row.reverses_id and not line.account.is_active:
            raise ValidationError("Archived accounts cannot receive new manual postings.")
        if not row.reverses_id:
            line.snapshot = {
                "code": line.account.code,
                "name": line.account.name,
                "kind": line.account.kind,
            }
            line.save(update_fields=["snapshot"])
    counter, _ = JournalCounter.objects.get_or_create(company=row.company, year=row.entry_date.year)
    counter.value += 1
    counter.save(update_fields=["value"])
    row.number = f"JV-{row.entry_date.year:04d}-{counter.value:06d}"
    row.status, row.posted_by, row.posted_at, row.updated_by = (
        "posted",
        actor,
        timezone.now(),
        actor,
    )
    row.version += 1
    row.save()
    audit(
        row.company,
        actor,
        "finance.journal_posted",
        row,
        number=row.number,
        total=str(debit),
        currency=row.ledger.currency,
    )
    return row


@transaction.atomic
def post_journal(actor, company_id, record_id, expected_version):
    company = lock(actor, company_id, "finance.post")
    row = get_object_or_404(
        JournalEntry.objects.select_related("ledger", "company"), company=company, pk=record_id
    )
    if (
        row.status == "posted"
        and row.posted_by_id == actor.pk
        and expected_version == row.version - 1
    ):
        return row, False
    version(row, expected_version)
    if row.status != "draft" or row.reverses_id or row.origin != "manual":
        raise LedgerConflict("Only manual journal drafts can be posted.")
    enabled(company)
    return _post(actor, row), True


@transaction.atomic
def cancel_journal(actor, company_id, record_id, expected_version, note):
    company = lock(actor, company_id, "finance.draft")
    row = get_object_or_404(JournalEntry.objects, company=company, pk=record_id)
    version(row, expected_version)
    if row.status != "draft" or row.reverses_id or row.origin != "manual":
        raise LedgerConflict("Only manual journal drafts can be cancelled.")
    row.cancellation_reason = text(note, 1000, "Cancellation reason")
    for line in row.lines.select_related("account"):
        line.snapshot = {
            "code": line.account.code,
            "name": line.account.name,
            "kind": line.account.kind,
        }
        line.save(update_fields=["snapshot"])
    row.status, row.updated_by = "cancelled", actor
    row.version += 1
    row.save()
    audit(
        company,
        actor,
        "finance.journal_cancelled",
        row,
        note=row.cancellation_reason,
        version=row.version,
    )
    return row


@transaction.atomic
def reverse_journal(actor, company_id, record_id, expected_version, entry_date, note):
    company = lock(actor, company_id, "finance.reverse")
    source = get_object_or_404(
        JournalEntry.objects.select_related("ledger", "company"), company=company, pk=record_id
    )
    version(source, expected_version)
    if source.origin != "manual":
        raise LedgerConflict("Reverse the source document to correct its linked journal.")
    if source.status != "posted" or source.reverses_id:
        raise LedgerConflict(
            "Reverse an original posted journal. Correct a reversal with a new manual journal."
        )
    entry_date, note = day(entry_date), text(note, 1000, "Reversal reason")
    creation_hash = digest(
        actor, {"reverses": str(source.pk), "entry_date": entry_date, "note": note}
    )
    existing = JournalEntry.objects.filter(reverses=source).first()
    if existing:
        if existing.creation_hash != creation_hash:
            raise LedgerConflict("This journal already has a different reversal.")
        return existing, False
    row = JournalEntry.objects.create(
        company=company,
        ledger=source.ledger,
        period=period_for(company, entry_date),
        entry_date=entry_date,
        reference=f"Reversal {source.number}",
        description=note,
        client_token=uuid.uuid4(),
        creation_hash=creation_hash,
        created_by=actor,
        updated_by=actor,
        preparer_ids=[str(actor.pk)],
        independent_posting=False,
        reverses=source,
    )
    for line in source.lines.all():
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
    _post(actor, row)
    audit(
        company,
        actor,
        "finance.journal_reversed",
        source,
        reversal=str(row.pk),
        number=row.number,
        note=note,
    )
    return row, True
