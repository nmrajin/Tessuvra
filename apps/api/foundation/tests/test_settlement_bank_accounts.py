"""Supplier and customer settlements may name the cash or bank account they post to."""

import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction

from accounting import payables as payable_commands
from accounting import receivables as receivable_commands
from accounting.banking import import_statement, match_group, match_line
from accounting.models import Account, JournalLine, PayableEntry, ReceivableEntry, ReceivableSetup
from accounting.services import LedgerConflict, save_account
from accounting.valuation import company_day
from foundation.tenancy import runtime_role_is_safe, tenant_scope

from .test_collection_allocation import three_invoices
from .test_credit_settlement import paid_return
from .test_payables import command, supplier_setup
from .test_receivables import prefix
from .test_supplier_credit_settlement import funded_credit
from .test_supplier_matching import prefix_for
from .test_valuation import receive

pytestmark = pytest.mark.django_db

FLOWS = [
    "supplier_payment",
    "supplier_refund",
    "customer_collection",
    "allocated_collection",
    "customer_refund",
]


def cash_account(actor, company, code, **fields):
    return save_account(
        actor,
        company.pk,
        {"code": code, "name": code, "kind": "asset", "is_active": True, **fields},
    )


def debit_net(account_id):
    return sum(
        (line.debit - line.credit for line in JournalLine.objects.filter(account_id=account_id)),
        Decimal(0),
    )


def build(world, name):
    """Return one flow with a posting callable, an API callable and its account facts."""
    if name.startswith("supplier"):
        state, setup = supplier_setup(world)
        actor, company, _, _, _, client, values, _ = state
        controls = [
            setup.payable_account_id,
            setup.service_account_id,
            setup.variance_account_id,
            values["inventory_account_id"],
            values["clearing_account_id"],
        ]
        if name == "supplier_payment":
            bill, _ = command(state, "bill", receive(state), "12.35", "BILL")

            def call(token, bank=None, ref="PAY-1"):
                row, created = payable_commands.post(
                    actor,
                    company.pk,
                    "payment",
                    bill.pk,
                    token,
                    ref,
                    "1",
                    bank_account_id=bank,
                )
                return [row], created

            def api(token, bank, ref="PAY-API"):
                body = {
                    "kind": "payment",
                    "source_id": str(bill.pk),
                    "client_token": str(token),
                    "reference": ref,
                    "amount": "1",
                    "bank_account_id": str(bank),
                }
                return client.post(prefix_for(company), body, format="json")

            sign = -1
        else:
            source, _, _ = funded_credit(state)

            def call(token, bank=None, ref="REF-1"):
                row, created = payable_commands.settle_credit(
                    actor,
                    company.pk,
                    "refund",
                    source.pk,
                    token,
                    amount="1",
                    reference=ref,
                    bank_account_id=bank,
                )
                return [row], created

            def api(token, bank, ref="REF-API"):
                body = {
                    "client_token": str(token),
                    "amount": "1",
                    "reference": ref,
                    "bank_account_id": str(bank),
                }
                return client.post(
                    prefix_for(company) + f"{source.pk}/refunds/", body, format="json"
                )

            sign = 1
        model, default = PayableEntry, setup.bank_account_id
        reverse = payable_commands.reverse
    else:
        if name == "customer_refund":
            actor, company, invoice, _, _, client, mappings = paid_return(world)
            invoices = [invoice]
        else:
            actor, company, invoices, client, mappings = three_invoices(world)
            invoice = invoices[0]
        controls = [mappings["receivable_account_id"], mappings["revenue_account_id"]]
        if name == "customer_collection":

            def call(token, bank=None, ref="COL-1"):
                row, created = receivable_commands.post(
                    actor,
                    company.pk,
                    "collection",
                    invoice.pk,
                    token,
                    reference=ref,
                    amount="1",
                    bank_account_id=bank,
                )
                return [row], created

            def api(token, bank, ref="COL-API"):
                body = {
                    "client_token": str(token),
                    "reference": ref,
                    "amount": "1",
                    "bank_account_id": str(bank),
                }
                return client.post(
                    prefix(company) + f"receivables/{invoice.pk}/collections/", body, format="json"
                )

            sign = 1
        elif name == "allocated_collection":
            split = [{"invoice_id": str(row.pk), "amount": "1"} for row in invoices]

            def call(token, bank=None, ref="DEP-1"):
                rows, created = receivable_commands.collect_many(
                    actor,
                    company.pk,
                    token,
                    invoice.fulfillment.order.customer_id,
                    ref,
                    split,
                    bank_account_id=bank,
                )
                return list(rows), created

            def api(token, bank, ref="DEP-API"):
                body = {
                    "client_token": str(token),
                    "customer_id": str(invoice.fulfillment.order.customer_id),
                    "reference": ref,
                    "allocations": split,
                    "bank_account_id": str(bank),
                }
                return client.post(
                    prefix(company) + "receivables/collections/allocated/", body, format="json"
                )

            sign = 1
        else:

            def call(token, bank=None, ref="CREF-1"):
                row, created = receivable_commands.settle_credit(
                    actor,
                    company.pk,
                    "refund",
                    invoice.pk,
                    token,
                    amount="1",
                    reference=ref,
                    bank_account_id=bank,
                )
                return [row], created

            def api(token, bank, ref="CREF-API"):
                body = {
                    "client_token": str(token),
                    "reference": ref,
                    "amount": "1",
                    "bank_account_id": str(bank),
                }
                return client.post(
                    prefix(company) + f"receivables/{invoice.pk}/refunds/", body, format="json"
                )

            sign = -1
        model, default = ReceivableEntry, mappings["bank_account_id"]
        reverse = receivable_commands.reverse
    return SimpleNamespace(
        name=name,
        actor=actor,
        company=company,
        call=call,
        api=api,
        client=client,
        sign=sign,
        model=model,
        default=default,
        controls=controls,
        reverse=reverse,
    )


