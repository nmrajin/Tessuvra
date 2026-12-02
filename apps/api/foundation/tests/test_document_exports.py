import uuid

import pytest

from accounting.models import Account, PayableEntry
from accounting.services import save_account, save_journal, save_setup
from accounting.valuation import company_day
from foundation.models import AuditEvent, Membership
from masters.models import Partner
from purchasing.models import Requisition

from .test_payables import command
from .test_receivables import prefix as company_prefix
from .test_receivables import prepared
from .test_report_exports import (
    INJECTION,
    assert_export_grants,
    audit_events,
    disable_modules,
    finance_state,
    parse,
)
from .test_sales_fulfillment import sales_state

pytestmark = pytest.mark.django_db
ACCOUNTING = "accounting.report_exported"


def guards(world, client, owner, company, base, action, report, filters=None, grant=403):
    """Page rejection, grants, foreign access and the row cap behave like the JSON list."""
    filters = filters or {}
    export = base + "export/"
    before = len(audit_events(company, action))
    assert client.get(export, {**filters, "page": 1}).status_code == 400
    assert len(audit_events(company, action)) == before
    client.force_login(world[1])
    denied = client.get(export, filters)
    assert denied.status_code == client.get(base, filters).status_code == grant
    assert not denied.has_header("Content-Disposition")
    client.force_login(world[2])
    assert client.get(export, filters).status_code == client.get(base, filters).status_code == 404
    client.force_login(owner)
    assert client.post(export, filters).status_code == 405
    assert len(audit_events(company, action)) == before


def over_limit(client, base, company, action, monkeypatch, filters=None):
    count = len(audit_events(company, action))
    monkeypatch.setattr("foundation.csv_export.MAX_ROWS", 0)
    limited = client.get(base + "export/", filters or {})
    assert limited.status_code == 409 and limited.data["code"] == "report_export_limit"
    assert not limited.has_header("Content-Disposition")
    assert len(audit_events(company, action)) == count


def last_event(company, action):
    return AuditEvent.objects.filter(company=company, action=action).latest("occurred_at")


def journal_body(state, reference, description):
    accounts = list(Account.objects.filter(company=state[1]).order_by("code")[:2])
    return {
        "entry_date": company_day(state[1]),
        "description": description,
        "reference": reference,
        "lines": [
            {
                "account_id": str(accounts[0].pk),
                "debit": "7.5",
                "credit": "0",
                "memo": INJECTION,
            },
            {
                "account_id": str(accounts[1].pk),
                "debit": "0",
                "credit": "7.5",
                "memo": "Second leg",
            },
        ],
    }


