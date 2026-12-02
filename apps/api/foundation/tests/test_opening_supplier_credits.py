import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404

from accounting.models import JournalEntry, PayableEntry, PayableOpening
from accounting.payables import post, reverse, settle_credit
from accounting.payables_opening import import_opening
from accounting.services import LedgerConflict, ledger_for
from accounting.settlements import write_journal
from accounting.valuation import company_day
from foundation.tenancy import tenant_scope
from masters.models import Partner
from masters.services import save_master

from .test_payables import ledger_net, supplier_setup
from .test_supplier_matching import prefix_for
from .test_supplier_opening import (
    OPENING_CSV_HEADER,
    opening_values,
    post_opening_api,
    preview_csv,
)
from .test_unmatched_bills import expense_account, unmatched

pytestmark = pytest.mark.django_db

CSV_HEADER = "supplier_code,reference,kind,due_date,amount\n"


def mixed_body(state):
    """Two suppliers: invoices 25.50 + 10.00, credits 8.25 + 4.00, net 23.25."""
    owner, company, _, _, order, *_ = state
    body = opening_values(state)
    second = save_master(
        Partner,
        owner,
        company.pk,
        {"code": "SECOND", "name": "Second supplier", "is_supplier": True},
    )
    today = company_day(company)
    first_code = order.supplier.code
    body["invoices"] = [
        {
            "supplier_code": first_code,
            "reference": "old-42",
            "due_date": today - timedelta(days=35),
            "amount": "25.50",
        },
        {
            "supplier_code": second.code,
            "reference": "old-7",
            "due_date": today + timedelta(days=5),
            "amount": "10",
        },
        {"supplier_code": first_code, "reference": "cr-1", "kind": "credit", "amount": "8.25"},
        {"supplier_code": second.code, "reference": "cr-s", "kind": "credit", "amount": "4"},
    ]
    body["control_total"] = "23.25"
    return body, second


def posted_batch(world):
    state, setup = supplier_setup(world)
    body, second = mixed_body(state)
    owner, company, *_ = state
    opening, _ = import_opening(owner, company.pk, **body)
    rows = PayableEntry.objects.filter(opening=opening)
    credit = rows.get(kind="credit", reference="CR-1")
    return state, setup, body, opening, rows, credit, second


def settle_api(client, company, source, route, **body):
    body.setdefault("client_token", str(uuid.uuid4()))
    return client.post(prefix_for(company) + f"{source.pk}/{route}/", body, format="json")


def apply_api(client, company, source, target, amount):
    return settle_api(
        client, company, source, "credit-applications", target_id=str(target.pk), amount=amount
    )


def refund_api(client, company, source, amount, reference):
    return settle_api(client, company, source, "refunds", reference=reference, amount=amount)


def test_opening_csv_previews_mixed_rows_with_subtotals_and_row_errors(world):
    state, _ = supplier_setup(world)
    _, company, _, _, order, client, _, _ = state
    supplier = order.supplier.code
    path = prefix_for(company) + "opening/csv/"
    due = company_day(company).isoformat()
    good = (
        CSV_HEADER
        + f"{supplier},inv-1,invoice,{due},30.50\n"
        + f"{supplier.lower()},cr-1,credit,,5.25\n"
        + f"{supplier},inv-2,,{due},1\n"
    )
    preview = preview_csv(client, path, good)
    assert preview.status_code == 200, preview.data
    data = preview.json()
    assert (data["invoice_total"], data["credit_total"], data["net_total"]) == (
        "31.50",
        "5.25",
        "26.25",
    )
    assert data["issues"] == [] and data["rows"] == 3
    assert [(row["kind"], row["due_date"]) for row in data["invoices"]] == [
        ("invoice", due),
        ("credit", None),
        ("invoice", due),
    ]
    old = preview_csv(client, path, OPENING_CSV_HEADER + f"{supplier},old-1,{due},9\n")
    assert old.status_code == 200 and old.json()["issues"] == []
    assert old.json()["invoices"][0]["kind"] == "invoice"
    assert old.json()["net_total"] == "9.00"

    bad = (
        CSV_HEADER
        + f"{supplier},a,refund,{due},1\n"
        + f"{supplier},b,credit,{due},1\n"
        + f"{supplier},c,credit,,-5\n"
        + f"{supplier},d,invoice,,5\n"
        + f"{supplier},e,credit,,1.001\n"
        + f"{supplier},cr,credit,,2\n"
        + f"{supplier},cr,credit,,3\n"
        + f"{supplier},inv,invoice,{due},3\n"
        + f"{supplier},inv,credit,,3\n"
    )
    response = preview_csv(client, path, bad)
    assert response.status_code == 200, response.data
    issues = {issue["line"]: issue["message"] for issue in response.json()["issues"]}
    assert response.json()["invoices"] == []
    assert "kind" in issues[2]
    assert "no due date" in issues[3]
    assert "amount" in issues[4]
    assert "due date of every opening invoice" in issues[5]
    assert "at most 2 decimal places" in issues[6]
    assert "credit reference repeats" in issues[8]
    assert 7 not in issues and 9 not in issues and 10 not in issues
    net = preview_csv(client, path, CSV_HEADER + f"{supplier},cr,credit,,2\n")
    assert "net opening payable" in net.json()["issues"][0]["message"]
    assert not PayableOpening.objects.exists()


