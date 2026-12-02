"""Reconcile bank statements with posted general-ledger lines."""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation, localcontext

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone

from foundation.services import audit

from .models import Account, BankLineMatch, BankStatement, BankStatementLine, JournalLine
from .services import LedgerConflict, day, digest, enabled, ledger_for, lock, money, text, version
from .valuation import company_day

GRANT = "finance.reconcile"
MAX_LINES = 500
MIN_GROUP, MAX_GROUP = 2, 50
MIN_SPLIT, MAX_SPLIT = 2, 50


def statements(company_id):
    return BankStatement.objects.filter(company_id=company_id)


def active_statements(company_id, account_id):
    return statements(company_id).filter(account_id=account_id).exclude(status="void")


def book_lines(company_id, account_id):
    return JournalLine.objects.filter(
        company_id=company_id, account_id=account_id, journal__status="posted"
    )


def net(rows):
    return rows.aggregate(total=Sum(F("debit") - F("credit"), default=0))["total"]


def signed_money(value, precision):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise ValidationError("Enter a decimal statement amount.") from None
    money(amount.copy_abs(), precision)
    return amount


def statement_dates(company, start, end):
    starts_on, ends_on = day(start), day(end)
    if not starts_on <= ends_on <= company_day(company):
        raise ValidationError("Use a valid statement period ending today or earlier.")
    return starts_on, ends_on


def normalized_movement(line, precision, starts_on, ends_on):
    date = day(line["entry_date"])
    amount = signed_money(line["amount"], precision)
    if not starts_on <= date <= ends_on or not amount:
        raise ValidationError("Use nonzero amounts and transaction dates within the statement.")
    return {
        "entry_date": date,
        "amount": amount,
        "reference": text(line["reference"], 160, "Bank transaction reference"),
    }


def normalized_lines(lines, precision, starts_on, ends_on):
    if not isinstance(lines, (tuple, list)) or len(lines) > MAX_LINES:
        raise ValidationError(f"Use up to {MAX_LINES} statement lines.")
    return [normalized_movement(line, precision, starts_on, ends_on) for line in lines]


@transaction.atomic
def import_statement(
    actor,
    company_id,
    *,
    account_id,
    client_token,
    reference,
    starts_on,
    ends_on,
    opening_balance,
    closing_balance,
    lines,
):
    company = lock(actor, company_id, GRANT)
    ledger = ledger_for(company)
    starts_on, ends_on = statement_dates(company, starts_on, ends_on)
    reference = text(reference, 100, "Bank statement reference")
    opening = signed_money(opening_balance, ledger.decimal_places)
    closing = signed_money(closing_balance, ledger.decimal_places)
    lines = normalized_lines(lines, ledger.decimal_places, starts_on, ends_on)
    with localcontext() as context:
        context.prec = 48
        if opening + sum(row["amount"] for row in lines) != closing:
            raise ValidationError(
                "The opening balance and transactions must equal the closing balance."
            )
    fingerprint = digest(
        actor,
        {
            "account": str(account_id),
            "reference": reference,
            "start": starts_on,
            "end": ends_on,
            "opening": format(opening, ".4f"),
            "closing": format(closing, ".4f"),
            "lines": [
                (row["entry_date"], row["reference"], format(row["amount"], ".4f")) for row in lines
            ],
        },
    )
    if existing := statements(company_id).filter(client_token=client_token).first():
        if existing.creation_hash != fingerprint:
            raise LedgerConflict("This import token was already used with different details.")
        return existing, False
    enabled(company)
    account = get_object_or_404(
        Account.objects, company=company, pk=account_id, is_active=True, kind="asset"
    )
    previous = active_statements(company_id, account.pk).first()
    if previous:
        if previous.status != "closed":
            raise LedgerConflict("Reconcile or void the open statement first.")
        if starts_on != previous.ends_on + timedelta(days=1) or opening != previous.closing_balance:
            raise LedgerConflict("Continue from the prior statement's closing date and balance.")
    elif opening != net(
        book_lines(company_id, account.pk).filter(journal__entry_date__lt=starts_on)
    ):
        raise LedgerConflict("The first statement must open at the prior ledger balance.")
    row = BankStatement.objects.create(
        company=company,
        account=account,
        reference=reference,
        starts_on=starts_on,
        ends_on=ends_on,
        opening_balance=opening,
        closing_balance=closing,
        line_count=len(lines),
        client_token=client_token,
        creation_hash=fingerprint,
        created_by=actor,
    )
    BankStatementLine.objects.bulk_create(
        [
            BankStatementLine(company=company, statement=row, position=index, **line)
            for index, line in enumerate(lines, 1)
        ]
    )
    audit(company, actor, "bank.statement_imported", row, reference=reference, lines=len(lines))
    return row, True