def test_journals_export_one_row_per_line_matching_json_filters_scope_and_audit(world, monkeypatch):
    state = finance_state(world)
    owner, company, *_, client, _, _ = state
    foreign_owner, foreign = world[2], world[4]
    save_journal(
        owner, company.pk, journal_body(state, INJECTION, "Draft entry"), client_token=uuid.uuid4()
    )
    base = company_prefix(company) + "journals/"
    today = company_day(company)
    for filters in [{}, {"status": "draft"}, {"status": "posted"}, {"search": "EXPORT-BILL"}]:
        listed = client.get(base, filters).json()
        assert listed["count"] >= 1
        response = client.get(base + "export/", filters)
        rows = parse(response)
        assert response["Content-Disposition"] == (
            f'attachment; filename="tessuvra-journals-{company.slug}-{today}.csv"'
        )
        expected = []
        for summary in listed["results"]:
            detail = client.get(base + f"{summary['id']}/").json()
            for line in detail["lines"]:
                expected.append((summary, line))
        assert len(rows) == len(expected)
        for row, (summary, line) in zip(rows, expected, strict=True):
            assert row["Journal number"] == (summary["number"] or "")
            assert row["Entry date"] == summary["entry_date"]
            assert row["Status"] == summary["status"] and row["Origin"] == summary["origin"]
            assert row["Period"] == summary["period_code"]
            assert row["Currency"] == summary["currency"]
            assert row["Description"].lstrip("'") == summary["description"]
            assert row["Reference"].lstrip("'") == summary["reference"]
            assert row["Line"] == str(line["position"])
            assert row["Account code"] == line["account_code"]
            assert row["Account name"] == line["account_name"]
            assert row["Debit"] == line["debit"] and row["Credit"] == line["credit"]
            assert row["Line memo"].lstrip("'") == line["memo"]
        event = last_event(company, ACCOUNTING)
        assert event.metadata == {"report": "journals", "filters": filters, "rows": len(rows)}
    drafts = parse(client.get(base + "export/", {"status": "draft"}))
    assert {row["Reference"] for row in drafts} == {"'" + INJECTION}
    assert {row["Line memo"] for row in drafts} == {"'" + INJECTION, "Second leg"}
    assert all(row["Journal number"] == "" for row in drafts)
    assert all(INJECTION not in row.values() for row in drafts)
    guards(world, client, owner, company, base, ACCOUNTING, "journals")
    # Another company's ledger never appears here, and ours never appears there.
    from foundation.services import create_draft, current_revision, publish_revision

    revision = current_revision(foreign)
    payload = {**revision.payload, "modules": ["finance"]}
    publish_revision(
        foreign_owner,
        foreign.pk,
        create_draft(foreign_owner, foreign.pk, payload, revision.version).pk,
    )
    save_setup(foreign_owner, foreign.pk, 0, 2, True)
    save_account(
        foreign_owner,
        foreign.pk,
        {"code": "B100", "name": "Beta private", "kind": "asset", "is_active": True},
    )
    mine = client.get(base + "export/").content.decode("utf-8-sig")
    assert "Beta private" not in mine
    client.force_login(foreign_owner)
    theirs = client.get(company_prefix(foreign) + "journals/export/")
    assert theirs.status_code == 200 and parse(theirs) == []
    client.force_login(owner)
    disable_modules(owner, company)
    assert client.get(base + "export/").status_code == client.get(base).status_code == 200
    over_limit(client, base, company, ACCOUNTING, monkeypatch)


def test_journals_export_counts_lines_against_the_row_cap(world, monkeypatch):
    state = finance_state(world)
    owner, company, *_, client, _, _ = state
    save_journal(
        owner, company.pk, journal_body(state, "TWO-LINES", "Two lines"), client_token=uuid.uuid4()
    )
    base = company_prefix(company) + "journals/"
    monkeypatch.setattr("foundation.csv_export.MAX_ROWS", 3)
    assert len(parse(client.get(base + "export/", {"search": "TWO-LINES"}))) == 2
    assert client.get(base + "export/").status_code == 409


def test_supplier_documents_export_matches_json_filters_scope_and_formula_protection(
    world, monkeypatch
):
    state = finance_state(world)
    owner, company, *_, client, _, _ = state
    bill = PayableEntry.objects.get(company=company, kind="bill")
    command(state, "payment", bill, "5", INJECTION)
    base = company_prefix(company) + "payables/"
    today = company_day(company)
    for filters in [
        {},
        {"kind": "bill"},
        {"kind": "payment"},
        {"search": "EXPORT"},
        {"bill_id": str(bill.pk)},
        {"search": "no-such-document"},
    ]:
        listed = client.get(base, filters).json()
        response = client.get(base + "export/", filters)
        rows = parse(response)
        assert response["Content-Disposition"] == (
            f'attachment; filename="tessuvra-supplier-documents-{company.slug}-{today}.csv"'
        )
        assert len(rows) == listed["count"]
        for row, expected in zip(rows, listed["results"], strict=True):
            assert row["Entry date"] == expected["entry_date"] and row["Kind"] == expected["kind"]
            assert row["Number"] == expected["number"]
            assert row["Supplier"] == expected["supplier_name"]
            assert row["Reference"].lstrip("'") == expected["reference"]
            assert row["Amount"] == expected["amount"] and row["Currency"] == expected["currency"]
            assert row["Accrual"] == expected["accrual"]
            assert row["Service cost"] == expected["service_cost"]
            assert row["Outstanding"] == (expected["outstanding"] or "")
            assert row["Due date"] == (expected["due_date"] or "")
            assert row["Cash or bank account code"] == (expected["bank_account"] or {}).get(
                "code", ""
            )
            assert row["Service credit account code"] == (expected["service_account"] or {}).get(
                "code", ""
            )
            assert row["Receipt"] == (expected["receipt_number"] or "")
            assert row["Matched to receipts"] == ("true" if expected["has_matches"] else "false")
        event = last_event(company, ACCOUNTING)
        assert event.metadata == {
            "report": "supplier_documents",
            "filters": filters,
            "rows": len(rows),
        }
    bills = parse(client.get(base + "export/", {"kind": "bill"}))
    assert [row["Reference"] for row in bills] == ["EXPORT-BILL"]
    payments = parse(client.get(base + "export/", {"kind": "payment"}))
    assert [row["Reference"] for row in payments] == ["'" + INJECTION]
    assert bills[0]["Outstanding"] == "19.6900"
    guards(world, client, owner, company, base, ACCOUNTING, "supplier_documents")
    disable_modules(owner, company)
    assert client.get(base + "export/").status_code == client.get(base).status_code == 200
    over_limit(client, base, company, ACCOUNTING, monkeypatch)


