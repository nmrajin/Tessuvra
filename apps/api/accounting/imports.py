"""Atomic chart-of-accounts and draft-journal imports built on the single-record ledger commands."""

from decimal import Decimal
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404

from foundation.access import require_permission
from foundation.models import AuditEvent, Company
from foundation.services import audit

from .models import Account, JournalEntry
from .services import (
    LedgerConflict,
    account_fields,
    day,
    digest,
    ledger_for,
    lock,
    money,
    period_for,
    report_scope,
    save_journal,
    text,
)

MAX_ACCOUNT_IMPORT = 500
MAX_JOURNAL_IMPORT = 100
ACCOUNTS_IMPORTED = "accounting.accounts_imported"
SAME_TOKEN = "This import token was already used with different content."


def problems(results):
    messages = [
        f"Row {result['line']}: {message}" for result in results for message in result["errors"]
    ]
    if len(messages) > 100:
        messages = [*messages[:100], f"{len(messages) - 100} more problems not shown."]
    return messages


def plan_accounts(company, rows, check_existing=True):
    """Validate numbered account rows with the single-account rules; returns results and fields."""
    existing = (
        set(Account.objects.filter(company=company).values_list("code", flat=True))
        if check_existing
        else set()
    )
    seen = set()
    results, plans = [], []
    for line, row in rows:
        errors, fields = [], None
        try:
            fields = account_fields(
                {
                    "code": row.get("code"),
                    "name": row.get("name"),
                    "kind": row.get("kind"),
                    "is_active": True,
                }
            )
        except ValidationError as error:
            errors.extend(error.messages)
        if fields:
            if fields["code"] in seen:
                errors.append("This account code already appears earlier in the file.")
            elif fields["code"] in existing:
                errors.append("This account code already exists in the company.")
            seen.add(fields["code"])
        results.append(
            {
                "line": line,
                "code": fields["code"] if fields else str(row.get("code") or ""),
                "name": fields["name"] if fields else str(row.get("name") or ""),
                "kind": fields["kind"] if fields else str(row.get("kind") or ""),
                "errors": errors,
            }
        )
        if not errors:
            plans.append(fields)
    return results, plans


def preview_accounts(actor, company_id, rows):
    """Report per-row problems for a chart of accounts file without writing."""
    with report_scope(actor, company_id) as member:
        require_permission(actor, company_id, "finance.accounts")
        results, _ = plan_accounts(member.company, rows)
    return results


def accounts_digest(actor, plans):
    return digest(actor, {"accounts": [[p["code"], p["name"], p["kind"]] for p in plans]})


@transaction.atomic
def import_accounts(actor, company_id, client_token, rows):
    """Create every new account, or none of them, under one company lock."""
    company = lock(actor, company_id, "finance.accounts")
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= MAX_ACCOUNT_IMPORT:
        raise ValidationError(f"Import 1 to {MAX_ACCOUNT_IMPORT} accounts.")
    client_token = UUID(str(client_token))
    created_rows = Account.objects.filter(company=company, import_token=client_token)
    replay = created_rows.exists()
    results, plans = plan_accounts(company, list(enumerate(rows, 1)), check_existing=not replay)
    failed = any(result["errors"] for result in results)
    content = None if failed else accounts_digest(actor, plans)
    if replay:
        event = AuditEvent.objects.filter(
            company=company, action=ACCOUNTS_IMPORTED, metadata__import_token=str(client_token)
        ).first()
        if failed or not event or event.metadata.get("digest") != content:
            raise LedgerConflict(SAME_TOKEN)
        return list(created_rows.order_by("code")), False
    if failed:
        raise ValidationError({"rows": problems(results)})
    created = []
    for fields in plans:
        row = Account(company=company, import_token=client_token, updated_by=actor, **fields)
        row.full_clean()
        row.save()
        created.append(row)
    audit(
        company,
        actor,
        ACCOUNTS_IMPORTED,
        company,
        count=len(created),
        import_token=str(client_token),
        digest=content,
    )
    return sorted(created, key=lambda row: row.code), True


