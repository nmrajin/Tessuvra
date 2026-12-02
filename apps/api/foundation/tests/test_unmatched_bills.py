import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from rest_framework.exceptions import PermissionDenied

from accounting import payables
from accounting.models import JournalEntry, PayableEntry
from accounting.payables import post_unmatched_bill, reverse
from accounting.services import LedgerConflict, save_account, set_period_state
from accounting.settlements import write_journal
from accounting.valuation import company_day
from foundation.access import change_member, save_role
from foundation.models import AuditEvent, Membership
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import tenant_scope
from masters.models import Partner
from masters.services import save_master

from .test_payables import command, ledger_net, supplier_setup
from .test_supplier_credit_settlement import funded_credit, settle
from .test_supplier_matching import prefix_for, second_receipt
from .test_valuation import return_stock

pytestmark = pytest.mark.django_db


def expense_account(state, code="EXP-1", **overrides):
    owner, company, *_ = state
    values = {"code": code, "name": "Office costs", "kind": "expense", "is_active": True}
    return save_account(owner, company.pk, {**values, **overrides})


def unmatched(state, account, reference="UNM-1", amount="40", token=None, **fields):
    owner, company, _, _, order, *_ = state
    return post_unmatched_bill(
        owner,
        company.pk,
        token or uuid.uuid4(),
        fields.pop("supplier_id", order.supplier_id),
        reference,
        amount,
        fields.pop("due_date", company_day(company) + timedelta(days=10)),
        account.pk,
        **fields,
    )


def body_for(state, account, **overrides):
    _, company, _, _, order, *_ = state
    return {
        "client_token": str(uuid.uuid4()),
        "supplier_id": str(order.supplier_id),
        "reference": "unm-api",
        "amount": "40.00",
        "due_date": str(company_day(company) + timedelta(days=10)),
        "expense_account_id": str(account.pk),
        **overrides,
    }


def test_unmatched_bill_posts_expense_against_payable_control(world):
    state, setup = supplier_setup(world)
    owner, company, _, _, order, client, _, _ = state
    account = expense_account(state)
    bill, created = unmatched(state, account, note="Courier")
    assert created and bill.receipt_id is None and bill.opening_id is None
    assert (bill.accrual, bill.service_cost, bill.has_matches) == (0, 0, False)
    assert bill.expense_account_id == account.pk and bill.reference == "UNM-1"
    assert bill.journal.status == "posted" and bill.journal.origin == "payable"
    lines = list(
        bill.journal.lines.order_by("position").values_list("account_id", "debit", "credit")
    )
    assert lines == [(account.pk, 40, 0), (setup.payable_account_id, 0, 40)]
    assert ledger_net(setup.payable_account) == Decimal("40")
    assert ledger_net(account) == Decimal("-40")
    event = AuditEvent.objects.get(action="payables.posted", object_id=str(bill.pk))
    assert event.metadata["kind"] == "bill" and event.metadata["amount"] == "40"
    detail = client.get(prefix_for(company) + f"{bill.pk}/").json()
    assert detail["expense_account"]["code"] == "EXP-1"
    assert detail["receipt_id"] is None and detail["outstanding"] == "40.0000"
    assert client.get(prefix_for(company) + "summary/").json()["difference"] == "0.0000"


def test_unmatched_bill_rejects_invalid_accounts_amounts_and_suppliers(world):
    state, setup = supplier_setup(world)
    owner, company, _, _, order, _, _, period = state
    account = expense_account(state)
    inactive = expense_account(state, "EXP-OFF", is_active=False)
    revenue = save_account(
        owner, company.pk, {"code": "REV-1", "name": "Sales", "kind": "income", "is_active": True}
    )
    for bad in (inactive, revenue, setup.payable_account, setup.bank_account):
        with pytest.raises(ValidationError, match="expense account"):
            unmatched(state, bad)
    stranger = save_master(
        Partner,
        owner,
        company.pk,
        {"code": "CUST", "name": "Customer", "is_supplier": False, "is_customer": True},
    )
    with pytest.raises(ValidationError, match="active supplier"):
        unmatched(state, account, supplier_id=stranger.pk)
    with pytest.raises(ValidationError, match="active supplier"):
        unmatched(state, account, supplier_id=uuid.uuid4())
    for amount in ("0", "-5", "1.001", "abc"):
        with pytest.raises(ValidationError):
            unmatched(state, account, amount=amount)
    set_period_state(owner, company.pk, period.pk, 1, True, "Period closed")
    with pytest.raises(LedgerConflict, match="open accounting period"):
        unmatched(state, account)
    assert not PayableEntry.objects.exists()
    assert not JournalEntry.objects.filter(origin="payable").exists()
    set_period_state(owner, company.pk, period.pk, 2, False, "Accounting correction")
    Partner.objects.filter(pk=order.supplier_id).update(is_active=False)
    with pytest.raises(ValidationError, match="active supplier"):
        unmatched(state, account)
    Partner.objects.filter(pk=order.supplier_id).update(is_active=True)
    assert unmatched(state, account)[1]


