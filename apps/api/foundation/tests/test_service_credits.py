"""Customer service credits: a credit note against one open invoice, with no stock return."""

from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import override_settings

from accounting import receivables as commands
from accounting.models import Account, JournalEntry, ReceivableEntry
from accounting.receivables import post, post_service_credit, reverse, write_entry
from accounting.services import (
    LedgerConflict,
    ledger_for,
    period_for,
    save_account,
    set_period_state,
)
from accounting.valuation import company_day
from foundation.access import change_member, save_role
from foundation.models import AuditEvent, Membership
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import runtime_role_is_safe, tenant_scope

from .test_receivables import prefix, prepared
from .test_receivables_opening import imported
from .test_valuation import net

pytestmark = pytest.mark.django_db


def account(actor, company, code="ALLOW", kind="expense", **fields):
    return save_account(
        actor,
        company.pk,
        {"code": code, "name": code.title(), "kind": kind, "is_active": True, **fields},
    )


def live_state(world):
    actor, company, delivery, setup, client = prepared(world)
    invoice, _ = post(
        actor, company.pk, "invoice", delivery.pk, uuid4(), due_date=company_day(company)
    )
    return actor, company, setup, invoice, client


def opening_state(world):
    actor, company, _, setup, _, docs, client = imported(world)
    return actor, company, setup, docs["INV-1"], client


def credit(actor, company, invoice, target, amount="12.50", token=None, note="Late delivery"):
    return post_service_credit(
        actor,
        company.pk,
        invoice.pk,
        token or uuid4(),
        amount=amount,
        account_id=target.pk,
        note=note,
    )


def body(invoice, target, **changes):
    return {
        "client_token": str(uuid4()),
        "invoice_id": str(invoice.pk),
        "amount": "12.50",
        "account_id": str(target.pk),
        "note": "Late delivery",
        **changes,
    }


def endpoint(company):
    return prefix(company) + "receivables/service-credits/"


def outstanding(client, company, row):
    return client.get(prefix(company) + f"receivables/{row.pk}/").json()["outstanding"]


def reports_agree(client, company):
    root = prefix(company) + "receivables/"
    summary = client.get(root + "summary/").json()
    aging = client.get(root + "aging/", {"as_of": company_day(company)}).json()
    assert summary["difference"] == "0.0000" and summary["total"] == summary["ledger_total"]
    assert aging["difference"] == "0.0000" and aging["totals"]["net"] == aging["ledger_total"]
    return summary


def test_service_credit_reduces_a_fulfillment_invoice_and_keeps_reports_in_balance(world):
    actor, company, setup, invoice, client = live_state(world)
    allowance = account(actor, company)
    row, created = credit(actor, company, invoice, allowance)
    assert created and row.kind == "service_credit" and row.reference.startswith("CN-")
    assert row.invoice_id == invoice.pk and row.fulfillment_id == invoice.fulfillment_id
    assert row.service_account_id == allowance.pk and row.stock_return_id is None
    assert row.journal.status == "posted" and row.journal.origin == "receivable"
    assert row.journal.entry_date == company_day(company)
    lines = list(
        row.journal.lines.order_by("position").values_list("account_id", "debit", "credit")
    )
    assert lines == [
        (allowance.pk, Decimal("12.50"), 0),
        (setup.receivable_account_id, 0, Decimal("12.50")),
    ]
    assert outstanding(client, company, invoice) == "27.5000"
    event = AuditEvent.objects.get(action="receivables.posted", object_id=str(row.pk))
    assert event.metadata["kind"] == "service_credit" and event.metadata["amount"] == "12.50"
    detail = client.get(prefix(company) + f"receivables/{row.pk}/").json()
    assert detail["service_account"]["code"] == "ALLOW" and detail["invoice_id"] == str(invoice.pk)
    assert reports_agree(client, company)["total"] == "27.5000"
    listed = client.get(prefix(company) + "receivables/", {"invoice_id": invoice.pk}).json()
    assert [item["id"] for item in listed["results"]] == [str(row.pk)]

    over = post(
        actor, company.pk, "collection", invoice.pk, uuid4(), reference="LATE", amount="27.50"
    )
    assert over[1] and outstanding(client, company, invoice) == "0.0000"
    reports_agree(client, company)