def test_opening_batch_with_credits_posts_net_control_and_journals(world):
    state, setup = supplier_setup(world)
    owner, company, _, _, order, client, _, _ = state
    body, _ = mixed_body(state)
    path = prefix_for(company) + "opening/"
    for control_total in ("35.50", "12.25", "0"):
        rejected = post_opening_api(client, path, {**body, "control_total": control_total})
        assert rejected.status_code == 400, control_total
    credits_only = [row for row in body["invoices"] if row.get("kind") == "credit"]
    assert post_opening_api(client, path, {**body, "invoices": credits_only}).status_code == 400
    assert not PayableOpening.objects.exists() and not PayableEntry.objects.exists()
    with pytest.raises(ValidationError, match="at least one unpaid"):
        import_opening(
            owner, company.pk, **{**body, "invoices": credits_only, "control_total": "12.25"}
        )

    response = post_opening_api(client, path, body)
    assert response.status_code == 201, response.data
    assert (
        response.data["control_total"],
        response.data["invoice_count"],
        response.data["credit_count"],
        response.data["invoice_total"],
        response.data["credit_total"],
    ) == ("23.2500", 2, 2, "35.5000", "12.2500")
    status = client.get(path).data["batch"]
    assert (status["credit_count"], status["credit_total"]) == (2, "12.2500")
    opening = PayableOpening.objects.get(pk=response.data["id"])
    credit = PayableEntry.objects.get(opening=opening, kind="credit", reference="CR-1")
    assert (credit.bill_id, credit.stock_return_id, credit.receipt_id, credit.due_date) == (
        None,
        None,
        None,
        None,
    )
    assert credit.expense_account_id is None and credit.journal.status == "posted"
    assert list(credit.journal.lines.values_list("account_id", "debit", "credit")) == [
        (setup.payable_account_id, Decimal("8.25"), 0),
        (opening.offset_account_id, 0, Decimal("8.25")),
    ]
    assert ledger_net(setup.payable_account) == Decimal("23.25")
    assert ledger_net(opening.offset_account) == Decimal("-23.25")
    assert client.get(prefix_for(company) + "summary/").data["difference"] == "0.0000"
    listed = client.get(prefix_for(company) + f"?opening_id={opening.pk}&kind=credit").data
    assert sorted((row["reference"], row["outstanding"]) for row in listed["results"]) == [
        ("CR-1", "-8.2500"),
        ("CR-S", "-4.0000"),
    ]
    replay = post_opening_api(client, path, {**body, "invoices": body["invoices"][::-1]})
    assert replay.status_code == 200 and replay.data["id"] == response.data["id"]
    other = post_opening_api(client, path, {**body, "client_token": str(uuid.uuid4())})
    assert other.status_code == 409
    assert PayableOpening.objects.count() == 1
    assert PayableEntry.objects.filter(opening=opening).count() == 4
    with pytest.raises(LedgerConflict, match="already has an opening"):
        import_opening(
            owner,
            company.pk,
            **{
                **body,
                "client_token": uuid.uuid4(),
                "control_total": "8.25",
                "invoices": [
                    body["invoices"][0] | {"amount": "16.50"},
                    body["invoices"][2],
                ],
            },
        )
    with pytest.raises(Http404):
        post(owner, company.pk, "payment", credit.pk, uuid.uuid4(), "PAY-CREDIT", "1")


