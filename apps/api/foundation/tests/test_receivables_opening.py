from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.http import Http404
from django.test import override_settings

from accounting.models import (
    AccountingPeriod,
    JournalEntry,
    JournalLine,
    ReceivableEntry,
    ReceivableOpening,
)
from accounting.receivables import collect_many, post, reverse, write_entry
from accounting.receivables_opening import import_opening
from accounting.services import (
    LedgerConflict,
    ledger_for,
    post_journal,
    save_account,
    save_journal,
    set_period_state,
)
from accounting.valuation import company_day
from foundation.access import change_member, save_role
from foundation.models import Membership
from foundation.tenancy import _database_scope, runtime_role_is_safe, tenant_scope
from masters.models import Partner
from masters.services import save_master

from .test_receivables import prefix, prepared

pytestmark = pytest.mark.django_db

CSV_HEADER = "customer_code,reference,document_date,due_date,amount\n"
CSV_TEMPLATE = "customer_code,reference,kind,document_date,due_date,amount"


def opening_state(world):
    actor, company, delivery, setup, client = prepared(world, stock=False)
    equity = save_account(
        actor,
        company.pk,
        {"code": "OPEN-AR", "name": "Opening equity", "kind": "equity", "is_active": True},
    )
    second = save_master(
        Partner, actor, company.pk, {"code": "SECOND", "name": "Second buyer", "is_customer": True}
    )
    return actor, company, delivery, setup, equity, second, client


def opening_body(company, equity, **changes):
    today = company_day(company)
    return {
        "client_token": uuid4(),
        "reference": "Legacy AR closing schedule",
        "entry_date": today - timedelta(days=1),
        "offset_account_id": equity.pk,
        "control_total": "90.00",
        "documents": [
            {
                "customer_code": "CUST",
                "reference": "inv-1",
                "kind": "invoice",
                "document_date": today - timedelta(days=60),
                "due_date": today - timedelta(days=35),
                "amount": "60",
            },
            {
                "customer_code": "SECOND",
                "reference": "inv-2",
                "kind": "invoice",
                "document_date": today - timedelta(days=10),
                "due_date": today + timedelta(days=5),
                "amount": "50",
            },
            {
                "customer_code": "CUST",
                "reference": "cn-1",
                "kind": "credit",
                "document_date": today - timedelta(days=20),
                "amount": "20",
            },
        ],
        **changes,
    }


def net_of(account_id):
    return sum(
        (line.debit - line.credit for line in JournalLine.objects.filter(account_id=account_id)),
        Decimal(0),
    )


def api_body(body):
    return {
        **body,
        "client_token": str(body["client_token"]),
        "entry_date": body["entry_date"].isoformat(),
        "offset_account_id": str(body["offset_account_id"]),
        "documents": [
            {
                key: value.isoformat() if hasattr(value, "isoformat") else value
                for key, value in document.items()
            }
            for document in body["documents"]
        ],
    }


def imported(world):
    actor, company, delivery, setup, equity, second, client = opening_state(world)
    opening, _ = import_opening(actor, company.pk, **opening_body(company, equity))
    docs = {row.reference: row for row in opening.documents.all()}
    return actor, company, delivery, setup, opening, docs, client