def test_collection_after_a_service_credit_is_limited_to_the_remaining_balance(world):
    actor, company, _, invoice, client = live_state(world)
    credit(actor, company, invoice, account(actor, company), "15")
    path = prefix(company) + f"receivables/{invoice.pk}/collections/"
    too_much = {"client_token": str(uuid4()), "amount": "25.01", "reference": "TOO-MUCH"}
    assert client.post(path, too_much, format="json").status_code == 409
    exact = {"client_token": str(uuid4()), "amount": "25", "reference": "EXACT"}
    assert client.post(path, exact, format="json").status_code == 201
    assert outstanding(client, company, invoice) == "0.0000"
    assert (
        client.post(
            endpoint(company),
            body(invoice, account(actor, company, "X2", "income"), amount="0.01"),
            format="json",
        ).status_code
        == 409
    )


def test_service_credit_applies_to_an_opening_invoice(world):
    actor, company, setup, invoice, client = opening_state(world)
    allowance = account(actor, company, "OPEN-ALLOW", "income")
    row, _ = credit(actor, company, invoice, allowance, "10")
    assert row.fulfillment_id is None and row.opening_id is None
    assert row.customer_id == invoice.customer_id and row.customer_name == invoice.customer_name
    assert net(row.journal, allowance.pk) == Decimal("10")
    assert net(row.journal, setup.receivable_account_id) == Decimal("-10")
    assert outstanding(client, company, invoice) == "50.0000"
    reports_agree(client, company)
    api = client.post(endpoint(company), body(invoice, allowance, amount="50"), format="json")
    assert api.status_code == 201, api.data
    assert outstanding(client, company, invoice) == "0.0000"
    again = client.post(endpoint(company), body(invoice, allowance, amount="0.01"), format="json")
    assert again.status_code == 409
    reports_agree(client, company)


def test_service_credit_accepts_the_revenue_mapping_but_not_control_accounts(world):
    actor, company, setup, invoice, client = live_state(world)
    allowed, _ = credit(actor, company, invoice, setup.revenue_account, "1")
    assert allowed.service_account_id == setup.revenue_account_id
    inactive = account(actor, company, "OLD", is_active=False)
    asset = account(actor, company, "CASH-2", "asset")
    equity = account(actor, company, "EQ", "equity")
    for bad in (setup.receivable_account, setup.bank_account, inactive, asset, equity):
        with pytest.raises(ValidationError, match="revenue or expense account"):
            credit(actor, company, invoice, bad, "1")
    with pytest.raises(ValidationError, match="revenue or expense account"):
        commands.post_service_credit(
            actor, company.pk, invoice.pk, uuid4(), amount="1", account_id=uuid4(), note="Gone"
        )
    assert ReceivableEntry.objects.filter(kind="service_credit").count() == 1


def test_service_credit_rejects_bad_amounts_documents_and_closed_periods(world):
    actor, company, setup, invoice, client = live_state(world)
    allowance = account(actor, company)
    with pytest.raises(LedgerConflict, match="outstanding invoice balance"):
        credit(actor, company, invoice, allowance, "40.01")
    for amount in ("0", "-1", "1.00001", "abc"):
        with pytest.raises(ValidationError):
            credit(actor, company, invoice, allowance, amount)
    for note in ("", "   "):
        with pytest.raises(ValidationError, match="reason"):
            credit(actor, company, invoice, allowance, note=note)
    over = client.post(endpoint(company), body(invoice, allowance, amount="40.01"), format="json")
    assert over.status_code == 409
    for amount in ("0", "1.00001"):
        bad = client.post(endpoint(company), body(invoice, allowance, amount=amount), format="json")
        assert bad.status_code == 400
    missing = client.post(endpoint(company), body(invoice, allowance, note=""), format="json")
    assert missing.status_code == 400
    unknown = client.post(endpoint(company), body(invoice, allowance, extra="x"), format="json")
    assert unknown.status_code == 400

    _, _, other, _, beta, _ = world
    with pytest.raises((Http404, ValidationError, LedgerConflict)):
        credit(other, beta, invoice, allowance)
    period = period_for(company, company_day(company))
    set_period_state(actor, company.pk, period.pk, period.version, True, "Period closed")
    with pytest.raises(LedgerConflict, match="open accounting period"):
        credit(actor, company, invoice, allowance, "1")
    period.refresh_from_db()
    set_period_state(actor, company.pk, period.pk, period.version, False, "Accounting correction")
    assert not ReceivableEntry.objects.filter(kind="service_credit").exists()
    assert not JournalEntry.objects.filter(
        origin="receivable", description__contains="service"
    ).exists()

    reverse(actor, company.pk, invoice.pk, uuid4(), "Raised in error")
    with pytest.raises(Http404):
        credit(actor, company, invoice, allowance, "1")
    assert (
        client.post(endpoint(company), body(invoice, allowance), format="json").status_code == 404
    )
    assert not ReceivableEntry.objects.filter(kind="service_credit").exists()