def test_opening_credit_applies_to_open_bills_of_the_same_supplier(world):
    state, setup, body, opening, rows, credit, second = posted_batch(world)
    owner, company, _, _, order, client, _, _ = state
    invoice = rows.get(reference="OLD-42")
    foreign = rows.get(reference="OLD-7")
    other_credit = rows.get(reference="CR-S")
    prefix = prefix_for(company)
    unmatched_bill, _ = unmatched(state, expense_account(state), amount="3", reference="UNM-3")
    listed = client.get(prefix + f"{credit.pk}/credit-applications/")
    assert listed.status_code == 200, listed.data
    assert sorted(row["reference"] for row in listed.data["results"]) == ["OLD-42", "UNM-3"]

    first = apply_api(client, company, credit, invoice, "5")
    assert first.status_code == 201, first.data
    application = PayableEntry.objects.get(pk=first.data["id"])
    control = setup.payable_account_id
    assert application.bill_id == credit.pk and application.target_bill_id == invoice.pk
    assert list(application.journal.lines.values_list("account_id", "debit", "credit")) == [
        (control, 5, 0),
        (control, 0, 5),
    ]
    assert client.get(prefix + f"{credit.pk}/").data["outstanding"] == "-3.2500"
    assert client.get(prefix + f"{invoice.pk}/").data["outstanding"] == "20.5000"
    assert apply_api(client, company, credit, invoice, "3.26").status_code == 409
    over_destination = apply_api(client, company, credit, unmatched_bill, "3.25")
    assert over_destination.status_code == 409
    assert apply_api(client, company, credit, foreign, "1").status_code == 404
    assert apply_api(client, company, credit, credit, "1").status_code == 404
    onto_unmatched = apply_api(client, company, credit, unmatched_bill, "3")
    assert onto_unmatched.status_code == 201, onto_unmatched.data
    assert client.get(prefix + f"{unmatched_bill.pk}/").data["outstanding"] == "0.0000"
    final = apply_api(client, company, credit, invoice, "0.25")
    assert final.status_code == 201, final.data
    assert client.get(prefix + f"{credit.pk}/").data["outstanding"] == "0.0000"
    assert apply_api(client, company, credit, invoice, "0.01").status_code == 409
    assert refund_api(client, company, credit, "0.01", "BANK-0").status_code == 409
    sibling = apply_api(client, company, other_credit, foreign, "4")
    assert sibling.status_code == 201, sibling.data
    assert client.get(prefix + f"{foreign.pk}/").data["outstanding"] == "6.0000"
    assert client.get(prefix + "summary/").data["difference"] == "0.0000"
    assert ledger_net(setup.payable_account) == Decimal("26.25")


def test_opening_credit_refund_and_combined_limits(world):
    state, setup, body, opening, rows, credit, second = posted_batch(world)
    owner, company, _, _, order, client, _, _ = state
    invoice = rows.get(reference="OLD-42")
    prefix = prefix_for(company)
    over = refund_api(client, company, credit, "8.26", "BANK-OVER")
    assert over.status_code == 409
    first = refund_api(client, company, credit, "3", "BANK-1")
    assert first.status_code == 201, first.data
    refund = PayableEntry.objects.get(pk=first.data["id"])
    assert list(refund.journal.lines.values_list("account_id", "debit", "credit")) == [
        (setup.bank_account_id, 3, 0),
        (setup.payable_account_id, 0, 3),
    ]
    assert ledger_net(setup.bank_account) == -3
    assert ledger_net(setup.payable_account) == Decimal("26.25")
    assert refund_api(client, company, credit, "1", "BANK-1").status_code == 409
    assert apply_api(client, company, credit, invoice, "5.26").status_code == 409
    assert apply_api(client, company, credit, invoice, "5.25").status_code == 201
    assert refund_api(client, company, credit, "0.01", "BANK-2").status_code == 409
    assert client.get(prefix + f"{credit.pk}/").data["outstanding"] == "0.0000"
    assert client.get(prefix + "summary/").data["difference"] == "0.0000"


def test_supplier_aging_shows_unapplied_opening_credits_and_reconciles(world):
    state, setup, body, opening, rows, credit, second = posted_batch(world)
    owner, company, _, _, order, client, _, _ = state
    invoice = rows.get(reference="OLD-42")
    prefix = prefix_for(company)
    day = opening.entry_date
    before = client.get(prefix + f"aging/?as_of={day - timedelta(days=1)}").data
    assert before["totals"]["supplier_credits"] == "0.0000" and before["results"] == []
    assert before["totals"]["net"] == "0.0000" and before["difference"] == "0.0000"
    at_opening = client.get(prefix + f"aging/?as_of={day}").data
    assert at_opening["totals"]["supplier_credits"] == "12.2500"
    assert at_opening["totals"]["net"] == "23.2500"
    assert at_opening["ledger_total"] == "23.2500" and at_opening["difference"] == "0.0000"
    by_supplier = {row["supplier_code"]: row for row in at_opening["results"]}
    assert by_supplier[order.supplier.code]["supplier_credits"] == "8.2500"
    assert by_supplier["SECOND"]["supplier_credits"] == "4.0000"
    assert apply_api(client, company, credit, invoice, "5").status_code == 201
    assert refund_api(client, company, credit, "1", "BANK-AG").status_code == 201
    unchanged = client.get(prefix + f"aging/?as_of={day}").data
    assert unchanged["totals"]["supplier_credits"] == "12.2500"
    today = client.get(prefix + f"aging/?as_of={company_day(company)}").data
    assert today["totals"]["supplier_credits"] == "6.2500"
    assert today["ledger_total"] == "24.2500" and today["difference"] == "0.0000"
    assert today["totals"]["net"] == "24.2500"