def test_opening_batch_posts_one_balanced_journal_set_and_reconciles(world):
    actor, company, _, setup, equity, _, client = opening_state(world)
    root = prefix(company) + "receivables/opening/"
    status = client.get(root).json()
    assert status["batch"] is None and status["blocked_reason"] == ""
    body = opening_body(company, equity)
    response = client.post(root, api_body(body), format="json")
    assert response.status_code == 201, response.data
    assert response.json()["control_total"] == "90.0000"
    assert (response.json()["invoice_count"], response.json()["credit_count"]) == (2, 1)
    assert (response.json()["invoice_total"], response.json()["credit_total"]) == (
        "110.0000",
        "20.0000",
    )
    assert ReceivableEntry.objects.count() == 3
    assert {row.reference for row in ReceivableEntry.objects.all()} == {"INV-1", "INV-2", "CN-1"}
    assert net_of(setup.receivable_account_id) == Decimal("90.00")
    assert net_of(equity.pk) == Decimal("-90.00")
    for entry in ReceivableEntry.objects.all():
        assert entry.journal.status == "posted"
        assert entry.journal.lines.count() == 2
        assert entry.journal.entry_date == body["entry_date"]
    receivables = prefix(company) + "receivables/"
    summary = client.get(receivables + "summary/").json()
    assert summary["total"] == summary["ledger_total"] == "90.0000"
    assert summary["customer_credits"] == "20.0000" and summary["difference"] == "0.0000"
    aging = client.get(receivables + "aging/", {"as_of": body["entry_date"]}).json()
    assert aging["totals"]["overdue_31_60"] == "60.0000"
    assert aging["totals"]["current"] == "50.0000"
    assert aging["totals"]["customer_credits"] == "20.0000"
    assert aging["totals"]["net"] == aging["ledger_total"] == "90.0000"
    assert aging["difference"] == "0.0000"
    assert {row["customer_code"] for row in aging["results"]} == {"CUST", "SECOND"}
    listing = client.get(receivables, {"opening_id": response.json()["id"]}).json()
    assert listing["count"] == 3
    assert {row["customer_name"] for row in listing["results"]} == {"Customer", "Second buyer"}
    assert all(row["fulfillment_number"] is None for row in listing["results"])
    detail = client.get(receivables + f"{listing['results'][0]['id']}/").json()
    assert detail["has_dispatch"] is False and detail["lines"] == []
    assert client.get(root).json()["batch"]["id"] == response.json()["id"]
    assert client.get(receivables + "export/").status_code == 200


def test_opening_retries_replay_and_changed_payloads_conflict(world):
    actor, company, _, _, equity, _, client = opening_state(world)
    root = prefix(company) + "receivables/opening/"
    body = opening_body(company, equity)
    first = client.post(root, api_body(body), format="json")
    assert first.status_code == 201
    reordered = {**body, "documents": body["documents"][::-1]}
    replay = client.post(root, api_body(reordered), format="json")
    assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]
    assert (
        client.post(root, api_body({**body, "reference": "Changed"}), format="json").status_code
        == 409
    )
    other = {**body, "client_token": uuid4()}
    assert client.post(root, api_body(other), format="json").status_code == 409
    assert ReceivableOpening.objects.count() == 1 and ReceivableEntry.objects.count() == 3
    with pytest.raises(LedgerConflict, match="already has an opening"):
        import_opening(actor, company.pk, **{**body, "client_token": uuid4()})


def test_opening_csv_previews_and_posts_the_reconciled_batch(world):
    actor, company, _, _, equity, _, client = opening_state(world)
    root = prefix(company) + "receivables/opening/"
    today = company_day(company)
    template = client.get(root + "csv/")
    assert template.status_code == 200 and template.content.decode().strip() == CSV_TEMPLATE
    due, issued = today - timedelta(days=3), today - timedelta(days=30)
    csv = CSV_HEADER + f'cust,"legacy, 1",{issued},{due},25.50\n'
    upload = SimpleUploadedFile("o.csv", csv.encode("utf-8-sig"), content_type="text/csv")
    preview = client.post(root + "csv/", {"file": upload}, format="multipart")
    assert preview.status_code == 200, preview.data
    assert preview.json()["issues"] == [] and preview.json()["net_total"] == "25.50"
    documents = preview.json()["documents"]
    assert documents[0]["reference"] == "LEGACY, 1" and documents[0]["kind"] == "invoice"
    assert not ReceivableOpening.objects.exists()
    body = {
        **api_body(opening_body(company, equity)),
        "control_total": "25.50",
        "documents": documents,
    }
    assert client.post(root, {**body, "control_total": "25.49"}, format="json").status_code == 400
    assert client.post(root, body, format="json").status_code == 201
    bad = (
        CSV_HEADER
        + f"CUST,a,{issued},{due},1.001\n"
        + f"NOBODY,b,{issued},{due},5\n"
        + f"CUST,c,{issued},,5\n"
        + f"CUST,d,{today + timedelta(days=2)},{due},5\n"
        + f"CUST,e,{issued},{due},5\n"
        + f"CUST,E,{issued},{due},5\n"
    )
    upload = SimpleUploadedFile("o.csv", bad.encode(), content_type="text/csv")
    issues = client.post(root + "csv/", {"file": upload}, format="multipart").json()["issues"]
    assert [issue["line"] for issue in issues] == [2, 3, 4, 5, 7]