def first_date(statement):
    return (
        active_statements(statement.company_id, statement.account_id)
        .order_by("starts_on")
        .values_list("starts_on", flat=True)
        .first()
    )


def book_period(statement):
    return book_lines(statement.company_id, statement.account_id).filter(
        journal__entry_date__lte=statement.ends_on
    )


def unmatched_book_lines(statement):
    return book_period(statement).filter(
        journal__entry_date__gte=first_date(statement),
        statement_match__isnull=True,
        statement_group_matches__isnull=True,
    )


def candidates(line):
    return (
        unmatched_book_lines(line.statement)
        .annotate(signed=F("debit") - F("credit"))
        .filter(signed=line.amount)
        .select_related("journal")
        .order_by("-journal__entry_date", "journal__number", "position")
    )


def balances(statement):
    if statement.status != "open":
        return statement.book_balance, statement.outstanding
    rows = book_period(statement)
    return net(rows), net(unmatched_book_lines(statement))


@transaction.atomic
def match_line(actor, company_id, statement_id, line_id, *, expected_version, journal_line_id):
    company = lock(actor, company_id, GRANT)
    enabled(company)
    statement = get_object_or_404(statements(company_id), pk=statement_id)
    if statement.status != "open":
        raise LedgerConflict("Only open statements can be matched.")
    line = get_object_or_404(statement.lines, pk=line_id)
    version(line, expected_version)
    before = line.journal_line_id
    if journal_line_id == before:
        return line
    if journal_line_id is not None:
        if line.group_matches.exists():
            raise LedgerConflict("Clear the grouped match before matching a single ledger line.")
        if not candidates(line).filter(pk=journal_line_id).exists():
            raise LedgerConflict("Choose an unmatched posted ledger line with the same amount.")
    return _save_match(actor, company, line, journal_line_id)


def group_lines(line):
    return JournalLine.objects.filter(statement_group_matches__statement_line=line)


@transaction.atomic
def match_group(actor, company_id, statement_id, line_id, *, expected_version, journal_line_ids):
    company = lock(actor, company_id, GRANT)
    enabled(company)
    statement = get_object_or_404(statements(company_id), pk=statement_id)
    if statement.status != "open":
        raise LedgerConflict("Only open statements can be matched.")
    line = get_object_or_404(statement.lines, pk=line_id)
    version(line, expected_version)
    ids = list(journal_line_ids) if isinstance(journal_line_ids, (list, tuple)) else []
    if len(set(ids)) != len(ids) or not MIN_GROUP <= len(ids) <= MAX_GROUP:
        raise ValidationError(
            f"Choose {MIN_GROUP} to {MAX_GROUP} different ledger lines for a grouped match."
        )
    if line.journal_line_id is not None or line.group_matches.exists():
        raise LedgerConflict("Clear the existing match before matching this transaction again.")
    rows = list(unmatched_book_lines(statement).filter(pk__in=ids))
    if len(rows) != len(ids):
        raise LedgerConflict("Choose unmatched posted ledger lines from this account and period.")
    with localcontext() as context:
        context.prec = 48
        if sum((row.debit - row.credit for row in rows), Decimal(0)) != line.amount:
            raise LedgerConflict("The grouped ledger lines must add up exactly to the transaction.")
    BankLineMatch.objects.bulk_create(
        [
            BankLineMatch(company=company, statement_line=line, journal_line=row, created_by=actor)
            for row in rows
        ]
    )
    line.version += 1
    line.save(update_fields=["version"])
    audit(
        company,
        actor,
        "bank.group_matched",
        line,
        statement=str(statement.pk),
        journal_lines=sorted(str(row.pk) for row in rows),
    )
    return line


