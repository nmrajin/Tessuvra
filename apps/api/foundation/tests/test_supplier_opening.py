import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from threading import Barrier

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, connections, transaction
from django.test import override_settings

from accounting.models import JournalEntry, PayableEntry, PayableOpening
from accounting.payables import reverse
from accounting.payables_opening import import_opening
from accounting.services import (
    LedgerConflict,
    post_journal,
    save_account,
    save_journal,
    set_period_state,
)
from accounting.valuation import company_day
from foundation.access import change_member, save_role
from foundation.models import Membership
from foundation.tenancy import _database_scope, tenant_scope
from masters.models import Partner
from masters.services import save_master

from .test_payables import command, ledger_net, supplier_setup
from .test_supplier_credit_settlement import settle
from .test_supplier_matching import prefix_for
from .test_valuation import receive, return_stock

pytestmark = pytest.mark.django_db


def opening_values(state):
    owner, company, _, _, order, *_ = state
    equity = save_account(
        owner,
        company.pk,
        {"code": "OPEN-AP", "name": "Opening equity", "kind": "equity", "is_active": True},
    )
    today = company_day(company)
    return {
        "client_token": uuid.uuid4(),
        "reference": "Legacy AP closing schedule",
        "entry_date": today - timedelta(days=1),
        "offset_account_id": equity.pk,
        "control_total": "25.50",
        "invoices": [
            {
                "supplier_code": order.supplier.code,
                "reference": "old-42",
                "due_date": today - timedelta(days=35),
                "amount": "25.50",
            }
        ],
    }


def post_opening_api(client, path, values):
    return client.post(path, values, format="json")


OPENING_CSV_HEADER = "supplier_code,reference,due_date,amount\n"
OPENING_CSV_TEMPLATE = "supplier_code,reference,kind,due_date,amount"


def preview_csv(client, path, csv):
    upload = SimpleUploadedFile("opening.csv", csv.encode("utf-8-sig"), content_type="text/csv")
    return client.post(path, {"file": upload}, format="multipart")


def test_supplier_opening_csv_previews_and_posts_the_reconciled_batch(world):
    state, _ = supplier_setup(world)
    _, company, _, _, order, client, _, _ = state
    path = prefix_for(company) + "opening/"
    values = opening_values(state)
    due = values["invoices"][0]["due_date"].isoformat()
    template = client.get(path + "csv/")
    assert template.status_code == 200
    assert template.content.decode().strip() == OPENING_CSV_TEMPLATE
    csv = OPENING_CSV_HEADER + f'{order.supplier.code.lower()},"legacy, 1",{due},25.50\n'
    preview = preview_csv(client, path + "csv/", csv)
    assert preview.status_code == 200, preview.data
    invoices = [
        {
            "supplier_code": order.supplier.code,
            "reference": "LEGACY, 1",
            "kind": "invoice",
            "due_date": due,
            "amount": "25.50",
        }
    ]
    assert preview.json() == {
        "rows": 1,
        "invoices": invoices,
        "invoice_total": "25.50",
        "credit_total": "0.00",
        "net_total": "25.50",
        "issues": [],
    }
    assert not PayableOpening.objects.exists()
    assert not JournalEntry.objects.filter(origin="payable").exists()
    body = {**values, "invoices": preview.json()["invoices"]}
    assert post_opening_api(client, path, {**body, "control_total": "25.49"}).status_code == 400
    posted = post_opening_api(client, path, body)
    assert posted.status_code == 201, posted.data
    assert PayableEntry.objects.get().reference == "LEGACY, 1"
    assert client.get(prefix_for(company) + "summary/").data["difference"] == "0.0000"


def test_supplier_opening_csv_reports_invalid_lines_without_importing(world):
    state, _ = supplier_setup(world)
    _, company, _, _, order, client, _, _ = state
    _, _, other, _, foreign, _ = world
    save_master(
        Partner,
        other,
        foreign.pk,
        {"code": "FOREIGN", "name": "Other supplier", "is_supplier": True},
    )
    supplier = order.supplier.code
    due = company_day(company).isoformat()
    csv = (
        OPENING_CSV_HEADER
        + f"{supplier},invoice-1,{due},10\n"
        + "\n"
        + f"{supplier.lower()},INVOICE-1,{due},5.50\n"
        + f"FOREIGN,invoice-2,{due},10\n"
        + f"{supplier},bad-amount,{due},1.001\n"
        + f"{supplier},bad-date,invalid,10\n"
    )
    response = preview_csv(client, prefix_for(company) + "opening/csv/", csv)
    assert response.status_code == 200, response.data
    assert response.json()["rows"] == 5
    assert response.json()["invoices"] == []
    issues = response.json()["issues"]
    assert [issue["line"] for issue in issues] == [4, 5, 6, 7]
    assert "reference repeats" in issues[0]["message"]
    assert "active supplier in this company" in issues[1]["message"]
    assert "at most 2 decimal places" in issues[2]["message"]
    assert "due_date" in issues[3]["message"]
    assert not PayableOpening.objects.exists()