def test_opening_rejections_create_nothing(world):
    actor, company, delivery, setup, equity, second, client = opening_state(world)
    save_master(
        Partner, actor, company.pk, {"code": "VENDOR", "name": "Vendor only", "is_supplier": True}
    )
    body = opening_body(company, equity)
    documents = body["documents"]

    def attempt(error, **changes):
        with pytest.raises(error):
            import_opening(actor, company.pk, **{**opening_body(company, equity), **changes})
        assert not ReceivableOpening.objects.exists() and not ReceivableEntry.objects.exists()

    attempt(ValidationError, control_total="89.99")
    attempt(ValidationError, control_total="90.001")
    attempt(ValidationError, entry_date=company_day(company) + timedelta(days=1))
    attempt(
        ValidationError, documents=[{**documents[0], "customer_code": "VENDOR"}] + documents[1:]
    )
    attempt(ValidationError, documents=[{**documents[0], "customer_code": "GHOST"}] + documents[1:])
    attempt(ValidationError, documents=[documents[0], {**documents[1], "reference": "INV-1"}])
    attempt(ValidationError, documents=[{**documents[0], "amount": "60.005"}] + documents[1:])
    attempt(ValidationError, documents=[{**documents[0], "amount": "0"}] + documents[1:])
    attempt(ValidationError, documents=[{**documents[0], "due_date": None}] + documents[1:])
    attempt(ValidationError, documents=[documents[0], {**documents[2], "due_date": "2030-01-01"}])
    attempt(
        ValidationError,
        documents=[{**documents[0], "document_date": company_day(company)}] + documents[1:],
    )
    attempt(ValidationError, documents=[documents[2]], control_total="20")
    attempt(ValidationError, documents=[])
    attempt(
        ValidationError,
        documents=[{**documents[0], "amount": "10"}, {**documents[2], "amount": "10"}],
        control_total="0",
    )
    root = prefix(company) + "receivables/opening/"
    assert (
        client.post(root, api_body({**body, "control_total": "1"}), format="json").status_code
        == 400
    )
    equity_other = save_account(
        actor, company.pk, {"code": "SALES2", "name": "x", "kind": "income", "is_active": True}
    )
    attempt(Http404, offset_account_id=equity_other.pk)


def test_opening_is_blocked_after_customer_activity_or_manual_control_posting(world):
    actor, company, delivery, setup, equity, _, client = opening_state(world)
    root = prefix(company) + "receivables/opening/"
    body = opening_body(company, equity)
    reviewer = world[2]
    Membership.objects.create(company=company, user=reviewer, role="admin")
    journal, _ = save_journal(
        actor,
        company.pk,
        {
            "entry_date": body["entry_date"],
            "reference": "AR-MANUAL",
            "description": "Legacy AR",
            "lines": [
                {
                    "account_id": str(setup.receivable_account_id),
                    "debit": "90",
                    "credit": "0",
                    "memo": "",
                },
                {"account_id": str(equity.pk), "debit": "0", "credit": "90", "memo": ""},
            ],
        },
        client_token=uuid4(),
    )
    post_journal(reviewer, company.pk, journal.pk, 1)
    assert "already has posted activity" in client.get(root).json()["blocked_reason"]
    assert client.post(root, api_body(body), format="json").status_code == 409
    assert not ReceivableOpening.objects.exists() and not ReceivableEntry.objects.exists()


def test_opening_is_refused_once_customer_invoices_exist(world):
    actor, company, delivery, _, equity, _, client = opening_state(world)
    post(actor, company.pk, "invoice", delivery.pk, uuid4(), due_date=company_day(company))
    root = prefix(company) + "receivables/opening/"
    assert "already has customer transactions" in client.get(root).json()["blocked_reason"]
    with pytest.raises(LedgerConflict, match="already has customer transactions"):
        import_opening(actor, company.pk, **opening_body(company, equity))


