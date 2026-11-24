import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.db import IntegrityError, connection, connections, transaction
from django.http import Http404

from accounting import payables
from accounting.models import PayableEntry
from accounting.payables import bills_with_balance, reverse, settle_credit
from accounting.services import LedgerConflict
from accounting.valuation import company_day
from foundation.access import save_role
from foundation.models import Membership
from foundation.tenancy import tenant_scope
from masters.models import Partner
from masters.services import save_master

from .test_payables import command, ledger_net, supplier_setup
from .test_supplier_matching import prefix_for, second_receipt
from .test_valuation import receive, return_stock

pytestmark = pytest.mark.django_db


def funded_credit(state):
    receipt = receive(state, "2")
    bill, _ = command(state, "bill", receipt, "20", "PAID-BILL")
    payment, _ = command(state, "payment", bill, "20", "BANK")
    returned = return_stock(state, receipt)
    credit, _ = command(state, "credit", returned, "12.35", "RETURN-CREDIT")
    return bill, payment, credit


def settle(state, bill, kind, amount, **fields):
    owner, company, *_ = state
    return settle_credit(owner, company.pk, kind, bill.pk, uuid.uuid4(), amount=amount, **fields)[0]


def test_supplier_credit_applies_across_bills_and_cash_refunds_reconcile(world, monkeypatch):
    state, setup = supplier_setup(world)
    owner, company, _, _, _, client, _, _ = state
    source, payment, credit = funded_credit(state)
    target, _ = command(state, "bill", second_receipt(world, state, "2"), "20", "DESTINATION")
    prefix = prefix_for(company)
    path = prefix + f"{source.pk}/credit-applications/"
    listed = client.get(path + "?search=dest")
    assert listed.status_code == 200, listed.data
    assert [(item["id"], item["outstanding"]) for item in listed.data["results"]] == [
        (str(target.pk), "20.0000")
    ]
    cutoff = company_day(company)
    monkeypatch.setattr(payables, "company_day", lambda company: cutoff + timedelta(days=1))
    body = {"target_id": str(target.pk), "client_token": str(uuid.uuid4()), "amount": "5"}
    response = client.post(path, body, format="json")
    assert response.status_code == 201, response.data
    data = response.data
    application = PayableEntry.objects.get(pk=data["id"])
    control = setup.payable_account_id
    assert list(application.journal.lines.values_list("account_id", "debit", "credit")) == [
        (control, 5, 0),
        (control, 0, 5),
    ]
    assert client.post(path, body, format="json").status_code == 200
    assert client.post(path, {**body, "amount": "6"}, format="json").status_code == 409
    assert ledger_net(setup.bank_account) == 20
    refunds = prefix + f"{source.pk}/refunds/"
    response = client.post(
        refunds,
        {"client_token": str(uuid.uuid4()), "reference": "BANK-REFUND", "amount": "7.35"},
        format="json",
    )
    assert response.status_code == 201, response.data
    refund = PayableEntry.objects.get(pk=response.data["id"])
    assert ledger_net(setup.bank_account) == Decimal("12.65")
    assert client.get(prefix + f"{source.pk}/").data["outstanding"] == "0.0000"
    assert client.get(prefix + f"{target.pk}/").data["outstanding"] == "15.0000"
    assert client.get(prefix + f"?bill_id={target.pk}").data["count"] == 2
    old = client.get(prefix + f"aging/?as_of={cutoff.isoformat()}").data["totals"]
    assert (old["current"], old["supplier_credits"], old["net"]) == ("20.0000", "12.3500", "7.6500")
    current = client.get(prefix + f"aging/?as_of={cutoff + timedelta(days=1)}").data
    assert (current["totals"]["net"], current["difference"]) == ("15.0000", "0.0000")
    with pytest.raises(LedgerConflict, match="funded by this bill"):
        reverse(owner, company.pk, payment.pk, uuid.uuid4(), "Unfunded")
    with pytest.raises(LedgerConflict, match="funded by this bill"):
        reverse(owner, company.pk, credit.pk, uuid.uuid4(), "Unfunded")
    with pytest.raises(LedgerConflict, match="applications"):
        reverse(owner, company.pk, target.pk, uuid.uuid4(), "Linked credits")
    for row in (refund, application, credit):
        reverse(owner, company.pk, row.pk, uuid.uuid4(), "Correct supplier entry")
    assert client.get(prefix + "summary/").data["difference"] == "0.0000"
    assert client.get(prefix + f"{target.pk}/").data["outstanding"] == "20.0000"
    assert ledger_net(setup.bank_account) == 20


