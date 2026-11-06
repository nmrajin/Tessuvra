import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, connections, transaction
from rest_framework.exceptions import PermissionDenied

from accounting.models import (
    Account,
    JournalEntry,
    JournalLine,
    StockPosting,
    StockValuationSetup,
    StockValue,
)
from accounting.services import (
    LedgerConflict,
    reverse_journal,
    save_account,
    save_period,
    save_setup,
    set_period_state,
)
from accounting.valuation import ACCOUNT_KINDS, activate, company_day, latest
from foundation.models import CompanyRole, Membership
from foundation.services import create_draft, current_revision, publish_revision
from foundation.tenancy import _database_scope, tenant_scope
from purchasing.fulfillment import (
    balance,
    issue_order,
    post_receipt,
    reverse_receipt,
    save_warehouse,
)
from purchasing.inventory import post_document, reverse_document
from purchasing.models import DocumentCounter, GoodsReceipt, StockDocument, StockMovement
from purchasing.services import RequisitionConflict, decide_requisition, submit_requisition

from .test_fulfillment import ordered, quantities
from .test_purchasing import draft

pytestmark = pytest.mark.django_db


def configured(world, *, activate_now=True, precision=2):
    owner, company, item, warehouse, order, client = ordered(world)
    revision = current_revision(company)
    payload = {**revision.payload, "modules": ["projects", "purchasing", "inventory", "finance"]}
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    save_setup(owner, company.pk, 0, precision, True)
    today = company_day(company)
    period = save_period(
        owner,
        company.pk,
        {
            "code": "CURRENT",
            "name": "Current",
            "starts_on": today - timedelta(days=30),
            "ends_on": today + timedelta(days=30),
        },
    )
    values = {}
    for index, (field, kind) in enumerate(ACCOUNT_KINDS.items()):
        account = save_account(
            owner,
            company.pk,
            {"code": str(1000 + index), "name": field, "kind": kind, "is_active": True},
        )
        values[field + "_id"] = account.pk
    if activate_now:
        activate(owner, company.pk, values)
    return owner, company, item, warehouse, order, client, values, period


def receive(state, qty="1", token=None):
    owner, company, item, warehouse, order, *_ = state
    order.refresh_from_db()
    return post_receipt(
        owner,
        company.pk,
        order.pk,
        order.version,
        token or uuid.uuid4(),
        warehouse.pk,
        quantities(order, qty),
    )[0]


def another_order(world, state, price):
    owner, company, item, _, previous, *_ = state
    req = draft(world[1], company, item)
    submit_requisition(world[1], company.pk, req.pk, 1)
    decide_requisition(owner, company.pk, req.pk, 2, True)
    req.refresh_from_db()
    return issue_order(
        owner,
        company.pk,
        req.pk,
        req.version,
        previous.supplier_id,
        [{"line_id": str(req.lines.get().pk), "unit_price": price}],
    )[0]


def issue(state, qty="1", token=None):
    owner, company, item, warehouse, *_ = state
    return post_document(
        owner,
        company.pk,
        "issue",
        token or uuid.uuid4(),
        [{"item_id": str(item.pk), "quantity": qty}],
        "Workshop consumption",
        source_warehouse_id=warehouse.pk,
    )[0]


def return_stock(state, receipt, qty="1"):
    owner, company, *_ = state
    receipt.refresh_from_db()
    return post_document(
        owner,
        company.pk,
        "supplier_return",
        uuid.uuid4(),
        [{"receipt_line_id": str(receipt.lines.get().pk), "quantity": qty}],
        "Damaged shipment",
        receipt_id=receipt.pk,
        receipt_version=receipt.version,
    )[0]


def net(journal, account_id):
    return sum(
        (line.debit - line.credit for line in journal.lines.filter(account_id=account_id)),
        Decimal(0),
    )