def test_opening_requires_a_closed_period_to_be_open_and_the_import_grant(world):
    actor, company, _, _, equity, _, client = opening_state(world)
    body = opening_body(company, equity)
    period = AccountingPeriod.objects.get(
        company=company, starts_on__lte=body["entry_date"], ends_on__gte=body["entry_date"]
    )
    set_period_state(actor, company.pk, period.pk, period.version, True, "Period closed")
    with pytest.raises(LedgerConflict):
        import_opening(actor, company.pk, **body)
    assert not ReceivableOpening.objects.exists()
    period.refresh_from_db()
    set_period_state(actor, company.pk, period.pk, period.version, False, "Cutover period")

    owner, member, *_ = world
    root = prefix(company) + "receivables/opening/"
    membership = Membership.objects.get(company=company, user=member)
    grants = ["finance.read", "receivables.read"]
    reader = save_role(owner, company.pk, "Customer reader", grants)
    change_member(owner, company.pk, membership.pk, "member", reader.pk, True)
    client.force_login(member)
    assert client.get(root).status_code == 200
    assert client.get(root + "csv/").status_code == 403
    assert client.post(root, api_body(body), format="json").status_code == 403
    importer = save_role(
        owner, company.pk, "Customer importer", [*grants, "receivables.import_opening"]
    )
    change_member(owner, company.pk, membership.pk, "member", importer.pk, True)
    with override_settings(ERP_REQUIRE_ADMIN_MFA=True):
        blocked = client.post(root, api_body(body), format="json")
        assert blocked.status_code == 403 and blocked.json()["code"] == "mfa_enrollment_required"
    assert client.post(root, api_body(body), format="json").status_code == 201


def test_opening_invoice_is_collected_singly_and_in_allocation_with_a_live_invoice(world):
    actor, company, delivery, setup, opening, docs, client = imported(world)
    today = company_day(company)
    live, _ = post(actor, company.pk, "invoice", delivery.pk, uuid4(), due_date=today)
    root = prefix(company) + "receivables/"
    first = docs["INV-1"]
    paid = client.post(
        root + f"{first.pk}/collections/",
        {"client_token": str(uuid4()), "amount": "25", "reference": "bank-1"},
        format="json",
    )
    assert paid.status_code == 201, paid.data
    assert paid.json()["customer_name"] == "Customer" and paid.json()["fulfillment_number"] is None
    assert client.get(root + f"{first.pk}/").json()["outstanding"] == "35.0000"
    over = {"client_token": str(uuid4()), "amount": "35.01", "reference": "bank-2"}
    assert client.post(root + f"{first.pk}/collections/", over, format="json").status_code == 409
    other = docs["INV-2"]
    values = {
        "client_token": uuid4(),
        "customer_id": first.customer_id,
        "reference": "dep-1",
        "allocations": [
            {"invoice_id": str(first.pk), "amount": "5"},
            {"invoice_id": str(live.pk), "amount": "12.5"},
        ],
    }
    wrong = {
        **values,
        "allocations": [values["allocations"][0], {"invoice_id": str(other.pk), "amount": "1"}],
    }
    with pytest.raises(ValidationError, match="selected customer"):
        collect_many(actor, company.pk, **wrong)
    rows, created = collect_many(actor, company.pk, **values)
    assert created and [row.amount for row in rows] == [Decimal("5"), Decimal("12.5")]
    assert rows[0].fulfillment_id is None and rows[0].customer_id == first.customer_id
    assert rows[1].fulfillment_id == live.fulfillment_id
    replay, created = collect_many(actor, company.pk, **values)
    assert not created and [row.pk for row in replay] == [row.pk for row in rows]
    assert client.get(root + f"{first.pk}/").json()["outstanding"] == "30.0000"
    assert client.get(root + f"{live.pk}/").json()["outstanding"] == "7.5000"
    summary = client.get(root + "summary/").json()
    assert summary["difference"] == "0.0000"
    assert summary["total"] == summary["ledger_total"] == "67.5000"
    aging = client.get(root + "aging/", {"as_of": today}).json()
    assert aging["difference"] == "0.0000"
    assert aging["totals"]["net"] == aging["ledger_total"]