def test_customer_documents_export_matches_json_filters_scope_and_formula_protection(
    world, monkeypatch
):
    from accounting.receivables import post as post_receivable

    actor, company, delivery, _, client = prepared(world, stock=False)
    today = company_day(company)
    invoice, _ = post_receivable(
        actor, company.pk, "invoice", delivery.pk, uuid.uuid4(), due_date=today
    )
    post_receivable(
        actor, company.pk, "collection", invoice.pk, uuid.uuid4(), reference=INJECTION, amount="5"
    )
    base = company_prefix(company) + "receivables/"
    for filters in [
        {},
        {"open_only": "true"},
        {"credit_only": "true"},
        {"invoice_id": str(invoice.pk)},
        {"search": "no-such-document"},
    ]:
        listed = client.get(base, filters).json()
        response = client.get(base + "export/", filters)
        rows = parse(response)
        assert response["Content-Disposition"] == (
            f'attachment; filename="tessuvra-customer-documents-{company.slug}-{today}.csv"'
        )
        assert len(rows) == listed["count"]
        for row, expected in zip(rows, listed["results"], strict=True):
            assert row["Entry date"] == expected["entry_date"] and row["Kind"] == expected["kind"]
            assert row["Customer"] == expected["customer_name"]
            assert row["Reference"].lstrip("'") == expected["reference"]
            assert row["Fulfillment"] == expected["fulfillment_number"]
            assert row["Sales order"] == expected["order_number"]
            assert row["Amount"] == expected["amount"] and row["Currency"] == expected["currency"]
            assert row["Outstanding"] == (expected["outstanding"] or "")
            assert row["Due date"] == (expected["due_date"] or "")
            assert row["Cash or bank account code"] == (expected["bank_account"] or {}).get(
                "code", ""
            )
            assert row["Service credit account code"] == (expected["service_account"] or {}).get(
                "code", ""
            )
        event = last_event(company, ACCOUNTING)
        assert event.metadata == {
            "report": "customer_documents",
            "filters": filters,
            "rows": len(rows),
        }
    everything = parse(client.get(base + "export/"))
    assert {row["Customer"] for row in everything} == {"Customer"}
    assert "'" + INJECTION in {row["Reference"] for row in everything}
    assert {row["Kind"] for row in everything} >= {"invoice", "collection"}
    assert [
        r["Outstanding"] for r in parse(client.get(base + "export/", {"open_only": "true"}))
    ] == ["15.0000"]
    guards(world, client, actor, company, base, ACCOUNTING, "customer_documents")
    disable_modules(actor, company)
    assert client.get(base + "export/").status_code == client.get(base).status_code == 200
    over_limit(client, base, company, ACCOUNTING, monkeypatch)