def test_service_credit_retry_replays_and_changed_content_conflicts(world):
    actor, company, _, invoice, client = live_state(world)
    allowance, other = account(actor, company), account(actor, company, "OTHER")
    first_body = body(invoice, allowance)
    first = client.post(endpoint(company), first_body, format="json")
    assert first.status_code == 201, first.data
    replay = client.post(endpoint(company), first_body, format="json")
    assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]
    for change in (
        {"amount": "12.51"},
        {"account_id": str(other.pk)},
        {"note": "Different reason"},
    ):
        assert (
            client.post(endpoint(company), {**first_body, **change}, format="json").status_code
            == 409
        )
    assert ReceivableEntry.objects.filter(kind="service_credit").count() == 1
    assert outstanding(client, company, invoice) == "27.5000"


def test_service_credit_reversal_restores_the_balance_and_orders_corrections(world):
    actor, company, setup, invoice, client = live_state(world)
    allowance = account(actor, company)
    row, _ = credit(actor, company, invoice, allowance)
    root = prefix(company) + "receivables/"
    blocked = client.post(
        root + f"{invoice.pk}/reverse/",
        {"client_token": str(uuid4()), "note": "Undo"},
        format="json",
    )
    assert blocked.status_code == 409
    with pytest.raises(LedgerConflict):
        reverse(actor, company.pk, invoice.pk, uuid4(), "Undo")
    undo = {"client_token": str(uuid4()), "note": "Credit raised in error"}
    reversed_row = client.post(root + f"{row.pk}/reverse/", undo, format="json")
    assert reversed_row.status_code == 201, reversed_row.data
    assert client.post(root + f"{row.pk}/reverse/", undo, format="json").status_code == 200
    again = {"client_token": str(uuid4()), "note": "Twice"}
    assert client.post(root + f"{row.pk}/reverse/", again, format="json").status_code == 409
    reversal = ReceivableEntry.objects.get(pk=reversed_row.json()["id"])
    assert reversal.reverses_id == row.pk and reversal.service_account_id == allowance.pk
    assert reversal.amount == row.amount and reversal.kind == "service_credit"
    assert net(reversal.journal, allowance.pk) == Decimal("-12.50")
    assert net(reversal.journal, setup.receivable_account_id) == Decimal("12.50")
    assert outstanding(client, company, invoice) == "40.0000"
    reports_agree(client, company)
    assert (
        client.post(
            endpoint(company), body(invoice, allowance, amount="40"), format="json"
        ).status_code
        == 201
    )


def test_service_credit_needs_its_own_grant_mfa_and_enabled_finance(world):
    actor, company, _, invoice, client = live_state(world)
    _, member, *_ = world
    allowance = account(actor, company)
    membership = Membership.objects.get(company=company, user=member)
    grants = ["finance.read", "receivables.read", "receivables.collect"]
    role = save_role(actor, company.pk, "Collector", grants)
    change_member(actor, company.pk, membership.pk, "member", role.pk, True)
    client.force_login(member)
    assert (
        client.post(endpoint(company), body(invoice, allowance), format="json").status_code == 403
    )
    assert not ReceivableEntry.objects.filter(kind="service_credit").exists()
    save_role(actor, company.pk, "Collector", [*grants, "receivables.service_credit"], role.pk)
    created = client.post(endpoint(company), body(invoice, allowance), format="json")
    assert created.status_code == 201, created.data
    with override_settings(ERP_REQUIRE_ADMIN_MFA=True):
        blocked = client.post(endpoint(company), body(invoice, allowance), format="json")
        assert blocked.status_code == 403 and blocked.json()["code"] == "mfa_enrollment_required"
    client.force_login(actor)
    revision = current_revision(company)
    publish_revision(
        actor,
        company.pk,
        create_draft(
            actor, company.pk, {**revision.payload, "modules": ["purchasing"]}, revision.version
        ).pk,
    )
    assert (
        client.post(endpoint(company), body(invoice, allowance), format="json").status_code == 403
    )
    with pytest.raises(Exception, match="disabled"):
        credit(actor, company, invoice, allowance, "1")