def test_opening_credit_applies_to_opening_and_live_invoices_and_refunds(world):
    actor, company, delivery, setup, opening, docs, client = imported(world)
    live, _ = post(
        actor, company.pk, "invoice", delivery.pk, uuid4(), due_date=company_day(company)
    )
    root = prefix(company) + "receivables/"
    credit, target, foreign = docs["CN-1"], docs["INV-1"], docs["INV-2"]
    assert client.get(root + f"{credit.pk}/").json()["outstanding"] == "-20.0000"
    targets = client.get(root + f"{credit.pk}/credit-applications/").json()
    assert {row["id"] for row in targets["results"]} == {str(target.pk), str(live.pk)}
    path = root + f"{credit.pk}/credit-applications/"

    def apply(destination, amount, token=None):
        return client.post(
            path,
            {
                "client_token": str(token or uuid4()),
                "amount": amount,
                "target_id": str(destination.pk),
            },
            format="json",
        )

    assert apply(foreign, "1").status_code == 404
    assert apply(credit, "1").status_code == 404
    first = apply(target, "8")
    assert first.status_code == 201, first.data
    assert first.json()["reference"].startswith("CA-")
    assert client.get(root + f"{target.pk}/").json()["outstanding"] == "52.0000"
    assert client.get(root + f"{credit.pk}/").json()["outstanding"] == "-12.0000"
    second = apply(live, "7")
    assert second.status_code == 201, second.data
    assert client.get(root + f"{live.pk}/").json()["outstanding"] == "13.0000"
    assert apply(target, "5.01").status_code == 409
    refund_path = root + f"{credit.pk}/refunds/"
    refund = {"client_token": str(uuid4()), "amount": "5", "reference": "rf-1"}
    refunded = client.post(refund_path, refund, format="json")
    assert refunded.status_code == 201, refunded.data
    assert client.post(refund_path, refund, format="json").status_code == 200
    again = {"client_token": str(uuid4()), "amount": "0.01", "reference": "rf-2"}
    assert client.post(refund_path, again, format="json").status_code == 409
    assert client.get(root + f"{credit.pk}/").json()["outstanding"] == "0.0000"
    assert client.post(refund_path, {**again, "amount": "1"}, format="json").status_code == 409
    summary = client.get(root + "summary/").json()
    assert summary["difference"] == "0.0000" and summary["customer_credits"] == "0.0000"
    rows = [ReceivableEntry.objects.get(pk=item.json()["id"]) for item in (first, second)]
    assert all(row.invoice_id == credit.pk for row in rows)
    assert [row.fulfillment_id is None for row in rows] == [True, True]
    assert ReceivableEntry.objects.get(pk=refunded.json()["id"]).customer_id == credit.customer_id


def test_opening_documents_reverse_only_after_their_settlements(world):
    actor, company, delivery, setup, opening, docs, client = imported(world)
    root = prefix(company) + "receivables/"
    invoice, credit = docs["INV-1"], docs["CN-1"]
    collection = client.post(
        root + f"{invoice.pk}/collections/",
        {"client_token": str(uuid4()), "amount": "10", "reference": "bank-1"},
        format="json",
    ).json()
    application = client.post(
        root + f"{credit.pk}/credit-applications/",
        {"client_token": str(uuid4()), "amount": "4", "target_id": str(invoice.pk)},
        format="json",
    ).json()

    def correct(record, status):
        body = {"client_token": str(uuid4()), "note": "Entered in error"}
        response = client.post(root + f"{record}/reverse/", body, format="json")
        assert response.status_code == status, response.data
        return response

    correct(invoice.pk, 409)
    correct(credit.pk, 409)
    correct(application["id"], 201)
    correct(credit.pk, 201)
    correct(invoice.pk, 409)
    correct(collection["id"], 201)
    reversed_invoice = correct(invoice.pk, 201).json()
    assert reversed_invoice["reverses_id"] == str(invoice.pk)
    assert ReceivableEntry.objects.get(pk=reversed_invoice["id"]).opening_id == opening.pk
    assert (
        ReceivableEntry.objects.get(pk=reversed_invoice["id"]).journal.reverses_id
        == invoice.journal_id
    )
    summary = client.get(root + "summary/").json()
    assert summary["total"] == summary["ledger_total"] == "50.0000"
    assert summary["difference"] == "0.0000"
    assert ReceivableOpening.objects.get().pk == opening.pk
    ledger = ledger_for(company)
    row = ReceivableEntry(
        company=company,
        setup=opening.setup,
        opening=opening,
        customer=invoice.customer,
        customer_name=invoice.customer_name,
        document_date=invoice.document_date,
        kind="invoice",
        reference="LATE",
        due_date=invoice.due_date,
        amount=Decimal("1"),
        client_token=uuid4(),
        creation_hash="x",
        created_by=actor,
    )
    if connection.vendor == "postgresql":
        with pytest.raises(DatabaseError, match="completed customer opening batch"):
            with transaction.atomic():
                write_entry(actor, company, ledger, opening.entry_date, row)