def test_supplier_opening_csv_requires_the_opening_grant_and_production_mfa(world):
    state, _ = supplier_setup(world)
    _, company, _, _, order, client, _, _ = state
    owner, member, _, _, foreign, _ = world
    path = prefix_for(company) + "opening/csv/"
    csv = OPENING_CSV_HEADER + f"{order.supplier.code},inv,{company_day(company)},10\n"
    assert client.get(prefix_for(foreign) + "opening/csv/").status_code == 404
    membership = Membership.objects.get(company=company, user=member)
    grants = ["finance.read", "payables.read"]
    reader = save_role(owner, company.pk, "Supplier reader", grants)
    change_member(owner, company.pk, membership.pk, "member", reader.pk, True)
    client.force_login(member)
    assert client.get(path).status_code == 403
    assert preview_csv(client, path, csv).status_code == 403
    importer = save_role(owner, company.pk, "Supplier importer", [*grants, "payables.opening"])
    change_member(owner, company.pk, membership.pk, "member", importer.pk, True)
    with override_settings(ERP_REQUIRE_ADMIN_MFA=True):
        blocked = preview_csv(client, path, csv)
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "mfa_enrollment_required"
    assert preview_csv(client, path, csv).json()["issues"] == []


@pytest.mark.parametrize("mode", ["saas", "standalone"])
def test_historical_supplier_bills_reconcile_and_can_be_paid(world, settings, mode):
    state, setup = supplier_setup(world)
    owner, company, _, _, order, client, _, _ = state
    settings.ERP_DEPLOYMENT_MODE = mode
    settings.ERP_STANDALONE_TENANT_ID = company.tenant_id
    body = opening_values(state)
    supplier = save_master(
        Partner,
        owner,
        company.pk,
        {
            "code": "SECOND",
            "name": "Second supplier",
            "is_supplier": True,
        },
    )
    body["invoices"].append(
        {
            "supplier_code": supplier.code,
            "reference": "old-42",
            "due_date": company_day(company) + timedelta(days=5),
            "amount": "10",
        }
    )
    body["control_total"] = "35.50"
    prefix = prefix_for(company)
    path = prefix + "opening/"
    assert client.get(path).data["batch"] is None
    response = post_opening_api(client, path, body)
    assert response.status_code == 201, response.data
    opening = PayableOpening.objects.get(pk=response.data["id"])
    assert (response.data["control_total"], response.data["invoice_count"]) == ("35.5000", 2)
    replay = post_opening_api(client, path, {**body, "invoices": body["invoices"][::-1]})
    assert replay.status_code == 200 and replay.data["id"] == response.data["id"]
    assert post_opening_api(client, path, {**body, "reference": "Changed"}).status_code == 409
    assert client.get(path).data["batch"]["id"] == str(opening.pk)
    rows = client.get(prefix + f"?opening_id={opening.pk}").data["results"]
    assert len(rows) == 2
    assert all(row["receipt_id"] is None and row["receipt_number"] is None for row in rows)
    bill = opening.bills.get(supplier=order.supplier)
    assert ledger_net(setup.payable_account) == Decimal("35.50")
    assert ledger_net(opening.offset_account) == Decimal("-35.50")
    assert client.get(prefix + f"{bill.pk}/pending-credits/").data["count"] == 0
    cutoff = client.get(prefix + f"aging/?as_of={body['entry_date']}").data
    assert cutoff["totals"]["overdue_31_60"] == "25.5000"
    assert cutoff["totals"]["current"] == "10.0000"
    assert cutoff["difference"] == "0.0000"
    payment, _ = command(state, "payment", bill, "20", "BANK-42")
    assert client.get(prefix + f"{bill.pk}/").data["outstanding"] == "5.5000"
    with pytest.raises(LedgerConflict, match="before reversing the bill"):
        reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Correct the opening")
    reverse(owner, company.pk, payment.pk, uuid.uuid4(), "Correct the payment")
    cancellation, _ = reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Remove legacy duplicate")
    assert cancellation.opening_id == opening.pk
    assert client.get(prefix + "summary/").data["total"] == "10.0000"
    assert client.get(prefix + "summary/").data["difference"] == "0.0000"


