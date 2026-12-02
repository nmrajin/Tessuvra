"""Supplier service credits: a credit note against one open supplier bill, with no stock return."""

import uuid
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import override_settings

from accounting import payables
from accounting.models import Account, JournalEntry, PayableEntry
from accounting.payables import post_service_credit, reverse, write_entry
from accounting.services import LedgerConflict, period_for, save_account, set_period_state
from accounting.valuation import company_day
from foundation.access import change_member, save_role
from foundation.models import AuditEvent, Membership
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import runtime_role_is_safe, tenant_scope

from .test_payables import command, ledger_net, supplier_setup
from .test_supplier_matching import allocation, matched_bill, prefix_for
from .test_supplier_opening import opening_values, post_opening_api
from .test_unmatched_bills import expense_account, unmatched
from .test_valuation import net, receive, return_stock

pytestmark = pytest.mark.django_db


def account(state, code="ALLOW", kind="expense", **fields):
    owner, company, *_ = state
    return save_account(
        owner,
        company.pk,
        {"code": code, "name": code.title(), "kind": kind, "is_active": True, **fields},
    )


def bill_state(world, source="receipt"):
    state, setup = supplier_setup(world)
    owner, company, _, _, order, client, *_ = state
    if source == "receipt":
        bill, _ = command(state, "bill", receive(state, "2"), "20", "BILL-1")
    elif source == "matched":
        receipt = receive(state, "2")
        bill = matched_bill(state, "BILL-M", "20", [allocation(receipt, "2")])
    elif source == "unmatched":
        bill, _ = unmatched(state, expense_account(state, "EXP-U"), amount="20")
    else:
        values = opening_values(state)
        values["control_total"] = values["invoices"][0]["amount"] = "20"
        posted = post_opening_api(client, prefix_for(company) + "opening/", values)
        assert posted.status_code == 201, posted.data
        bill = PayableEntry.objects.get(opening_id=posted.data["id"])
    return state, setup, bill


def credit(state, bill, target, amount="12.50", reference="sc-1", token=None, note="Allowance"):
    owner, company, *_ = state
    return post_service_credit(
        owner,
        company.pk,
        bill.pk,
        token or uuid.uuid4(),
        reference=reference,
        amount=amount,
        account_id=target.pk,
        note=note,
    )


def body(bill, target, **changes):
    return {
        "client_token": str(uuid.uuid4()),
        "bill_id": str(bill.pk),
        "reference": "sc-api",
        "amount": "12.50",
        "account_id": str(target.pk),
        "note": "Allowance",
        **changes,
    }


def endpoint(company):
    return prefix_for(company) + "service-credits/"


def outstanding(client, company, row):
    return client.get(prefix_for(company) + f"{row.pk}/").json()["outstanding"]


def reports_agree(client, company):
    root = prefix_for(company)
    summary = client.get(root + "summary/").json()
    aging = client.get(root + "aging/", {"as_of": company_day(company)}).json()
    assert summary["difference"] == "0.0000" and summary["total"] == summary["ledger_total"]
    assert aging["difference"] == "0.0000" and aging["totals"]["net"] == aging["ledger_total"]
    return summary