@pytest.mark.parametrize("mode", ["saas", "standalone"])
def test_receipt_issue_reconciliation_and_reversals(world, settings, mode):
    state = configured(world)
    owner, company, item, warehouse, order, client, accounts, period = state
    settings.ERP_DEPLOYMENT_MODE = mode
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    receipt = receive(state, "2")
    posting = StockPosting.objects.get(receipt=receipt)
    assert (
        posting.finalized
        and posting.journal.status == "posted"
        and posting.journal.origin == "stock"
    )
    assert not posting.journal.independent_posting
    assert latest(company.pk, warehouse.pk, item.pk).value_after == Decimal("24.69")
    assert net(posting.journal, accounts["inventory_account_id"]) == Decimal("24.69")
    token = uuid.uuid4()
    doc = issue(state, token=token)
    assert issue(state, token=token).pk == doc.pk
    cost = StockPosting.objects.get(document=doc)
    assert net(cost.journal, accounts["issue_account_id"]) == Decimal("12.35")
    assert latest(company.pk, warehouse.pk, item.pk).value_after == Decimal("12.34")
    with pytest.raises(LedgerConflict):
        reverse_journal(
            owner, company.pk, posting.journal_id, 2, company_day(company), "Wrong source"
        )
    order.refresh_from_db()
    receipt.refresh_from_db()
    with pytest.raises((LedgerConflict, ValidationError)):
        reverse_receipt(
            owner, company.pk, receipt.pk, receipt.version, order.version, "Dependent issue"
        )
    reverse_document(owner, company.pk, doc.pk, doc.version, "Issue not needed")
    reverse_receipt(
        owner, company.pk, receipt.pk, receipt.version, order.version, "Incorrect receipt"
    )
    assert balance(company.pk, warehouse.pk, item.pk) == 0
    assert latest(company.pk, warehouse.pk, item.pk).value_after == 0
    assert StockPosting.objects.count() == 4 and JournalEntry.objects.count() == 4
    report = client.get(prefix + f"stock-values/?as_of={company_day(company)}")
    assert report.status_code == 200, report.data
    assert report.json()["total_value"] == report.json()["ledger_value"] == "0.0000"
    assert client.get(prefix + f"stock-postings/?receipt_id={receipt.pk}").json()["count"] == 2
    detail = client.get(prefix + f"stock-postings/{posting.pk}/").json()
    assert len(detail["entries"]) == 1 and detail["inventory_delta"] == "24.6900"


def test_weighted_average_transfers_and_exact_exhaustion(world):
    state = configured(world)
    owner, company, item, warehouse, order, *_ = state
    receive(state)
    other = another_order(world, state, "20")
    post_receipt(owner, company.pk, other.pk, 1, uuid.uuid4(), warehouse.pk, quantities(other))
    destination = save_warehouse(owner, company.pk, {"code": "OTHER", "name": "Other"})
    transfer, _ = post_document(
        owner,
        company.pk,
        "transfer",
        uuid.uuid4(),
        [{"item_id": str(item.pk), "quantity": "1"}],
        "Move stock",
        source_warehouse_id=warehouse.pk,
        destination_warehouse_id=destination.pk,
    )
    posting = StockPosting.objects.get(document=transfer)
    assert posting.journal_id is None
    assert list(posting.entries.values_list("value_delta", flat=True)) == [
        Decimal("-16.18"),
        Decimal("16.18"),
    ]
    assert latest(company.pk, warehouse.pk, item.pk).value_after == Decimal("16.17")
    issue(state)
    assert latest(company.pk, warehouse.pk, item.pk).value_after == 0
    assert latest(company.pk, destination.pk, item.pk).value_after == Decimal("16.18")
    with pytest.raises(LedgerConflict):
        reverse_document(owner, company.pk, transfer.pk, 1, "Later issue exists")


def test_supplier_return_original_clearing_and_variance(world):
    state = configured(world)
    owner, company, item, warehouse, order, _, accounts, *_ = state
    receipt = receive(state)
    other = another_order(world, state, "20")
    post_receipt(owner, company.pk, other.pk, 1, uuid.uuid4(), warehouse.pk, quantities(other))
    doc = return_stock(state, receipt)
    posting = StockPosting.objects.get(document=doc)
    assert posting.clearing_delta == Decimal("-12.35")
    assert net(posting.journal, accounts["inventory_account_id"]) == Decimal("-16.18")
    assert net(posting.journal, accounts["clearing_account_id"]) == Decimal("12.35")
    assert net(posting.journal, accounts["variance_account_id"]) == Decimal("3.83")
    reverse_document(owner, company.pk, doc.pk, 1, "Supplier accepted replacement")
    assert latest(company.pk, warehouse.pk, item.pk).value_after == Decimal("32.35")
    reverse = StockPosting.objects.get(reverses=posting)
    assert reverse.journal.reverses_id == posting.journal_id
    assert net(reverse.journal, accounts["variance_account_id"]) == Decimal("-3.83")


def test_partial_returns_allocate_last_cent_and_can_unwind(world):
    state = configured(world)
    owner, company, item, warehouse, *_ = state
    receipt = receive(state, "2")
    first = return_stock(state, receipt)
    second = return_stock(state, receipt)
    assert StockPosting.objects.get(document=first).clearing_delta == Decimal("-12.35")
    assert StockPosting.objects.get(document=second).clearing_delta == Decimal("-12.34")
    assert latest(company.pk, warehouse.pk, item.pk).value_after == 0
    reverse_document(owner, company.pk, second.pk, 1, "Undo second")
    reverse_document(owner, company.pk, first.pk, 1, "Undo first")
    assert latest(company.pk, warehouse.pk, item.pk).value_after == Decimal("24.69")