@pytest.mark.parametrize("name", FLOWS)
def test_alternate_account_is_posted_stored_and_defaults_are_unchanged(world, name):
    flow = build(world, name)
    alternate = cash_account(flow.actor, flow.company, "ALT-CASH")
    base = debit_net(flow.default)
    rows, created = flow.call(uuid.uuid4(), alternate.pk)
    assert created
    total = sum((row.amount for row in rows), Decimal(0))
    for row in rows:
        assert row.bank_account_id == alternate.pk
        assert row.journal.status == "posted"
    assert debit_net(alternate.pk) == flow.sign * total
    assert debit_net(flow.default) == base

    before = debit_net(flow.default)
    rows, _ = flow.call(uuid.uuid4(), None, "DEFAULTED")
    default_total = sum((row.amount for row in rows), Decimal(0))
    assert all(row.bank_account_id == flow.default for row in rows)
    assert debit_net(flow.default) == before + flow.sign * default_total
    assert debit_net(alternate.pk) == flow.sign * total

    explicit, _ = flow.call(uuid.uuid4(), flow.default, "EXPLICIT")
    assert all(row.bank_account_id == flow.default for row in explicit)


@pytest.mark.parametrize("name", FLOWS)
def test_unsuitable_accounts_are_rejected_with_a_clear_message(world, name):
    flow = build(world, name)
    inactive = cash_account(flow.actor, flow.company, "OLD-CASH", is_active=False)
    liability = save_account(
        flow.actor,
        flow.company.pk,
        {"code": "LIAB", "name": "Loan", "kind": "liability", "is_active": True},
    )
    beta = world[4]
    foreign = Account.objects.create(
        company=beta, code="FOREIGN", name="Foreign cash", kind="asset", updated_by=flow.actor
    )
    bad = [*flow.controls, inactive.pk, liability.pk, foreign.pk, uuid.uuid4()]
    before = flow.model.objects.count()
    for account in bad:
        response = flow.api(uuid.uuid4(), account)
        assert response.status_code == 400, (account, response.json())
        assert flow.model.objects.count() == before
    with pytest.raises(Exception, match="cash or bank|Control"):
        flow.call(uuid.uuid4(), bad[0])
    ok = cash_account(flow.actor, flow.company, "GOOD-CASH")
    response = flow.api(uuid.uuid4(), ok.pk)
    assert response.status_code == 201, response.json()
    body = response.json()
    for row in body.get("results", [body]):
        assert row["bank_account_id"] == str(ok.pk) and row["bank_account"]["code"] == "GOOD-CASH"