def test_unmatched_bill_needs_its_own_grant_and_enabled_finance(world):
    state, _ = supplier_setup(world)
    owner, company, _, _, order, client, _, _ = state
    _, member, *_ = world
    account = expense_account(state)
    path = prefix_for(company) + "unmatched-bills/"
    membership = Membership.objects.get(company=company, user=member)
    grants = ["finance.read", "payables.read", "payables.post"]
    role = save_role(owner, company.pk, "Biller", grants)
    change_member(owner, company.pk, membership.pk, "member", role.pk, True)
    client.force_login(member)
    denied = client.post(path, body_for(state, account), format="json")
    assert denied.status_code == 403
    assert not PayableEntry.objects.exists()
    role = save_role(owner, company.pk, "Biller", [*grants, "payables.post_unmatched"], role.pk)
    created = client.post(path, body_for(state, account), format="json")
    assert created.status_code == 201, created.data
    with override_settings(ERP_REQUIRE_ADMIN_MFA=True):
        blocked = client.post(path, body_for(state, account, reference="mfa"), format="json")
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "mfa_enrollment_required"
    client.force_login(owner)
    revision = current_revision(company)
    payload = {**revision.payload, "modules": ["purchasing"]}
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    with pytest.raises(PermissionDenied):
        unmatched(state, account, reference="UNM-OFF")
    assert (
        client.post(path, body_for(state, account, reference="x"), format="json").status_code == 403
    )


def test_unmatched_bill_retry_and_duplicate_reference(world):
    state, _ = supplier_setup(world)
    owner, company, _, _, order, client, _, _ = state
    account = expense_account(state)
    path = prefix_for(company) + "unmatched-bills/"
    body = body_for(state, account)
    first = client.post(path, body, format="json")
    assert first.status_code == 201, first.data
    replay = client.post(path, body, format="json")
    assert replay.status_code == 200 and replay.data["id"] == first.data["id"]
    assert client.post(path, {**body, "amount": "41.00"}, format="json").status_code == 409
    assert client.post(path, {**body, "reference": "other"}, format="json").status_code == 409
    duplicate = client.post(path, body_for(state, account), format="json")
    assert duplicate.status_code == 409, duplicate.data
    assert PayableEntry.objects.count() == 1
    other = body_for(state, account, reference="UNM-API-2", amount="1.0001")
    assert client.post(path, other, format="json").status_code == 400
    # A reversed reference can be used again.
    reverse(owner, company.pk, first.data["id"], uuid.uuid4(), "Entered twice")
    assert client.post(path, body_for(state, account), format="json").status_code == 201


def test_unmatched_bill_partial_and_full_payment_aging_and_reconciliation(world):
    state, setup = supplier_setup(world)
    owner, company, _, _, _, client, _, _ = state
    account = expense_account(state)
    today = company_day(company)
    bill, _ = unmatched(state, account, due_date=today - timedelta(days=35))
    command(state, "payment", bill, "15", "PAY-1")
    prefix = prefix_for(company)
    assert client.get(prefix + f"{bill.pk}/").json()["outstanding"] == "25.0000"
    with pytest.raises(LedgerConflict, match="exceeds"):
        command(state, "payment", bill, "25.01", "PAY-X")
    report = client.get(prefix + "aging/", {"as_of": today}).json()
    assert (
        report["totals"]["overdue_31_60"] == "25.0000" and report["totals"]["current"] == "0.0000"
    )
    assert report["ledger_total"] == "25.0000" and report["difference"] == "0.0000"
    command(state, "payment", bill, "25", "PAY-2")
    assert client.get(prefix + f"{bill.pk}/").json()["outstanding"] == "0.0000"
    assert client.get(prefix + "aging/", {"as_of": today}).json()["count"] == 0
    summary = client.get(prefix + "summary/").json()
    assert summary["total"] == "0.0000" and summary["difference"] == "0.0000"
    assert ledger_net(setup.bank_account) == Decimal("40")