@transaction.atomic
def clear_group(actor, company_id, statement_id, line_id, *, expected_version):
    company = lock(actor, company_id, GRANT)
    enabled(company)
    statement = get_object_or_404(statements(company_id), pk=statement_id)
    if statement.status != "open":
        raise LedgerConflict("Only open statements can be matched.")
    line = get_object_or_404(statement.lines, pk=line_id)
    version(line, expected_version)
    released = sorted(
        str(pk) for pk in line.group_matches.values_list("journal_line_id", flat=True)
    )
    if not released:
        raise LedgerConflict("This transaction has no grouped match to clear.")
    if (
        BankLineMatch.objects.filter(journal_line__in=line.group_matches.values("journal_line_id"))
        .exclude(statement_line=line)
        .exists()
    ):
        raise LedgerConflict("This transaction belongs to a split match; clear the split instead.")
    line.group_matches.all().delete()
    line.version += 1
    line.save(update_fields=["version"])
    audit(
        company,
        actor,
        "bank.group_cleared",
        line,
        statement=str(statement.pk),
        journal_lines=released,
    )
    return line


def _split_lines(statement, lines):
    if not isinstance(lines, (list, tuple)):
        raise ValidationError("Choose the bank transactions for the split match.")
    try:
        pairs = [(item["line_id"], item["expected_version"]) for item in lines]
    except (KeyError, TypeError):
        raise ValidationError("Send each bank transaction with its expected version.") from None
    ids = [pair[0] for pair in pairs]
    if len(set(ids)) != len(ids) or not MIN_SPLIT <= len(ids) <= MAX_SPLIT:
        raise ValidationError(
            f"Choose {MIN_SPLIT} to {MAX_SPLIT} different bank transactions for a split match."
        )
    rows = {row.pk: row for row in statement.lines.select_for_update().filter(pk__in=ids)}
    if len(rows) != len(ids):
        raise Http404("Choose bank transactions from this statement.")
    ordered = [rows[pk] for pk in ids]
    for row, (_, expected) in zip(ordered, pairs, strict=True):
        version(row, expected)
    return sorted(ordered, key=lambda row: row.position)


def _bump(rows):
    for row in rows:
        row.version += 1
        row.save(update_fields=["version"])


@transaction.atomic
def match_split(actor, company_id, statement_id, journal_line_id, *, lines):
    """Match several bank transactions of one open statement to one posted ledger line."""
    company = lock(actor, company_id, GRANT)
    enabled(company)
    statement = get_object_or_404(statements(company_id), pk=statement_id)
    if statement.status != "open":
        raise LedgerConflict("Only open statements can be matched.")
    rows = _split_lines(statement, lines)
    if any(row.journal_line_id is not None or row.group_matches.exists() for row in rows):
        raise LedgerConflict("Clear the existing match before matching a transaction again.")
    entry = unmatched_book_lines(statement).filter(pk=journal_line_id).first()
    if entry is None:
        raise LedgerConflict("Choose an unmatched posted ledger line from this account and period.")
    with localcontext() as context:
        context.prec = 48
        if sum((row.amount for row in rows), Decimal(0)) != entry.debit - entry.credit:
            raise LedgerConflict("The bank transactions must add up exactly to the ledger line.")
    BankLineMatch.objects.bulk_create(
        [
            BankLineMatch(company=company, statement_line=row, journal_line=entry, created_by=actor)
            for row in rows
        ]
    )
    _bump(rows)
    audit(
        company,
        actor,
        "bank.split_matched",
        entry,
        statement=str(statement.pk),
        statement_lines=[str(row.pk) for row in rows],
    )
    return rows


@transaction.atomic
def clear_split(actor, company_id, statement_id, journal_line_id, *, lines):
    """Release every bank transaction of a split match; the full set must be listed."""
    company = lock(actor, company_id, GRANT)
    enabled(company)
    statement = get_object_or_404(statements(company_id), pk=statement_id)
    if statement.status != "open":
        raise LedgerConflict("Only open statements can be matched.")
    rows = _split_lines(statement, lines)
    members = BankLineMatch.objects.filter(
        statement_line__statement=statement, journal_line_id=journal_line_id
    )
    if sorted(members.values_list("statement_line_id", flat=True)) != sorted(
        row.pk for row in rows
    ):
        raise LedgerConflict("List exactly the bank transactions of the split match to clear.")
    if any(row.group_matches.count() != 1 for row in rows):
        raise LedgerConflict("The ledger line is not in a split match.")
    members.delete()
    _bump(rows)
    audit(
        company,
        actor,
        "bank.split_cleared",
        JournalLine(pk=journal_line_id),
        statement=str(statement.pk),
        statement_lines=[str(row.pk) for row in rows],
    )
    return rows