@pytest.mark.parametrize("source", ["receipt", "matched", "unmatched", "opening"])
def test_service_credit_reduces_every_kind_of_bill_and_keeps_reports_in_balance(world, source):
    state, setup, bill = bill_state(world, source)
    owner, company, _, _, _, client, *_ = state
    allowance = account(state)
    row, created = credit(state, bill, allowance)
    assert created and row.kind == "service_credit" and row.reference == "SC-1"
    assert row.bill_id == bill.pk and row.receipt_id == bill.receipt_id
    assert row.service_account_id == allowance.pk and row.stock_return_id is None
    assert row.supplier_id == bill.supplier_id and row.supplier_name == bill.supplier_name
    assert row.journal.status == "posted" and row.journal.origin == "payable"
    assert row.journal.entry_date == company_day(company)
    lines = sorted(row.journal.lines.values_list("account_id", "debit", "credit"))
    assert lines == sorted(
        [
            (setup.payable_account_id, Decimal("12.50"), 0),
            (allowance.pk, 0, Decimal("12.50")),
        ]
    )
    assert outstanding(client, company, bill) == "7.5000"
    event = AuditEvent.objects.get(action="payables.posted", object_id=str(row.pk))
    assert event.metadata["kind"] == "service_credit" and event.metadata["amount"] == "12.50"
    detail = client.get(prefix_for(company) + f"{row.pk}/").json()
    assert detail["service_account"]["code"] == "ALLOW" and detail["bill_id"] == str(bill.pk)
    assert reports_agree(client, company)["total"] == "7.5000"
    listed = client.get(prefix_for(company), {"bill_id": bill.pk, "kind": "service_credit"}).json()
    assert [item["id"] for item in listed["results"]] == [str(row.pk)]

    with pytest.raises(LedgerConflict, match="outstanding supplier bill"):
        command(state, "payment", bill, "7.51", "PAY-OVER")
    payment, _ = command(state, "payment", bill, "7.50", "PAY-REST")
    assert payment and outstanding(client, company, bill) == "0.0000"
    reports_agree(client, company)
    with pytest.raises(LedgerConflict, match="outstanding"):
        credit(state, bill, allowance, "0.01", reference="sc-late")


def test_service_credit_accepts_revenue_and_service_mapping_but_not_control_accounts(world):
    state, setup, bill = bill_state(world)
    owner, company, *_, values, _ = state
    income = account(state, "INC", "income")
    row, _ = credit(state, bill, income, "1", reference="sc-income")
    assert row.service_account_id == income.pk
    assert credit(state, bill, setup.service_account, "1", reference="sc-service")[1]
    assert net(row.journal, income.pk) == Decimal("-1")
    inactive = account(state, "OLD", is_active=False)
    asset = account(state, "CASH-2", "asset")
    equity = account(state, "EQ", "equity")
    bad = [
        setup.payable_account,
        setup.bank_account,
        inactive,
        asset,
        equity,
        Account.objects.get(pk=values["inventory_account_id"]),
        Account.objects.get(pk=values["clearing_account_id"]),
        Account.objects.get(pk=values["issue_account_id"]),
        Account.objects.get(pk=values["variance_account_id"]),
    ]
    for index, target in enumerate(bad):
        with pytest.raises(ValidationError, match="revenue or expense account"):
            credit(state, bill, target, "1", reference=f"sc-bad-{index}")
    with pytest.raises(ValidationError, match="revenue or expense account"):
        post_service_credit(
            owner,
            company.pk,
            bill.pk,
            uuid.uuid4(),
            reference="sc-gone",
            amount="1",
            account_id=uuid.uuid4(),
            note="Gone",
        )
    assert PayableEntry.objects.filter(kind="service_credit").count() == 2