def test_credit_requires_matching_supplier_available_amount_and_independent_grants(world):
    state, _ = supplier_setup(world)
    owner, company, _, _, order, client, _, _ = state
    source, _, _ = funded_credit(state)
    target_receipt = second_receipt(world, state, "2")
    target, _ = command(state, "bill", target_receipt, "5", "DESTINATION")
    partner = save_master(
        Partner,
        owner,
        company.pk,
        {"code": "OTHER-SUP", "name": "Other supplier", "is_supplier": True},
    )
    order.supplier_id = partner.pk
    other, _ = command(state, "bill", second_receipt(world, state, "1"), "20", "OTHER-BILL")
    with pytest.raises(Http404):
        settle(state, source, "apply_credit", "1", target_id=other.pk)
    with pytest.raises(LedgerConflict, match="destination bill balance"):
        settle(state, source, "apply_credit", "6", target_id=target.pk)
    return_stock(state, target_receipt)
    with pytest.raises(LedgerConflict, match="pending return credits"):
        settle(state, source, "apply_credit", "5", target_id=target.pk)

    role = save_role(
        owner, company.pk, "Payment clerk", ["finance.read", "payables.read", "payables.pay"]
    )
    Membership.objects.filter(user=world[1], company=company).update(custom_role=role)
    client.force_login(world[1])
    prefix = prefix_for(company) + str(source.pk)
    assert client.get(prefix + "/credit-applications/").status_code == 403
    assert (
        client.post(
            prefix + "/refunds/",
            {"client_token": str(uuid.uuid4()), "amount": "1", "reference": "REFUND"},
            format="json",
        ).status_code
        == 403
    )


def test_application_funding_cannot_be_reversed_until_downstream_refund_is_reversed(world):
    state, _ = supplier_setup(world)
    owner, company, *_ = state
    source, _, _ = funded_credit(state)
    receipt = second_receipt(world, state, "2")
    target, _ = command(state, "bill", receipt, "10", "DESTINATION")
    application = settle(state, source, "apply_credit", "10", target_id=target.pk)
    returned = return_stock(state, receipt)
    command(state, "credit", returned, "10", "DESTINATION-CREDIT")
    refund = settle(state, target, "refund", "10", reference="REFUND")
    with pytest.raises(LedgerConflict, match="funded by this bill"):
        reverse(owner, company.pk, application.pk, uuid.uuid4(), "Correct credit allocation")
    reverse(owner, company.pk, refund.pk, uuid.uuid4(), "Void refund")
    reverse(owner, company.pk, application.pk, uuid.uuid4(), "Correct credit allocation")
    assert bills_with_balance(company.pk).get(pk=target.pk).outstanding == 0


@pytest.mark.django_db(transaction=True)
def test_postgres_supplier_application_rejects_a_balanced_journal_on_wrong_account(
    world, runtime_role, monkeypatch
):
    state, setup = supplier_setup(world)
    owner, company, *_ = state
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        source, _, _ = funded_credit(state)
        target, _ = command(state, "bill", second_receipt(world, state, "2"), "20", "DESTINATION")
        monkeypatch.setattr(
            payables,
            "journal_lines",
            lambda row, clearing: [
                (setup.bank_account_id, row.amount),
                (setup.bank_account_id, -row.amount),
            ],
        )
        with (
            pytest.raises(IntegrityError, match="equal payable control entries"),
            transaction.atomic(),
        ):
            settle(state, source, "apply_credit", "5", target_id=target.pk)
        assert not PayableEntry.objects.filter(kind="apply_credit").exists()
        assert bills_with_balance(company.pk).get(pk=source.pk).outstanding == Decimal("-12.35")


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_refund_and_application_cannot_use_same_credit(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL company locks")
    state, _ = supplier_setup(world)
    owner, company, *_ = state
    source, _, _ = funded_credit(state)
    target, _ = command(state, "bill", second_receipt(world, state, "2"), "20", "DESTINATION")
    gate = Barrier(2)

    def submit(kind):
        try:
            with tenant_scope(owner, company.tenant_id):
                gate.wait(timeout=10)
                fields = (
                    {"target_id": target.pk} if kind == "apply_credit" else {"reference": "REFUND"}
                )
                settle(state, source, kind, "8", **fields)
                return "settled"
        except LedgerConflict:
            return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, ["apply_credit", "refund"])) == ["conflict", "settled"]
    assert bills_with_balance(company.pk).get(pk=source.pk).outstanding == Decimal("-4.35")