def test_opening_invoices_cannot_be_returned_for_stock(world):
    actor, company, _, _, opening, docs, client = imported(world)
    root = prefix(company) + "receivables/"
    response = client.get(root + f"{docs['INV-1'].pk}/returns/")
    assert response.status_code == 409
    body = {
        "client_token": str(uuid4()),
        "note": "Return",
        "lines": [{"dispatch_line_id": str(uuid4()), "quantity": "1"}],
    }
    assert (
        client.post(root + f"{docs['INV-1'].pk}/returns/", body, format="json").status_code == 409
    )


@pytest.mark.django_db(transaction=True)
def test_postgres_restricted_role_imports_collects_and_guards_rows(world, runtime_role):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guard test")
    actor, company, _, _, equity, _, _ = opening_state(world)
    body = opening_body(company, equity)
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        assert runtime_role_is_safe()
        opening, created = import_opening(actor, company.pk, **body)
        assert created
        invoice = opening.documents.get(reference="INV-1")
        credit = opening.documents.get(reference="CN-1")
        collection, _ = post(
            actor, company.pk, "collection", invoice.pk, uuid4(), reference="B1", amount="10"
        )
        assert collection.fulfillment_id is None and collection.customer_id == invoice.customer_id
        with pytest.raises(DatabaseError, match="immutable"), transaction.atomic():
            ReceivableEntry.objects.filter(pk=invoice.pk).update(amount=1)
        with pytest.raises(DatabaseError, match="immutable"), transaction.atomic():
            ReceivableOpening.objects.filter(pk=opening.pk).update(control_total=1)
        for table, pk in (("receivableentry", credit.pk), ("receivableopening", opening.pk)):
            with pytest.raises(DatabaseError, match="immutable"), transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(f"DELETE FROM accounting_{table} WHERE id=%s", [pk])
        with pytest.raises(LedgerConflict):
            reverse(actor, company.pk, invoice.pk, uuid4(), "Not before the collection")
        with _database_scope(None):
            assert not ReceivableOpening.all_objects.exists()
            assert not ReceivableEntry.all_objects.exists()
    assert ReceivableOpening.objects.get(pk=opening.pk).control_total == Decimal("90.00")
    assert JournalEntry.objects.filter(origin="receivable").count() == 4


@pytest.mark.django_db(transaction=True)
def test_postgres_rejects_forged_opening_rows(world, runtime_role):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guard test")
    actor, company, _, setup, equity, second, _ = opening_state(world)
    body = opening_body(company, equity)
    ledger = ledger_for(company)
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        with (
            pytest.raises(IntegrityError, match="Posted documents must match"),
            transaction.atomic(),
        ):
            ReceivableOpening.objects.create(
                company=company,
                setup=setup,
                created_by=actor,
                creation_hash="incomplete",
                invoice_count=1,
                client_token=uuid4(),
                **{k: v for k, v in body.items() if k not in ("documents", "client_token")},
            )
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS acct_receivable_opening_commit IMMEDIATE")
        opening, _ = import_opening(actor, company.pk, **body)
        forged = ReceivableEntry(
            company=company,
            setup=setup,
            opening=opening,
            customer=second,
            customer_name="Another name",
            document_date=body["entry_date"],
            kind="invoice",
            reference="FORGED",
            due_date=body["entry_date"],
            amount=Decimal("1"),
            client_token=uuid4(),
            creation_hash="x",
            created_by=actor,
        )
        with pytest.raises(DatabaseError, match="opening batch"), transaction.atomic():
            write_entry(actor, company, ledger, body["entry_date"], forged)