def test_opening_credit_reversal_follows_settlement_first_order(world):
    state, setup, body, opening, rows, credit, second = posted_batch(world)
    owner, company, _, _, order, client, _, _ = state
    invoice = rows.get(reference="OLD-42")
    application = PayableEntry.objects.get(
        pk=apply_api(client, company, credit, invoice, "5").data["id"]
    )
    refund = PayableEntry.objects.get(
        pk=refund_api(client, company, credit, "3.25", "BANK-REV").data["id"]
    )
    with pytest.raises(LedgerConflict, match="Reverse the active"):
        reverse(owner, company.pk, credit.pk, uuid.uuid4(), "Wrong opening credit")
    reverse(owner, company.pk, refund.pk, uuid.uuid4(), "Refund bounced")
    with pytest.raises(LedgerConflict, match="Reverse the active"):
        reverse(owner, company.pk, credit.pk, uuid.uuid4(), "Wrong opening credit")
    reverse(owner, company.pk, application.pk, uuid.uuid4(), "Wrong bill")
    prefix = prefix_for(company)
    assert client.get(prefix + f"{credit.pk}/").data["outstanding"] == "-8.2500"
    token = uuid.uuid4()
    cancellation, created = reverse(owner, company.pk, credit.pk, token, "Credit was not real")
    assert created and cancellation.reverses_id == credit.pk
    assert cancellation.opening_id == opening.pk and cancellation.kind == "credit"
    assert cancellation.journal.reverses_id == credit.journal_id
    assert sorted(
        cancellation.journal.lines.values_list("account_id", "debit", "credit")
    ) == sorted(
        (account, credit_amount, debit)
        for account, debit, credit_amount in credit.journal.lines.values_list(
            "account_id", "debit", "credit"
        )
    )
    assert reverse(owner, company.pk, credit.pk, token, "Credit was not real")[1] is False
    assert ledger_net(setup.payable_account) == Decimal("31.50")
    assert client.get(prefix + "summary/").data["difference"] == "0.0000"
    assert apply_api(client, company, credit, invoice, "1").status_code == 404
    aging = client.get(prefix + f"aging/?as_of={company_day(company)}").data
    assert aging["totals"]["supplier_credits"] == "4.0000" and aging["difference"] == "0.0000"
    assert PayableOpening.objects.count() == 1
    with pytest.raises(LedgerConflict, match="already has an opening"):
        import_opening(owner, company.pk, **{**body, "client_token": uuid.uuid4()})
    assert JournalEntry.objects.filter(origin="payable", reverses__isnull=False).count() == 3


def _direct_rows(state, setup):
    owner, company, _, _, order, *_ = state
    values = opening_values(state)
    ledger_date = values["entry_date"]
    opening = PayableOpening.objects.create(
        company=company,
        setup=setup,
        created_by=owner,
        creation_hash="direct",
        invoice_count=1,
        credit_count=1,
        client_token=uuid.uuid4(),
        reference="direct",
        entry_date=ledger_date,
        offset_account_id=values["offset_account_id"],
        control_total=Decimal("6"),
    )
    ledger = ledger_for(company)

    def row(kind, reference, amount, **fields):
        return PayableEntry(
            company=company,
            setup=setup,
            opening=fields.pop("opening", opening),
            supplier=order.supplier,
            supplier_name=order.supplier.name,
            kind=kind,
            reference=reference,
            amount=Decimal(amount),
            due_date=fields.pop("due_date", None),
            client_token=uuid.uuid4(),
            creation_hash="x",
            created_by=owner,
            **fields,
        )

    def attempt(entry, signed, when=ledger_date):
        with transaction.atomic():
            write_journal(
                owner,
                company,
                ledger,
                when,
                entry,
                origin="payable",
                description="direct",
                signed=signed,
                source=None,
            )

    return opening, row, attempt