def test_credit_applies_to_unmatched_bill_but_credit_notes_and_refunds_do_not(world):
    state, setup = supplier_setup(world)
    owner, company, _, _, _, client, _, _ = state
    account = expense_account(state)
    source, _, _ = funded_credit(state)
    target, _ = unmatched(state, account, amount="30")
    application = settle(state, source, "apply_credit", "10", target_id=target.pk)
    assert application.target_bill_id == target.pk
    assert client.get(prefix_for(company) + f"{target.pk}/").json()["outstanding"] == "20.0000"
    assert client.get(prefix_for(company) + f"{source.pk}/").json()["outstanding"] == "-2.3500"
    with pytest.raises(LedgerConflict, match="exceeds"):
        settle(state, target, "refund", "1", reference="REF-1")
    with pytest.raises(LedgerConflict, match="exceeds"):
        settle(state, target, "apply_credit", "1", target_id=source.pk)
    receipt = second_receipt(world, state, "2")
    returned = return_stock(state, receipt)
    with pytest.raises(LedgerConflict, match="supplier bill before"):
        command(state, "credit", returned, "5", "NOTE-UNM")
    assert ledger_net(setup.payable_account) == Decimal("17.65")
    assert client.get(prefix_for(company) + "summary/").json()["difference"] == "0.0000"


def test_unmatched_bill_reversal_is_settlement_first_and_exact(world):
    state, setup = supplier_setup(world)
    owner, company, *_ = state
    account = expense_account(state)
    bill, _ = unmatched(state, account)
    payment, _ = command(state, "payment", bill, "10", "PAY-1")
    with pytest.raises(LedgerConflict, match="before reversing the bill"):
        reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Wrong supplier")
    reverse(owner, company.pk, payment.pk, uuid.uuid4(), "Payment bounced")
    token = uuid.uuid4()
    reversal, created = reverse(owner, company.pk, bill.pk, token, "Wrong supplier")
    assert created and reversal.reverses_id == bill.pk and reversal.expense_account_id == account.pk
    assert reversal.journal.reverses_id == bill.journal_id and reversal.journal.status == "posted"
    assert sorted(reversal.journal.lines.values_list("account_id", "debit", "credit")) == sorted(
        [(account.pk, 0, 40), (setup.payable_account_id, 40, 0)]
    )
    assert reverse(owner, company.pk, bill.pk, token, "Wrong supplier") == (reversal, False)
    assert ledger_net(setup.payable_account) == 0 and ledger_net(account) == 0


def test_postgres_guards_reject_wrong_expense_accounts_and_journals(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guard functions are required.")
    state, setup = supplier_setup(world)
    owner, company, _, _, order, *_ = state
    account = expense_account(state)
    wrong_expense = expense_account(state, "EXP-WRONG")
    ledger = payables.ledger_for(company)

    def row(expense, reference):
        return PayableEntry(
            company=company,
            setup=setup,
            supplier=order.supplier,
            supplier_name=order.supplier.name,
            expense_account=expense,
            kind="bill",
            reference=reference,
            amount=Decimal("5"),
            due_date=company_day(company),
            client_token=uuid.uuid4(),
            creation_hash="x",
            created_by=owner,
        )

    def attempt(entry, signed):
        with transaction.atomic():
            write_journal(
                owner,
                company,
                ledger,
                company_day(company),
                entry,
                origin="payable",
                description="direct",
                signed=signed,
                source=None,
            )

    control = setup.payable_account_id
    for bad_account in (setup.payable_account, setup.bank_account):
        with pytest.raises(IntegrityError, match="Invalid unmatched supplier bill account"):
            attempt(row(bad_account, "BAD-ACC"), [(bad_account.pk, 5), (control, -5)])
    with pytest.raises(IntegrityError, match="Unmatched supplier bill journal requires"):
        attempt(row(account, "BAD-JOURNAL"), [(wrong_expense.pk, 5), (control, -5)])
    with pytest.raises(IntegrityError, match="Unmatched supplier bill journal requires"):
        attempt(row(account, "BAD-AMOUNT"), [(account.pk, 4), (control, -4)])
    assert not PayableEntry.objects.exists()
    attempt(row(account, "GOOD"), [(account.pk, 5), (control, -5)])
    assert PayableEntry.objects.get().expense_account_id == account.pk
    with pytest.raises(IntegrityError), transaction.atomic():
        PayableEntry.objects.filter(reference="GOOD").update(amount=6)


@pytest.mark.django_db(transaction=True)
def test_postgres_unmatched_bills_work_under_runtime_role(world, runtime_role):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL runtime-role/RLS verification is required.")
    state, setup = supplier_setup(world)
    owner, company, *_ = state
    account = expense_account(state)
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        bill, _ = unmatched(state, account)
        payment, _ = command(state, "payment", bill, "10", "PAY-RLS")
        with pytest.raises(IntegrityError), transaction.atomic():
            PayableEntry.objects.filter(pk=bill.pk).update(amount=9)
        reverse(owner, company.pk, payment.pk, uuid.uuid4(), "Payment bounced")
        reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Wrong supplier")
        assert ledger_net(setup.payable_account) == 0