def test_activation_rejects_old_history_even_when_balances_are_zero(world):
    state = configured(world, activate_now=False)
    owner, company, item, warehouse, order, _, values, _ = state
    receipt = receive(state)
    order.refresh_from_db()
    reverse_receipt(owner, company.pk, receipt.pk, 1, order.version, "Uncosted receipt")
    with pytest.raises(LedgerConflict, match="opening valuation"):
        activate(owner, company.pk, values)
    assert not StockValuationSetup.objects.exists() and not StockValue.objects.exists()


def test_activation_fixed_distinct_accounts_and_archive_guards(world):
    state = configured(world, activate_now=False)
    owner, company, _, _, _, _, values, _ = state
    with pytest.raises(ValidationError):
        activate(owner, company.pk, {**values, "variance_account_id": values["issue_account_id"]})
    first, created = activate(owner, company.pk, values)
    assert created and activate(owner, company.pk, values) == (first, False)
    with pytest.raises(LedgerConflict):
        activate(
            owner,
            company.pk,
            {
                **values,
                "issue_account_id": values["variance_account_id"],
                "variance_account_id": values["issue_account_id"],
            },
        )
    account = Account.objects.get(pk=values["inventory_account_id"])
    with pytest.raises(ValidationError, match="cannot be archived"):
        save_account(
            owner,
            company.pk,
            {"code": account.code, "name": account.name, "kind": account.kind, "is_active": False},
            account.pk,
            account.version,
        )


def test_closed_period_rolls_back_quantities_costs_journal_and_numbers(world):
    state = configured(world)
    owner, company, _, _, order, _, _, period = state
    set_period_state(owner, company.pk, period.pk, 1, True, "Close stock date")
    with pytest.raises(LedgerConflict, match="open accounting"):
        receive(state)
    assert not StockMovement.objects.exists() and not GoodsReceipt.objects.exists()
    assert (
        not JournalEntry.objects.exists() and not DocumentCounter.objects.filter(kind="GR").exists()
    )
    order.refresh_from_db()
    assert order.version == 1


def test_disabled_finance_blocks_new_stock_but_allows_source_corrections(world):
    state = configured(world)
    owner, company, _, _, order, _, _, _ = state
    receipt = receive(state)
    revision = current_revision(company)
    payload = {**revision.payload, "modules": ["projects", "purchasing", "inventory"]}
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    with pytest.raises(PermissionDenied):
        issue(state)
    order.refresh_from_db()
    reverse_receipt(owner, company.pk, receipt.pk, 1, order.version, "Disable and correct")
    assert StockPosting.objects.count() == 2


def test_free_receipts_issues_and_transfers_remain_traceable(world):
    state = configured(world)
    owner, company, item, warehouse, *_ = state
    other = another_order(world, state, "0")
    post_receipt(owner, company.pk, other.pk, 1, uuid.uuid4(), warehouse.pk, quantities(other, "2"))
    doc = issue(state)
    assert StockPosting.objects.count() == 2 and not JournalEntry.objects.exists()
    reverse_document(owner, company.pk, doc.pk, 1, "Return free material")
    assert (
        StockPosting.objects.count() == 3
        and latest(company.pk, warehouse.pk, item.pk).value_after == 0
    )


def test_receiving_grant_can_post_automatic_costs_without_manual_finance_grants(world):
    state = configured(world)
    _, company, _, warehouse, order, client, _, _ = state
    member = world[1]
    role = CompanyRole.objects.create(
        company=company,
        name="Receiving only",
        permissions=["purchasing.receive", "purchasing.read", "inventory.read"],
    )
    Membership.objects.filter(company=company, user=member).update(custom_role=role)
    receipt, _ = post_receipt(
        member, company.pk, order.pk, 1, uuid.uuid4(), warehouse.pk, quantities(order)
    )
    assert StockPosting.objects.get(receipt=receipt).journal.posted_by_id == member.pk
    client.force_login(member)
    path = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    assert client.get(path + "stock-valuation/").status_code == 403
    assert client.get(path + "stock-postings/").status_code == 403
    assert client.get(path + f"stock-values/?as_of={company_day(company)}").status_code == 403