@pytest.mark.parametrize("name", FLOWS)
def test_reversal_posts_to_the_same_alternate_account(world, name):
    flow = build(world, name)
    alternate = cash_account(flow.actor, flow.company, "ALT-CASH")
    base = debit_net(flow.default)
    rows, _ = flow.call(uuid.uuid4(), alternate.pk)
    reversal, created = flow.reverse(flow.actor, flow.company.pk, rows[0].pk, uuid.uuid4(), "Wrong")
    assert created and reversal.bank_account_id == alternate.pk
    others = sum((row.amount for row in rows[1:]), Decimal(0))
    assert debit_net(alternate.pk) == flow.sign * others
    if len(rows) == 1:
        assert debit_net(alternate.pk) == 0
    assert debit_net(flow.default) == base


@pytest.mark.parametrize("name", FLOWS)
def test_replay_is_idempotent_and_a_different_account_conflicts(world, name):
    flow = build(world, name)
    alternate = cash_account(flow.actor, flow.company, "ALT-CASH")
    other = cash_account(flow.actor, flow.company, "ALT-TWO")
    token = uuid.uuid4()
    first, created = flow.call(token, alternate.pk)
    assert created
    again, created = flow.call(token, alternate.pk)
    assert not created and [row.pk for row in again] == [row.pk for row in first]
    for changed in (other.pk, flow.default, None):
        with pytest.raises(LedgerConflict):
            flow.call(token, changed)
    assert flow.model.objects.filter(bank_account=alternate).count() == len(first)
    assert not flow.model.objects.filter(bank_account=other).exists()


@pytest.mark.parametrize("name", FLOWS)
def test_statement_on_the_alternate_account_matches_the_line(world, name):
    flow = build(world, name)
    alternate = cash_account(flow.actor, flow.company, "ALT-CASH")
    rows, _ = flow.call(uuid.uuid4(), alternate.pk)
    today = company_day(flow.company)
    signed = flow.sign * sum((row.amount for row in rows), Decimal(0))
    statement, _ = import_statement(
        flow.actor,
        flow.company.pk,
        account_id=alternate.pk,
        client_token=uuid.uuid4(),
        reference="Alternate account statement",
        starts_on=today,
        ends_on=today,
        opening_balance="0",
        closing_balance=str(signed),
        lines=[{"entry_date": today, "reference": "BANK", "amount": str(signed)}],
    )
    line = statement.lines.get()
    book = list(
        JournalLine.objects.filter(
            journal__in=[row.journal for row in rows], account_id=alternate.pk
        )
    )
    assert len(book) == len(rows)
    if len(book) == 1:
        matched = match_line(
            flow.actor,
            flow.company.pk,
            statement.pk,
            line.pk,
            expected_version=line.version,
            journal_line_id=book[0].pk,
        )
        assert matched.journal_line_id == book[0].pk
    else:
        match_group(
            flow.actor,
            flow.company.pk,
            statement.pk,
            line.pk,
            expected_version=line.version,
            journal_line_ids=[entry.pk for entry in book],
        )
        line.refresh_from_db()
        assert line.group_matches.count() == len(book)