def test_sales_orders_export_matches_json_filters_scope_and_formula_protection(world, monkeypatch):
    from sales.services import confirm

    actor, company, item, _, order, client, _ = sales_state(world, stock=False)
    customer = Partner.objects.get(company=company, is_customer=True)
    second, _ = confirm(
        actor,
        company.pk,
        customer.pk,
        uuid.uuid4(),
        [{"item_id": order.lines.first().item_id, "quantity": "1", "unit_price": "3"}],
        reference=INJECTION,
    )
    base = company_prefix(company) + "sales-orders/"
    today = company_day(company)
    for filters in [{}, {"search": "customer"}, {"search": second.number}, {"search": "nothing"}]:
        listed = client.get(base, filters).json()
        response = client.get(base + "export/", filters)
        rows = parse(response)
        assert response["Content-Disposition"] == (
            f'attachment; filename="tessuvra-sales-orders-{company.slug}-{today}.csv"'
        )
        assert len(rows) == listed["count"]
        for row, expected in zip(rows, listed["results"], strict=True):
            assert row["Order number"] == expected["number"]
            assert row["Created"] == expected["created_at"]
            assert row["Customer code"] == expected["customer_snapshot"]["code"]
            assert row["Customer name"] == expected["customer_snapshot"]["name"]
            assert row["Reference"].lstrip("'") == expected["reference"]
            assert row["Currency"] == expected["currency"] and row["Total"] == expected["total"]
            assert row["Status"] == expected["status"]
        event = last_event(company, "sales.report_exported")
        assert event.metadata == {
            "report": "sales_orders",
            "filters": {"search": filters["search"]} if filters else {},
            "rows": len(rows),
        }
    assert {row["Reference"] for row in parse(client.get(base + "export/"))} == {
        "'" + INJECTION,
        "",
    }
    guards(world, client, actor, company, base, "sales.report_exported", "sales_orders")
    disable_modules(actor, company)
    assert client.get(base + "export/").status_code == client.get(base).status_code == 200
    over_limit(client, base, company, "sales.report_exported", monkeypatch)


def test_purchase_orders_export_matches_json_filters_scope_and_formula_protection(
    world, monkeypatch
):
    from .test_fulfillment import ordered

    owner, company, _, _, order, client = ordered(world)
    Requisition.objects.filter(pk=order.requisition_id).update(title=INJECTION)
    base = company_prefix(company) + "purchase-orders/"
    today = company_day(company)
    for filters in [{}, {"search": order.number}, {"search": "HYPERLINK"}, {"search": "nothing"}]:
        listed = client.get(base, filters).json()
        response = client.get(base + "export/", filters)
        rows = parse(response)
        assert response["Content-Disposition"] == (
            f'attachment; filename="tessuvra-purchase-orders-{company.slug}-{today}.csv"'
        )
        assert len(rows) == listed["count"]
        for row, expected in zip(rows, listed["results"], strict=True):
            assert row["Order number"] == expected["number"]
            assert row["Created"] == expected["created_at"]
            assert row["Requisition number"] == expected["requisition_number"]
            assert row["Requisition title"] == "'" + expected["title"]
            assert row["Supplier code"] == expected["supplier_snapshot"]["code"]
            assert row["Supplier name"] == expected["supplier_snapshot"]["name"]
            assert row["Currency"] == expected["currency"] and row["Total"] == expected["total"]
            assert row["Status"] == expected["status"]
        event = last_event(company, "purchasing.report_exported")
        assert event.metadata == {
            "report": "purchase_orders",
            "filters": filters,
            "rows": len(rows),
        }
    (row,) = parse(client.get(base + "export/"))
    assert row["Total"] == "24.6912" and row["Requisition title"] == "'" + INJECTION
    role = Membership.objects.get(user=world[1], company=company).custom_role
    role.permissions = [grant for grant in role.permissions if grant != "purchasing.read"]
    role.save()
    guards(world, client, owner, company, base, "purchasing.report_exported", "purchase_orders")
    disable_modules(owner, company)
    assert client.get(base + "export/").status_code == client.get(base).status_code == 200
    over_limit(client, base, company, "purchasing.report_exported", monkeypatch)


def test_document_exports_need_a_dedicated_export_grant(world):
    owner, company, *_, client, _, _ = finance_state(world)
    base = company_prefix(company)
    cases = [
        (base + "journals/export/", {}, ["finance.read"], "finance.export"),
        (base + "payables/export/", {}, ["finance.read", "payables.read"], "finance.export"),
        (base + "purchase-orders/export/", {}, ["purchasing.read"], "orders.export"),
    ]
    assert_export_grants(world, owner, company, client, cases)


def test_customer_document_and_sales_order_exports_need_export_grants(world):
    owner, company, _, _, client = prepared(world, stock=False)
    base = company_prefix(company)
    cases = [
        (
            base + "receivables/export/",
            {},
            ["finance.read", "receivables.read"],
            "finance.export",
        ),
        (base + "sales-orders/export/", {}, ["sales.read"], "orders.export"),
    ]
    assert_export_grants(world, owner, company, client, cases)