def test_service_credit_rejects_bad_requests_documents_periods_and_references(world):
    state, setup, bill = bill_state(world)
    owner, company, _, _, _, client, *_ = state
    allowance = account(state)
    with pytest.raises(LedgerConflict, match="outstanding supplier bill balance"):
        credit(state, bill, allowance, "20.01")
    for amount in ("0", "-1", "1.00001", "abc"):
        with pytest.raises(ValidationError):
            credit(state, bill, allowance, amount, reference="sc-bad")
    for note in ("", "   "):
        with pytest.raises(ValidationError, match="reason"):
            credit(state, bill, allowance, note=note, reference="sc-note")
    for reference in ("", "   "):
        with pytest.raises(ValidationError):
            credit(state, bill, allowance, reference=reference)
    over = client.post(endpoint(company), body(bill, allowance, amount="20.01"), format="json")
    assert over.status_code == 409
    for change in ({"amount": "0"}, {"amount": "1.00001"}, {"note": ""}, {"reference": ""}):
        bad = client.post(endpoint(company), body(bill, allowance, **change), format="json")
        assert bad.status_code == 400
    unknown = client.post(endpoint(company), body(bill, allowance, extra="x"), format="json")
    assert unknown.status_code == 400

    _, _, other, _, beta, _ = world
    with pytest.raises((Http404, ValidationError, LedgerConflict)):
        post_service_credit(
            other,
            beta.pk,
            bill.pk,
            uuid.uuid4(),
            reference="sc-x",
            amount="1",
            account_id=allowance.pk,
            note="Other company",
        )
    first, _ = credit(state, bill, allowance, "1", reference="dup")
    with pytest.raises(LedgerConflict, match="already been recorded"):
        credit(state, bill, allowance, "1", reference="DUP")
    duplicate = client.post(
        endpoint(company), body(bill, allowance, reference="Dup"), format="json"
    )
    assert duplicate.status_code == 409
    reverse(owner, company.pk, first.pk, uuid.uuid4(), "Entered twice")
    assert credit(state, bill, allowance, "1", reference="dup")[1]

    period = period_for(company, company_day(company))
    set_period_state(owner, company.pk, period.pk, period.version, True, "Period closed")
    with pytest.raises(LedgerConflict, match="open accounting period"):
        credit(state, bill, allowance, "1", reference="sc-closed")
    period.refresh_from_db()
    set_period_state(owner, company.pk, period.pk, period.version, False, "Accounting correction")
    assert PayableEntry.objects.filter(kind="service_credit").count() == 3
    assert not JournalEntry.objects.filter(reference="SC-CLOSED").exists()


def test_service_credit_is_blocked_by_a_pending_supplier_return(world):
    state, setup, bill = bill_state(world)
    owner, company, _, _, _, client, *_ = state
    allowance = account(state)
    receipt = bill.receipt
    return_stock(state, receipt)
    with pytest.raises(LedgerConflict, match="credit notes for active supplier returns"):
        credit(state, bill, allowance, "1")


def test_service_credit_on_a_reversed_bill_is_not_found(world):
    state, setup, bill = bill_state(world, "unmatched")
    _, _, _, _, _, client, *_ = state
    owner, company, *_ = state
    allowance = account(state)
    reversal, _ = reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Wrong supplier")
    assert reversal
    with pytest.raises(Http404):
        credit(state, bill, allowance, "1")
    missing = client.post(endpoint(company), body(bill, allowance), format="json")
    assert missing.status_code == 404
    assert not PayableEntry.objects.filter(kind="service_credit").exists()


def test_service_credit_retry_replays_and_changed_content_conflicts(world):
    state, setup, bill = bill_state(world)
    owner, company, _, _, _, client, *_ = state
    allowance, other = account(state), account(state, "OTHER")
    first_body = body(bill, allowance)
    first = client.post(endpoint(company), first_body, format="json")
    assert first.status_code == 201, first.data
    assert first.json()["reference"] == "SC-API"
    replay = client.post(endpoint(company), first_body, format="json")
    assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]
    for change in (
        {"amount": "12.51"},
        {"account_id": str(other.pk)},
        {"note": "Different reason"},
        {"reference": "sc-other"},
    ):
        changed = client.post(endpoint(company), {**first_body, **change}, format="json")
        assert changed.status_code == 409
    assert PayableEntry.objects.filter(kind="service_credit").count() == 1
    assert outstanding(client, company, bill) == "7.5000"