def test_report_includes_asof_values_and_flags_manual_control_account_differences(world):
    state = configured(world)
    owner, company, _, _, _, client, accounts, _ = state
    receive(state)
    prefix = f"/api/v1/tenants/{company.tenant_id}/companies/{company.pk}/"
    today = company_day(company)
    assert (
        client.get(prefix + f"stock-values/?as_of={today - timedelta(days=1)}").json()[
            "total_value"
        ]
        == "0.0000"
    )
    from accounting.services import post_journal, save_journal

    save_setup(owner, company.pk, 1, 2, False)
    row, _ = save_journal(
        owner,
        company.pk,
        {
            "entry_date": today,
            "description": "Control account adjustment",
            "reference": "",
            "lines": [
                {
                    "account_id": str(accounts["inventory_account_id"]),
                    "debit": "1",
                    "credit": "0",
                    "memo": "",
                },
                {
                    "account_id": str(accounts["clearing_account_id"]),
                    "debit": "0",
                    "credit": "1",
                    "memo": "",
                },
            ],
        },
        client_token=uuid.uuid4(),
    )
    post_journal(owner, company.pk, row.pk, 1)
    report = client.get(prefix + f"stock-values/?as_of={today}").json()
    assert (
        report["total_value"] == "12.3500"
        and report["ledger_value"] == "13.3500"
        and report["difference"] == "-1.0000"
    )


@pytest.mark.django_db(transaction=True)
def test_postgres_valuation_rls_and_raw_immutability(world, runtime_role):
    state = configured(world)
    owner, company, item, warehouse, order, client, accounts, _ = state
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        receipt = receive(state)
        posting = StockPosting.objects.get(receipt=receipt)
        value = posting.entries.get()
        for mutate in [
            lambda: StockValue.objects.filter(pk=value.pk).update(value_delta=0),
            lambda: StockMovement.objects.filter(pk=value.movement_id).update(quantity=2),
            lambda: StockPosting.objects.filter(pk=posting.pk).update(clearing_delta=0),
            lambda: StockValuationSetup.objects.filter(company=company).update(
                issue_account_id=accounts["variance_account_id"]
            ),
            lambda: Account.objects.filter(pk=accounts["inventory_account_id"]).update(
                is_active=False
            ),
        ]:
            with pytest.raises(IntegrityError), transaction.atomic():
                mutate()
        with _database_scope(None):
            assert (
                not StockValue.all_objects.exists()
                and not StockPosting.all_objects.exists()
                and not StockValuationSetup.all_objects.exists()
            )


@pytest.mark.django_db(transaction=True)
def test_postgres_large_cost_precision_and_currency_rounding(world):
    if connection.vendor != "postgresql":
        pytest.skip("Exact numeric storage requires PostgreSQL.")
    state = configured(world, precision=4)
    owner, company, item, warehouse, *_ = state
    other = another_order(world, state, "999999999999.9999")
    post_receipt(owner, company.pk, other.pk, 1, uuid.uuid4(), warehouse.pk, quantities(other, "2"))
    assert latest(company.pk, warehouse.pk, item.pk).value_after == Decimal("1999999999999.9998")
    issue(state)
    assert latest(company.pk, warehouse.pk, item.pk).value_after == Decimal("999999999999.9999")


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_issue_costs_and_no_overspend(world):
    if connection.vendor != "postgresql":
        pytest.skip("Row locks require PostgreSQL.")
    state = configured(world)
    receive(state, "2")
    owner, company, item, warehouse, *_ = state
    barrier = Barrier(3)

    def worker():
        try:
            barrier.wait(timeout=10)
            with tenant_scope(owner, company.tenant_id):
                try:
                    return issue(state).pk
                except RequisitionConflict:
                    return None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: worker(), range(3)))
    assert len([result for result in results if result]) == 2
    assert latest(company.pk, warehouse.pk, item.pk).value_after == 0
    assert balance(company.pk, warehouse.pk, item.pk) == 0
    assert sum(
        JournalLine.objects.filter(account_id=state[6]["issue_account_id"]).values_list(
            "debit", flat=True
        )
    ) == Decimal("24.69")