def plan_journal_lines(ledger, accounts, rows, check_active=True):
    """Resolve account codes and validate amounts at ledger precision for numbered rows."""
    results, lines = [], []
    debit_total = credit_total = Decimal(0)
    for line, row in rows:
        errors = []
        account = None
        raw = str(row.get("account_code") or "").strip().upper()
        if not raw:
            errors.append("Enter an account code.")
        else:
            account = accounts.get(raw)
            if not account:
                errors.append("No account in this company has this code.")
            elif check_active and not account.is_active:
                errors.append("This account is archived.")
        amounts = {}
        for side in ("debit", "credit"):
            value = row.get(side)
            value = "0" if value is None or not str(value).strip() else str(value).strip()
            try:
                amounts[side] = money(value, ledger.decimal_places)
            except ValidationError as error:
                errors.extend(f"{side.capitalize()}: {message}" for message in error.messages)
        if len(amounts) == 2 and (amounts["debit"] > 0) == (amounts["credit"] > 0):
            errors.append("Enter one positive debit or credit, with zero on the other side.")
        try:
            memo = text(str(row.get("memo") or ""), 500, "Line memo", False)
        except ValidationError as error:
            memo = ""
            errors.extend(error.messages)
        if not errors:
            debit_total += amounts["debit"]
            credit_total += amounts["credit"]
            lines.append(
                {
                    "account_id": str(account.pk),
                    "debit": format(amounts["debit"], "f"),
                    "credit": format(amounts["credit"], "f"),
                    "memo": memo,
                }
            )
        places = f".{ledger.decimal_places}f"
        results.append(
            {
                "line": line,
                "account_code": account.code if account else raw,
                "account_name": account.name if account else "",
                "debit": format(amounts["debit"], places) if "debit" in amounts else None,
                "credit": format(amounts["credit"], places) if "credit" in amounts else None,
                "memo": memo,
                "errors": errors,
            }
        )
    return results, lines, debit_total, credit_total


def company_accounts(company, rows):
    codes = {str(row.get("account_code") or "").strip().upper() for _, row in rows}
    return {
        account.code: account for account in Account.objects.filter(company=company, code__in=codes)
    }


def preview_journal_lines(actor, company_id, header, rows):
    """Summarize one journal file: resolved accounts, row errors, totals and balance."""
    with report_scope(actor, company_id):
        require_permission(actor, company_id, "finance.draft")
        company = get_object_or_404(Company.objects, pk=company_id, is_active=True)
        ledger = ledger_for(company)
        results, _, debit, credit = plan_journal_lines(
            ledger, company_accounts(company, rows), rows
        )
        header_errors = []
        if header.get("entry_date"):
            try:
                period_for(company, day(header["entry_date"]))
            except ValidationError as error:
                header_errors.extend(error.messages)
            except LedgerConflict as error:
                header_errors.append(str(error.detail))
        if header.get("description") is not None:
            try:
                text(header["description"], 1000, "Description")
            except ValidationError as error:
                header_errors.extend(error.messages)
        if header.get("reference"):
            try:
                text(header["reference"], 160, "Reference", False)
            except ValidationError as error:
                header_errors.extend(error.messages)
    return {
        "lines": results,
        "header_errors": header_errors,
        "currency": ledger.currency,
        "decimal_places": ledger.decimal_places,
        "debit_total": format(debit, f".{ledger.decimal_places}f"),
        "credit_total": format(credit, f".{ledger.decimal_places}f"),
        "balanced": debit == credit and debit > 0,
    }


@transaction.atomic
def import_journal(actor, company_id, client_token, header, rows):
    """Create one manual draft journal from account codes through the ordinary draft command."""
    company = lock(actor, company_id, "finance.draft")
    ledger = ledger_for(company)
    if not isinstance(rows, (list, tuple)) or not 2 <= len(rows) <= MAX_JOURNAL_IMPORT:
        raise ValidationError(f"Supply 2 to {MAX_JOURNAL_IMPORT} journal lines.")
    replay = JournalEntry.objects.filter(company=company, client_token=client_token).exists()
    numbered = list(enumerate(rows, 1))
    results, lines, _, _ = plan_journal_lines(
        ledger, company_accounts(company, numbered), numbered, check_active=not replay
    )
    if any(result["errors"] for result in results):
        raise ValidationError({"rows": problems(results)})
    values = {
        "entry_date": header["entry_date"],
        "description": header["description"],
        "reference": header.get("reference", ""),
        "lines": lines,
    }
    return save_journal(actor, company_id, values, client_token=client_token)