def forged_row(actor, company, invoice, target, amount="1", note="Forged"):
    return ReceivableEntry(
        company=company,
        setup=invoice.setup,
        fulfillment_id=invoice.fulfillment_id,
        customer_id=invoice.customer_id,
        customer_name=invoice.customer_name,
        invoice=invoice,
        service_account=target,
        kind="service_credit",
        reference="CN-FORGED",
        note=note,
        amount=Decimal(amount),
        client_token=uuid4(),
        creation_hash="forged",
        created_by=actor,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("source", ["live", "opening"])
def test_postgres_runtime_role_posts_reverses_and_stays_safe(world, runtime_role, source):
    actor, company, setup, invoice, client = (live_state if source == "live" else opening_state)(
        world
    )
    allowance = account(actor, company)
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        row, created = credit(actor, company, invoice, allowance, "5")
        assert created and row.service_account_id == allowance.pk
        undone, _ = reverse(actor, company.pk, row.pk, uuid4(), "Raised twice")
        assert undone.service_account_id == allowance.pk
        again, _ = credit(actor, company, invoice, allowance, "5")
        assert again.pk != row.pk and runtime_role_is_safe()
    with tenant_scope(actor, company.tenant_id):
        assert ReceivableEntry.objects.filter(kind="service_credit").count() == 3


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("source", ["live", "opening"])
def test_postgres_guards_reject_forged_accounts_amounts_and_reasons(world, runtime_role, source):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guards only.")
    actor, company, setup, invoice, _ = (live_state if source == "live" else opening_state)(world)
    ledger = ledger_for(company)
    day = company_day(company)
    good = account(actor, company)
    inactive = account(actor, company, "OFF", is_active=False)
    asset = account(actor, company, "CASH-X", "asset")
    foreign = Account.objects.create(
        company=world[4], code="FOREIGN", name="Foreign", kind="expense", updated_by=actor
    )
    cases = [
        (setup.receivable_account, "1", "Forged", "service credit reason or account"),
        (setup.bank_account, "1", "Forged", "service credit reason or account"),
        (asset, "1", "Forged", "service credit reason or account"),
        (inactive, "1", "Forged", "service credit reason or account"),
        (good, "1", "  ", "service credit reason or account"),
        (good, "1000", "Forged", "exceeds the invoice balance"),
        (foreign, "1", "Forged", None),
    ]
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        for target, amount, note, message in cases:
            row = forged_row(actor, company, invoice, target, amount, note)
            with pytest.raises(IntegrityError, match=message), transaction.atomic():
                write_entry(actor, company, ledger, day, row)
        assert not ReceivableEntry.objects.filter(kind="service_credit").exists()
        credited = forged_row(actor, company, invoice, good, "1")
        assert write_entry(actor, company, ledger, day, credited).journal.status == "posted"


@pytest.mark.django_db(transaction=True)
def test_postgres_journal_must_debit_the_stored_account_and_credit_receivables(
    world, runtime_role, monkeypatch
):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guards only.")
    actor, company, setup, invoice, _ = live_state(world)
    allowance = account(actor, company)
    real = commands.write_journal
    for drift in (setup.revenue_account_id, setup.bank_account_id):

        def drifted(*args, signed, drift=drift, **kwargs):
            moved = [
                (drift if candidate == allowance.pk else candidate, amount)
                for candidate, amount in signed
            ]
            return real(*args, signed=moved, **kwargs)

        monkeypatch.setattr(commands, "write_journal", drifted)
        with runtime_role(), tenant_scope(actor, company.tenant_id):
            with (
                pytest.raises(IntegrityError, match="does not match its source"),
                transaction.atomic(),
            ):
                credit(actor, company, invoice, allowance, "1")
    monkeypatch.setattr(commands, "write_journal", real)
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        assert credit(actor, company, invoice, allowance, "1")[1]