def _save_match(actor, company, line, journal_line_id):
    before = line.journal_line_id
    line.journal_line_id = journal_line_id
    line.version += 1
    line.save(update_fields=["journal_line", "version"])
    audit(
        company,
        actor,
        "bank.line_matched" if journal_line_id else "bank.line_unmatched",
        line,
        statement=str(line.statement_id),
        previous=str(before or ""),
        journal_line=str(journal_line_id or ""),
    )
    return line


@transaction.atomic
def match_exact(actor, company_id, statement_id):
    company = lock(actor, company_id, GRANT)
    enabled(company)
    statement = get_object_or_404(statements(company_id), pk=statement_id)
    if statement.status != "open":
        raise LedgerConflict("Only open statements can be matched.")

    bank_groups = defaultdict(list)
    for line in statement.lines.filter(journal_line__isnull=True, group_matches__isnull=True):
        bank_groups[line.entry_date, line.reference, line.amount].append(line)

    unique_bank = {key: rows[0] for key, rows in bank_groups.items() if len(rows) == 1}
    book_groups = defaultdict(list)
    eligible = (
        unmatched_book_lines(statement)
        .filter(journal__entry_date__gte=statement.starts_on)
        .annotate(signed=F("debit") - F("credit"))
        .filter(journal__reference__in={key[1] for key in unique_bank})
        .values_list("journal__entry_date", "journal__reference", "signed", "pk")
    )
    for entry_date, reference, amount, journal_line_id in eligible:
        key = (entry_date, reference, amount)
        if key in unique_bank:
            book_groups[key].append(journal_line_id)

    matched = 0
    for key, journal_lines in book_groups.items():
        if len(journal_lines) == 1:
            _save_match(actor, company, unique_bank[key], journal_lines[0])
            matched += 1
    remaining = sum(map(len, bank_groups.values())) - matched
    return {"matched": matched, "remaining": remaining}


@transaction.atomic
def resolve(actor, company_id, record_id, *, void_reason=None):
    company = lock(actor, company_id, GRANT)
    enabled(company)
    statement = get_object_or_404(statements(company_id), pk=record_id)
    status = "closed" if void_reason is None else "void"
    if statement.status == status:
        if status == "void" and statement.void_reason != void_reason.strip():
            raise LedgerConflict("This statement has already been voided.")
        return statement
    if statement.status != "open":
        raise LedgerConflict("Only open statements can be reconciled or voided.")
    if status == "closed":
        if statement.lines.filter(journal_line__isnull=True, group_matches__isnull=True).exists():
            raise LedgerConflict("Match every statement transaction before closing.")
        book, outstanding = balances(statement)
        with localcontext() as context:
            context.prec = 48
            if book - outstanding != statement.closing_balance:
                raise LedgerConflict(
                    "The adjusted ledger balance must equal the statement closing balance."
                )
        statement.book_balance, statement.outstanding = book, outstanding
    else:
        statement.void_reason = text(void_reason, 1000, "Void reason")
        statement.lines.exclude(journal_line__isnull=True).update(
            journal_line=None, version=F("version") + 1
        )
        groups = BankLineMatch.objects.filter(statement_line__statement=statement)
        grouped = list(groups.values_list("statement_line_id", flat=True).distinct())
        groups.delete()
        statement.lines.filter(pk__in=grouped).update(version=F("version") + 1)
    statement.status, statement.resolved_by, statement.resolved_at = status, actor, timezone.now()
    statement.save(
        update_fields=[
            "status",
            "resolved_by",
            "resolved_at",
            "book_balance",
            "outstanding",
            "void_reason",
        ]
    )
    audit(
        company,
        actor,
        f"bank.statement_{status}",
        statement,
        reference=statement.reference,
        reason=statement.void_reason,
    )
    return statement