@pytest.mark.parametrize("name", ["supplier_payment", "customer_collection"])
def test_only_the_cash_kinds_accept_an_account(world, name):
    flow = build(world, name)
    alternate = cash_account(flow.actor, flow.company, "ALT-CASH")
    assert flow.call(uuid.uuid4(), alternate.pk)[1]
    with pytest.raises(Exception, match="Only"):
        if name == "supplier_payment":
            payable_commands.post(
                flow.actor,
                flow.company.pk,
                "bill",
                uuid.uuid4(),
                uuid.uuid4(),
                "X",
                "1",
                bank_account_id=alternate.pk,
            )
        else:
            receivable_commands.post(
                flow.actor,
                flow.company.pk,
                "invoice",
                uuid.uuid4(),
                uuid.uuid4(),
                bank_account_id=alternate.pk,
            )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("name", ["supplier_payment", "customer_collection"])
def test_postgres_runtime_role_posts_to_an_alternate_account(world, runtime_role, name):
    flow = build(world, name)
    with runtime_role(), tenant_scope(flow.actor, flow.company.tenant_id):
        alternate = cash_account(flow.actor, flow.company, "ALT-CASH")
        rows, created = flow.call(uuid.uuid4(), alternate.pk)
        assert created and rows[0].bank_account_id == alternate.pk
        assert runtime_role_is_safe()
    with tenant_scope(flow.actor, flow.company.tenant_id):
        assert flow.model.objects.filter(bank_account__code="ALT-CASH").count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "name", ["supplier_payment", "supplier_refund", "customer_collection", "customer_refund"]
)
def test_postgres_guard_rejects_a_forged_control_account(world, runtime_role, monkeypatch, name):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guards only.")
    flow = build(world, name)
    module = payable_commands if name.startswith("supplier") else receivable_commands
    forged = flow.controls[0]
    monkeypatch.setattr(module, "settlement_bank_account", lambda *args: forged)
    with runtime_role(), tenant_scope(flow.actor, flow.company.tenant_id):
        with (
            pytest.raises(IntegrityError, match="settlement cash or bank account"),
            transaction.atomic(),
        ):
            flow.call(uuid.uuid4(), None)
        assert not flow.model.objects.filter(bank_account_id=forged).exists()


@pytest.mark.django_db(transaction=True)
def test_postgres_guard_rejects_inactive_other_company_and_non_cash_forgeries(
    world, runtime_role, monkeypatch
):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guards only.")
    flow = build(world, "supplier_payment")
    inactive = cash_account(flow.actor, flow.company, "OLD-CASH", is_active=False)
    liability = save_account(
        flow.actor,
        flow.company.pk,
        {"code": "LIAB", "name": "Loan", "kind": "liability", "is_active": True},
    )
    foreign = Account.objects.create(
        company=world[4], code="FOREIGN", name="Foreign", kind="asset", updated_by=flow.actor
    )
    for forged in (inactive.pk, liability.pk, foreign.pk):
        monkeypatch.setattr(payable_commands, "settlement_bank_account", lambda *args: forged)
        with runtime_role(), tenant_scope(flow.actor, flow.company.tenant_id):
            with pytest.raises(IntegrityError), transaction.atomic():
                flow.call(uuid.uuid4(), None, f"F-{forged.hex[:6]}")