def test_postgres_guards_reject_malformed_opening_credits_and_settlements(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL guard functions are required.")
    state, setup = supplier_setup(world)
    opening, row, attempt = _direct_rows(state, setup)
    control, equity = setup.payable_account_id, opening.offset_account_id
    invoice = row("bill", "INV", "10", due_date=opening.entry_date)
    attempt(invoice, [(equity, 10), (control, -10)])
    credit_lines = [(control, 4), (equity, -4)]
    with pytest.raises(IntegrityError, match="Invalid or completed supplier opening credit"):
        attempt(row("credit", "CR-BILL", "4", bill=invoice), credit_lines)
    with pytest.raises(IntegrityError, match="Invalid or completed supplier opening credit"):
        attempt(row("credit", "CR-DUE", "4", due_date=opening.entry_date), credit_lines)
    with pytest.raises(IntegrityError, match="Supplier opening journal requires"):
        attempt(row("credit", "CR-WRONG", "4"), [(equity, 4), (control, -4)])
    with pytest.raises(IntegrityError, match="Supplier opening journal requires"):
        attempt(row("credit", "CR-AMOUNT", "4"), [(control, 3), (equity, -3)])
    assert PayableEntry.objects.count() == 1
    credit = row("credit", "CR-OK", "4")
    attempt(credit, credit_lines)
    with pytest.raises(IntegrityError, match="Invalid or completed supplier opening credit"):
        attempt(row("credit", "CR-EXTRA", "1"), [(control, 1), (equity, -1)])
    bank = setup.bank_account_id
    refund_lines = [(bank, 5), (control, -5)]
    with pytest.raises(IntegrityError, match="exceeds available supplier credit"):
        attempt(row("refund", "BANK-BIG", "5", opening=None, bill=credit), refund_lines)
    with pytest.raises(IntegrityError, match="exceeds available supplier credit"):
        attempt(
            row("apply_credit", "SA-BIG", "5", opening=None, bill=credit, target_bill=invoice),
            [(control, 5), (control, -5)],
        )
    with pytest.raises(IntegrityError, match="Invalid active supplier bill"):
        attempt(
            row("payment", "PAY-CREDIT", "1", opening=None, bill=credit), [(control, 1), (bank, -1)]
        )
    attempt(row("refund", "BANK-OK", "3", opening=None, bill=credit), [(bank, 3), (control, -3)])
    with pytest.raises(IntegrityError, match="exceeds available supplier credit"):
        attempt(
            row("refund", "BANK-REST", "1.01", opening=None, bill=credit),
            [(bank, Decimal("1.01")), (control, -Decimal("1.01"))],
        )
    attempt(
        row("apply_credit", "SA-OK", "1", opening=None, bill=credit, target_bill=invoice),
        [(control, 1), (control, -1)],
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        PayableEntry.objects.filter(pk=credit.pk).update(amount=9)


@pytest.mark.django_db(transaction=True)
def test_postgres_opening_credits_work_under_the_runtime_role(world, runtime_role):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL runtime-role/RLS verification is required.")
    state, setup = supplier_setup(world)
    owner, company, *_ = state
    body, _ = mixed_body(state)
    with runtime_role(), tenant_scope(owner, company.tenant_id):
        opening, created = import_opening(owner, company.pk, **body)
        assert created
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS acct_payable_opening_commit IMMEDIATE")
        rows = PayableEntry.objects.filter(opening=opening)
        credit = rows.get(kind="credit", reference="CR-1")
        invoice = rows.get(reference="OLD-42")
        application, _ = settle_credit(
            owner,
            company.pk,
            "apply_credit",
            credit.pk,
            uuid.uuid4(),
            amount="5",
            target_id=invoice.pk,
        )
        settle_credit(
            owner, company.pk, "refund", credit.pk, uuid.uuid4(), amount="3.25", reference="RLS-1"
        )
        with pytest.raises(LedgerConflict, match="exceeds the available supplier credit"):
            settle_credit(
                owner,
                company.pk,
                "refund",
                credit.pk,
                uuid.uuid4(),
                amount="0.01",
                reference="RLS-2",
            )
        with pytest.raises(IntegrityError), transaction.atomic():
            PayableEntry.objects.filter(pk=credit.pk).update(amount=9)
        assert application.journal.status == "posted"
        assert ledger_net(setup.payable_account) == Decimal("23.25") + Decimal("3.25")