def test_service_credit_reversal_restores_the_balance_and_orders_corrections(world):
    state, setup, bill = bill_state(world)
    owner, company, _, _, _, client, *_ = state
    allowance = account(state)
    row, _ = credit(state, bill, allowance)
    root = prefix_for(company)
    blocked = client.post(
        root + f"{bill.pk}/reverse/",
        {"client_token": str(uuid.uuid4()), "note": "Undo"},
        format="json",
    )
    assert blocked.status_code == 409
    with pytest.raises(LedgerConflict, match="before reversing the bill"):
        reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Undo")
    undo = {"client_token": str(uuid.uuid4()), "note": "Credit raised in error"}
    reversed_row = client.post(root + f"{row.pk}/reverse/", undo, format="json")
    assert reversed_row.status_code == 201, reversed_row.data
    assert client.post(root + f"{row.pk}/reverse/", undo, format="json").status_code == 200
    again = {"client_token": str(uuid.uuid4()), "note": "Twice"}
    assert client.post(root + f"{row.pk}/reverse/", again, format="json").status_code == 409
    reversal = PayableEntry.objects.get(pk=reversed_row.json()["id"])
    assert reversal.reverses_id == row.pk and reversal.service_account_id == allowance.pk
    assert reversal.amount == row.amount and reversal.kind == "service_credit"
    assert net(reversal.journal, allowance.pk) == Decimal("12.50")
    assert net(reversal.journal, setup.payable_account_id) == Decimal("-12.50")
    assert outstanding(client, company, bill) == "20.0000"
    assert reports_agree(client, company)["total"] == "20.0000"
    assert ledger_net(allowance) == 0
    paid, _ = command(state, "payment", bill, "20", "PAY-ALL")
    assert paid
    reverse(owner, company.pk, paid.pk, uuid.uuid4(), "Payment bounced")
    reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Wrong bill")
    assert ledger_net(setup.payable_account) == 0


def test_service_credit_needs_its_own_grant_mfa_and_enabled_finance(world):
    state, setup, bill = bill_state(world, "unmatched")
    owner, company, _, _, _, client, *_ = state
    _, member, *_ = world
    allowance = account(state)
    membership = Membership.objects.get(company=company, user=member)
    grants = ["finance.read", "payables.read", "payables.post", "payables.pay"]
    role = save_role(owner, company.pk, "Biller", grants)
    change_member(owner, company.pk, membership.pk, "member", role.pk, True)
    client.force_login(member)
    denied = client.post(endpoint(company), body(bill, allowance), format="json")
    assert denied.status_code == 403
    assert not PayableEntry.objects.filter(kind="service_credit").exists()
    save_role(owner, company.pk, "Biller", [*grants, "payables.service_credit"], role.pk)
    created = client.post(endpoint(company), body(bill, allowance, reference="a"), format="json")
    assert created.status_code == 201, created.data
    with override_settings(ERP_REQUIRE_ADMIN_MFA=True):
        mfa = client.post(endpoint(company), body(bill, allowance, reference="b"), format="json")
        assert mfa.status_code == 403 and mfa.json()["code"] == "mfa_enrollment_required"
    client.force_login(owner)
    revision = current_revision(company)
    publish_revision(
        owner,
        company.pk,
        create_draft(
            owner, company.pk, {**revision.payload, "modules": ["purchasing"]}, revision.version
        ).pk,
    )
    off = client.post(endpoint(company), body(bill, allowance, reference="c"), format="json")
    assert off.status_code == 403
    with pytest.raises(Exception, match="disabled"):
        credit(state, bill, allowance, "1", reference="d")