@pytest.mark.django_db(transaction=True)
def test_postgres_journal_must_use_the_stored_account(world, runtime_role, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guards only.")
    pay = build(world, "supplier_payment")
    alternate = cash_account(pay.actor, pay.company, "ALT-CASH")
    original = payable_commands.journal_lines

    def drifting(row, clearing):
        return [
            (row.setup.bank_account_id if account == alternate.pk else account, amount)
            for account, amount in original(row, clearing)
        ]

    monkeypatch.setattr(payable_commands, "journal_lines", drifting)
    with runtime_role(), tenant_scope(pay.actor, pay.company.tenant_id):
        with (
            pytest.raises(IntegrityError, match="does not match its source"),
            transaction.atomic(),
        ):
            pay.call(uuid.uuid4(), alternate.pk)


@pytest.mark.django_db(transaction=True)
def test_postgres_receivable_journal_must_use_the_stored_account(world, runtime_role, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guards only.")
    collect = build(world, "customer_collection")
    other = cash_account(collect.actor, collect.company, "ALT-CASH-2")
    real = receivable_commands.write_journal

    def drifted(*args, signed, **kwargs):
        moved = [
            (collect.default if account == other.pk else account, amount)
            for account, amount in signed
        ]
        return real(*args, signed=moved, **kwargs)

    monkeypatch.setattr(receivable_commands, "write_journal", drifted)
    with runtime_role(), tenant_scope(collect.actor, collect.company.tenant_id):
        with (
            pytest.raises(IntegrityError, match="does not match its source"),
            transaction.atomic(),
        ):
            collect.call(uuid.uuid4(), other.pk)


@pytest.mark.parametrize("name", ["supplier_payment", "customer_collection"])
def test_document_exports_show_the_settlement_account(world, name):
    import csv
    from io import StringIO

    flow = build(world, name)
    alternate = cash_account(flow.actor, flow.company, "ALT-CASH")
    assert flow.api(uuid.uuid4(), alternate.pk, "EXPORT-ALT").status_code == 201
    flow.call(uuid.uuid4(), None, "EXPORT-DEFAULT")
    if name.startswith("supplier"):
        url = prefix_for(flow.company) + "export/"
    else:
        url = prefix(flow.company) + "receivables/export/"
    response = flow.client.get(url)
    assert response.status_code == 200
    rows = list(csv.DictReader(StringIO(response.content.decode("utf-8-sig"))))
    codes = {row["Reference"]: row["Cash or bank account code"] for row in rows}
    assert codes["EXPORT-ALT"] == "ALT-CASH"
    default_code = Account.objects.get(pk=flow.default).code
    assert codes["EXPORT-DEFAULT"] == default_code
    assert all(row["Service credit account code"] == "" for row in rows)
    assert any(code == "" for code in codes.values()) or len(rows) >= 2


def used_alternate(world):
    """A supplier payment settled through an alternate account; no customer setup exists yet."""
    flow = build(world, "supplier_payment")
    alternate = cash_account(flow.actor, flow.company, "ALT-CASH")
    flow.call(uuid.uuid4(), alternate.pk)
    income = save_account(
        flow.actor,
        flow.company.pk,
        {"code": "REV", "name": "Revenue", "kind": "income", "is_active": True},
    )
    other = cash_account(flow.actor, flow.company, "OTHER-CASH")
    return flow, alternate, income, other


def test_a_used_settlement_account_cannot_become_a_control_mapping(world):
    flow, alternate, income, other = used_alternate(world)
    assert ReceivableSetup.objects.count() == 0
    with pytest.raises(ValidationError, match="already carries"):
        receivable_commands.configure(
            flow.actor,
            flow.company.pk,
            {
                "receivable_account_id": alternate.pk,
                "revenue_account_id": income.pk,
                "bank_account_id": other.pk,
            },
        )
    assert ReceivableSetup.objects.count() == 0
    setup, created = receivable_commands.configure(
        flow.actor,
        flow.company.pk,
        {
            "receivable_account_id": other.pk,
            "revenue_account_id": income.pk,
            "bank_account_id": alternate.pk,
        },
    )
    assert created and setup.bank_account_id == alternate.pk


@pytest.mark.django_db(transaction=True)
def test_postgres_guard_rejects_a_forged_used_settlement_control_mapping(world, runtime_role):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guards only.")
    flow, alternate, income, other = used_alternate(world)
    with runtime_role(), tenant_scope(flow.actor, flow.company.tenant_id):
        with (
            pytest.raises(IntegrityError, match="Settlement accounts cannot be control"),
            transaction.atomic(),
        ):
            ReceivableSetup.objects.create(
                company=flow.company,
                created_by=flow.actor,
                receivable_account=alternate,
                revenue_account=income,
                bank_account=other,
            )
        assert not ReceivableSetup.objects.exists()
        ReceivableSetup.objects.create(
            company=flow.company,
            created_by=flow.actor,
            receivable_account=other,
            revenue_account=income,
            bank_account=alternate,
        )