@pytest.mark.django_db(transaction=True)
def test_postgres_cost_chain_and_automatic_journal_cannot_be_forged(world, runtime_role):
    state = configured(world)
    owner, company, item, warehouse, *_ = state
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        receipt = receive(state)
        source = StockPosting.objects.get(receipt=receipt)

        with pytest.raises(IntegrityError), transaction.atomic():
            journal = JournalEntry.objects.get(pk=source.journal_id)
            # Existing posted source cannot be changed even if totals are balanced.
            JournalEntry.objects.filter(pk=journal.pk).update(origin="manual")
        with pytest.raises(IntegrityError), transaction.atomic():
            # New stock-origin drafts cannot acquire a number without the actual stock source.
            ledger = source.setup.ledger
            fake = JournalEntry.objects.create(
                company=company,
                ledger=ledger,
                period=source.journal.period,
                entry_date=company_day(company),
                description="Forged",
                client_token=uuid.uuid4(),
                creation_hash="x" * 64,
                independent_posting=False,
                preparer_ids=[str(owner.pk)],
                created_by=owner,
                updated_by=owner,
                origin="stock",
            )
            for line in source.journal.lines.all():
                JournalLine.objects.create(
                    company=company,
                    journal=fake,
                    account=line.account,
                    position=line.position,
                    debit=line.debit,
                    credit=line.credit,
                )
            from accounting.services import _post

            _post(owner, fake)
        assert StockPosting.objects.count() == 1 and JournalEntry.objects.count() == 1


def test_currency_mismatch_and_closed_reversal_leave_no_partial_writes(world):
    state = configured(world)
    owner, company, item, warehouse, order, _, _, period = state
    from foundation.models import Company

    Company.objects.filter(pk=company.pk).update(currency="USD")
    with pytest.raises(ValidationError, match="currencies"):
        receive(state)
    assert not GoodsReceipt.objects.exists()
    Company.objects.filter(pk=company.pk).update(currency="BDT")
    receipt = receive(state)
    order.refresh_from_db()
    set_period_state(owner, company.pk, period.pk, 1, True, "Close valuation period")
    with pytest.raises(LedgerConflict):
        reverse_receipt(owner, company.pk, receipt.pk, 1, order.version, "Closed correction")
    assert (
        StockMovement.objects.count()
        == StockValue.objects.count()
        == StockPosting.objects.count()
        == 1
    )
    receipt.refresh_from_db()
    assert receipt.reversed_at is None


@pytest.mark.parametrize("tamper", ["cost", "journal"])
@pytest.mark.django_db(transaction=True)
def test_postgres_cost_formula_and_balanced_wrong_journal_rejected(
    world, runtime_role, monkeypatch, tamper
):
    state = configured(world)
    owner, company, _, _, order, *_ = state
    import accounting.valuation as valuation

    if tamper == "cost":
        monkeypatch.setattr(valuation, "rounded", lambda value, setup: Decimal("0"))
    else:
        original = valuation._post

        def wrong_journal(actor, journal):
            for line in journal.lines.all():
                if line.debit:
                    line.debit += 1
                else:
                    line.credit += 1
                line.save()
            return original(actor, journal)

        monkeypatch.setattr(valuation, "_post", wrong_journal)
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        with pytest.raises(IntegrityError), transaction.atomic():
            receive(state)
        assert not StockValue.objects.exists() and not JournalEntry.objects.exists()
        assert not GoodsReceipt.objects.exists() and not StockMovement.objects.exists()
        order.refresh_from_db()
        assert order.version == 1


def test_stock_dates_cannot_move_backwards_after_clock_or_timezone_change(world, monkeypatch):
    state = configured(world)
    receive(state, "2")
    import accounting.valuation as valuation

    yesterday = company_day(state[1]) - timedelta(days=1)
    monkeypatch.setattr(valuation, "company_day", lambda company: yesterday)
    with pytest.raises(LedgerConflict, match="cannot move backwards"):
        issue(state)
    assert StockMovement.objects.count() == StockValue.objects.count() == 1
    assert not StockDocument.objects.exists()


def test_service_only_receipts_keep_fulfillment_rules_after_valuation_activation(world):
    state = configured(world)
    owner, company, item, _, _, _, _, period = state
    from masters.models import Item
    from masters.services import save_master

    service = save_master(
        Item,
        owner,
        company.pk,
        {
            "code": "SERVICE",
            "name": "Installation",
            "kind": "service",
            "base_unit_id": item.base_unit_id,
        },
    )
    service_state = (*state[:2], service, *state[3:])
    order = another_order(world, service_state, "10")
    set_period_state(owner, company.pk, period.pk, 1, True, "Close inventory accounting period")
    revision = current_revision(company)
    payload = {**revision.payload, "modules": ["purchasing"]}
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )
    receipt, _ = post_receipt(owner, company.pk, order.pk, 1, uuid.uuid4(), None, quantities(order))
    assert not StockMovement.objects.exists() and not JournalEntry.objects.exists()
    order.refresh_from_db()
    reverse_receipt(owner, company.pk, receipt.pk, 1, order.version, "Service was not delivered")
    assert not StockPosting.objects.exists()