def forged_row(state, setup, bill, target, amount="1", note="Forged", reference="FORGED"):
    owner, company, *_ = state
    return PayableEntry(
        company=company,
        setup=setup,
        supplier_id=bill.supplier_id,
        supplier_name=bill.supplier_name,
        receipt_id=bill.receipt_id,
        bill=bill,
        service_account=target,
        kind="service_credit",
        reference=reference,
        note=note,
        amount=Decimal(amount),
        client_token=uuid.uuid4(),
        creation_hash="forged",
        created_by=owner,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("source", ["receipt", "opening"])
def test_postgres_runtime_role_posts_reverses_and_stays_safe(world, runtime_role, source):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL runtime-role/RLS verification is required.")
    state, setup, bill = bill_state(world, source)
    owner, company, *_ = state
    allowance = account(state)
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        row, created = credit(state, bill, allowance, "5")
        assert created and row.service_account_id == allowance.pk
        undone, _ = reverse(owner, company.pk, row.pk, uuid.uuid4(), "Raised twice")
        assert undone.service_account_id == allowance.pk
        again, _ = credit(state, bill, allowance, "5", reference="sc-2")
        assert again.pk != row.pk and runtime_role_is_safe()
    with tenant_scope(owner, company.tenant_id):
        assert PayableEntry.objects.filter(kind="service_credit").count() == 3
    assert ledger_net(allowance) == Decimal("5")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("source", ["receipt", "opening"])
def test_postgres_guards_reject_forged_accounts_amounts_and_reasons(world, runtime_role, source):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guards only.")
    state, setup, bill = bill_state(world, source)
    owner, company, *_, values, _ = state
    ledger = payables.ledger_for(company)
    day = company_day(company)
    good = account(state)
    inactive = account(state, "OFF", is_active=False)
    asset = account(state, "CASH-X", "asset")
    foreign = Account.objects.create(
        company=world[4], code="FOREIGN", name="Foreign", kind="expense", updated_by=owner
    )
    message = "service credit reason or account"
    cases = [
        (setup.payable_account, "1", "Forged", message),
        (setup.bank_account, "1", "Forged", message),
        (asset, "1", "Forged", message),
        (inactive, "1", "Forged", message),
        (Account.objects.get(pk=values["inventory_account_id"]), "1", "Forged", message),
        (Account.objects.get(pk=values["clearing_account_id"]), "1", "Forged", message),
        (Account.objects.get(pk=values["issue_account_id"]), "1", "Forged", message),
        (good, "1", "  ", message),
        (good, "1000", "Forged", "exceeds outstanding supplier bill balance"),
        (foreign, "1", "Forged", None),
    ]
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        for target, amount, note, expected in cases:
            row = forged_row(state, setup, bill, target, amount, note)
            with pytest.raises(IntegrityError, match=expected), transaction.atomic():
                write_entry(owner, company, ledger, day, row)
        assert not PayableEntry.objects.filter(kind="service_credit").exists()
        duplicate = forged_row(state, setup, bill, good, "1", reference="FORGED")
        assert write_entry(owner, company, ledger, day, duplicate).journal.status == "posted"
        again = forged_row(state, setup, bill, good, "1", reference="FORGED")
        with pytest.raises(IntegrityError, match="already posted"), transaction.atomic():
            write_entry(owner, company, ledger, day, again)
        wrong_kind = forged_row(state, setup, bill, good, "1", reference="WRONG")
        wrong_kind.kind = "payment"
        with pytest.raises(IntegrityError), transaction.atomic():
            write_entry(owner, company, ledger, day, wrong_kind)
        with pytest.raises(IntegrityError), transaction.atomic():
            PayableEntry.objects.filter(reference="FORGED").update(service_account=asset)


@pytest.mark.django_db(transaction=True)
def test_postgres_journal_must_credit_the_stored_account_and_debit_payable_control(
    world, runtime_role, monkeypatch
):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guards only.")
    state, setup, bill = bill_state(world, "unmatched")
    owner, company, *_ = state
    allowance = account(state)
    real = payables.write_journal
    for drift in (setup.service_account_id, setup.bank_account_id):

        def drifted(*args, signed, drift=drift, **kwargs):
            moved = [
                (drift if candidate == allowance.pk else candidate, amount)
                for candidate, amount in signed
            ]
            return real(*args, signed=moved, **kwargs)

        monkeypatch.setattr(payables, "write_journal", drifted)
        with runtime_role(), tenant_scope(owner, company.tenant_id):
            with (
                pytest.raises(IntegrityError, match="Service credit journal requires"),
                transaction.atomic(),
            ):
                credit(state, bill, allowance, "1", reference=f"sc-{drift}")
    monkeypatch.setattr(payables, "write_journal", real)
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        assert credit(state, bill, allowance, "1", reference="sc-ok")[1]