def test_supplier_opening_prechecks_and_later_live_credit_application(world):
    state, _ = supplier_setup(world)
    owner, company, _, _, _, client, _, period = state
    path = prefix_for(company) + "opening/"
    body = opening_values(state)
    assert post_opening_api(client, path, {**body, "control_total": "10"}).status_code == 400
    assert (
        post_opening_api(
            client, path, {**body, "entry_date": company_day(company) + timedelta(days=1)}
        ).status_code
        == 400
    )
    assert (
        post_opening_api(
            client, path, {**body, "invoices": [body["invoices"][0], body["invoices"][0]]}
        ).status_code
        == 400
    )
    assert not PayableOpening.objects.exists()
    assert not PayableEntry.objects.exists()
    assert not JournalEntry.objects.filter(origin="payable").exists()
    set_period_state(owner, company.pk, period.pk, 1, True, "Period closed")
    assert post_opening_api(client, path, body).status_code == 409
    set_period_state(owner, company.pk, period.pk, 2, False, "Cutover period")
    response = post_opening_api(client, path, body)
    assert response.status_code == 201, response.data
    bill = PayableEntry.objects.get(opening_id=response.data["id"])
    receipt = receive(state, "2")
    with pytest.raises(LedgerConflict, match="reference has already been recorded"):
        command(state, "bill", receipt, "24.69", "old-42")
    live, _ = command(state, "bill", receipt, "24.69", "NEW-BILL")
    command(state, "payment", live, "24.69", "BANK")
    stock_return = return_stock(state, receipt)
    command(state, "credit", stock_return, "12.35", "SUP-CREDIT")
    settle(state, live, "apply_credit", "10", target_id=bill.pk)
    assert client.get(prefix_for(company) + f"{bill.pk}/").data["outstanding"] == "15.5000"
    assert client.get(prefix_for(company) + "summary/").data["difference"] == "0.0000"


def test_supplier_opening_refuses_company_with_posted_supplier_history(world):
    state, _ = supplier_setup(world)
    owner, company, *_ = state
    body = opening_values(state)
    bill, _ = command(state, "bill", receive(state), "12.35", "ALREADY-POSTED")
    reverse(owner, company.pk, bill.pk, uuid.uuid4(), "Earlier entry reversed")
    with pytest.raises(LedgerConflict, match="already has supplier transactions"):
        import_opening(owner, company.pk, **body)


def test_manual_payable_control_posting_blocks_opening_import(world):
    state, setup = supplier_setup(world)
    owner, company, _, _, _, client, _, _ = state
    body = opening_values(state)
    reviewer = world[2]
    Membership.objects.create(company=company, user=reviewer, role="admin")
    journal, _ = save_journal(
        owner,
        company.pk,
        {
            "entry_date": body["entry_date"],
            "reference": "AP-MANUAL",
            "description": "Legacy AP",
            "lines": [
                {
                    "account_id": str(body["offset_account_id"]),
                    "debit": "25.50",
                    "credit": "0",
                    "memo": "",
                },
                {
                    "account_id": str(setup.payable_account_id),
                    "debit": "0",
                    "credit": "25.50",
                    "memo": "",
                },
            ],
        },
        client_token=uuid.uuid4(),
    )
    post_journal(reviewer, company.pk, journal.pk, 1)
    path = prefix_for(company) + "opening/"
    assert "already has posted activity" in client.get(path).data["blocked_reason"]
    assert post_opening_api(client, path, body).status_code == 409
    assert not PayableOpening.objects.exists() and not PayableEntry.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_postgres_opening_scope_immutability_and_complete_batch(world, runtime_role):
    state, setup = supplier_setup(world)
    owner, company, *_ = state
    body = opening_values(state)
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        with (
            pytest.raises(IntegrityError, match="Posted invoices must match"),
            transaction.atomic(),
        ):
            PayableOpening.objects.create(
                company=company,
                setup=setup,
                created_by=owner,
                creation_hash="incomplete",
                invoice_count=1,
                **{k: v for k, v in body.items() if k != "invoices"},
            )
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS acct_payable_opening_commit IMMEDIATE")
        opening, created = import_opening(owner, company.pk, **body)
        assert created
        with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
            PayableOpening.objects.filter(pk=opening.pk).update(control_total=1)
        with _database_scope(None):
            assert not PayableOpening.all_objects.exists()
    assert PayableOpening.objects.get(pk=opening.pk).control_total == Decimal("25.50")


@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_openings_can_post_only_once(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL company lock test")
    state, _ = supplier_setup(world)
    owner, company, *_ = state
    body = opening_values(state)
    gate = Barrier(2)

    def attempt(i):
        try:
            with tenant_scope(owner, company.tenant_id):
                gate.wait(timeout=10)
                import_opening(owner, company.pk, **{**body, "client_token": uuid.uuid4()})
                return "posted"
        except LedgerConflict:
            return "conflict"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, range(2))) == ["conflict", "posted"]
    assert PayableEntry.objects.count() == 1
