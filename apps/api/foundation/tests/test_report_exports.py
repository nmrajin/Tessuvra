import csv
import uuid
from datetime import timedelta
from io import StringIO

import pytest

from accounting.models import Account
from accounting.receivables import post as post_receivable
from accounting.services import save_account, save_setup
from accounting.valuation import company_day
from foundation.models import AuditEvent, CompanyRole, Membership
from foundation.services import create_draft, current_revision, publish_revision
from masters.models import Item, Partner

from .test_payables import command, supplier_setup
from .test_receivables import prefix as company_prefix
from .test_receivables import prepared
from .test_valuation import receive

pytestmark = pytest.mark.django_db
INJECTION = "=HYPERLINK(1)"


def parse(response):
    assert response.status_code == 200, getattr(response, "data", response.content)
    assert response["Content-Type"] == "text/csv; charset=utf-8"
    assert response["Cache-Control"] == "no-store"
    assert response.content.startswith(b"\xef\xbb\xbf")
    return list(csv.DictReader(StringIO(response.content.decode("utf-8-sig"))))


def audit_events(company, action):
    return list(AuditEvent.objects.filter(company=company, action=action))


def disable_modules(owner, company):
    revision = current_revision(company)
    payload = {**revision.payload, "modules": ["projects"]}
    publish_revision(
        owner, company.pk, create_draft(owner, company.pk, payload, revision.version).pk
    )


def assert_export_grants(world, owner, company, client, cases):
    """Each export needs its read grants plus a dedicated export grant; admins have both."""
    reader = world[1]
    member = Membership.objects.get(user=reader, company=company)
    previous = member.custom_role_id
    for path, params, reads, export in cases:
        for grants, expected in [(reads, 403), ([*reads, export], 200)]:
            role, _ = CompanyRole.objects.update_or_create(
                company=company, name="Export check", defaults={"permissions": grants}
            )
            Membership.objects.filter(pk=member.pk).update(custom_role=role)
            client.force_login(reader)
            response = client.get(path, params)
            assert response.status_code == expected, (path, grants, response.status_code)
            assert response.has_header("Content-Disposition") is (expected == 200)
            assert client.get(path.removesuffix("export/"), params).status_code == 200
        client.force_login(owner)
        assert client.get(path, params).status_code == 200, path
    Membership.objects.filter(pk=member.pk).update(custom_role=previous)


def finance_state(world):
    state, _ = supplier_setup(world)
    receipt = receive(state, "2")
    command(state, "bill", receipt, "24.69", "EXPORT-BILL")
    return state


def test_trial_balance_export_matches_json_totals_scope_and_audit(world):
    state = finance_state(world)
    owner, company, *_, client, _, _ = state
    foreign_owner, foreign = world[2], world[4]
    today = company_day(company)
    save_account(
        owner, company.pk, {"code": "9999", "name": INJECTION, "kind": "asset", "is_active": True}
    )
    base = company_prefix(company) + "trial-balance/"
    report = client.get(base, {"as_of": today}).json()
    response = client.get(base + "export/", {"as_of": today})
    rows = parse(response)
    assert response["Content-Disposition"] == (
        f'attachment; filename="tessuvra-trial-balance-{company.slug}-{today}.csv"'
    )
    *accounts, total = rows
    assert [row["Account code"] for row in accounts] == [r["code"] for r in report["results"]]
    for row, expected in zip(accounts, report["results"], strict=True):
        assert row["As of"] == str(today) and row["Currency"] == report["currency"]
        assert row["Account type"] == expected["kind"]
        assert row["Active"] == ("true" if expected["is_active"] else "false")
        assert row["Debit total"] == expected["debit_total"]
        assert row["Credit total"] == expected["credit_total"]
        assert row["Balance debit"] == expected["balance_debit"]
        assert row["Balance credit"] == expected["balance_credit"]
    assert {row["Account name"] for row in accounts} >= {"'" + INJECTION}
    assert total["Account code"] == "Total"
    assert total["Debit total"] == report["total_debits"] != "0.0000"
    assert total["Credit total"] == report["total_credits"]
    assert total["Balance debit"] == report["total_balance_debits"]
    assert total["Balance credit"] == report["total_balance_credits"]
    (event,) = audit_events(company, "accounting.report_exported")
    assert event.metadata == {
        "report": "trial_balance",
        "as_of": str(today),
        "rows": len(accounts),
    }
    assert client.get(base + "export/", {"as_of": today, "page": 1}).status_code == 400
    assert client.get(base + "export/").status_code == 400
    assert client.post(base + "export/", {"as_of": today}).status_code == 405
    # Another company's ledger never leaks into this export, and vice versa.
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
    mine = client.get(base + "export/", {"as_of": today}).content.decode("utf-8-sig")
    assert "Beta private" not in mine and "B100" not in mine
    client.force_login(foreign_owner)
    theirs = client.get(
        company_prefix(foreign) + "trial-balance/export/", {"as_of": today}
    ).content.decode("utf-8-sig")
    assert "Beta private" in theirs and INJECTION not in theirs
    assert client.get(base + "export/", {"as_of": today}).status_code == 404
    assert Account.objects.filter(company=foreign).count() == 1


def test_trial_balance_export_permission_module_state_and_limit(world, monkeypatch):
    state = finance_state(world)
    owner, company, *_, client, _, _ = state
    today = company_day(company)
    base = company_prefix(company) + "trial-balance/"
    client.force_login(world[1])
    assert client.get(base, {"as_of": today}).status_code == 403
    denied = client.get(base + "export/", {"as_of": today})
    assert denied.status_code == 403 and not denied.has_header("Content-Disposition")
    client.force_login(owner)
    disable_modules(owner, company)
    assert (
        client.get(base + "export/", {"as_of": today}).status_code
        == client.get(base, {"as_of": today}).status_code
        == 200
    )
    events = len(audit_events(company, "accounting.report_exported"))
    monkeypatch.setattr("foundation.csv_export.MAX_ROWS", 1)
    limited = client.get(base + "export/", {"as_of": today})
    assert limited.status_code == 409 and limited.data["code"] == "report_export_limit"
    assert "Narrow the filters" in limited.data["detail"]
    assert not limited.has_header("Content-Disposition")
    assert len(audit_events(company, "accounting.report_exported")) == events


def test_supplier_aging_export_matches_json_scope_and_formula_protection(world, monkeypatch):
    state = finance_state(world)
    owner, company, *_, client, _, _ = state
    today = company_day(company)
    Partner.objects.filter(company=company, is_supplier=True).update(name=INJECTION)
    base = company_prefix(company) + "payables/aging/"
    as_of = today + timedelta(days=45)
    report = client.get(base, {"as_of": as_of}).json()
    assert report["count"] == 1
    response = client.get(base + "export/", {"as_of": as_of})
    row, total, ledger, difference = parse(response)
    assert response["Content-Disposition"] == (
        f'attachment; filename="tessuvra-supplier-aging-{company.slug}-{as_of}.csv"'
    )
    expected = report["results"][0]
    assert row["Supplier code"] == expected["supplier_code"]
    assert row["Supplier name"] == "'" + INJECTION
    for header, key in [
        ("Current", "current"),
        ("Overdue 1-30 days", "overdue_1_30"),
        ("Overdue 31-60 days", "overdue_31_60"),
        ("Overdue 61-90 days", "overdue_61_90"),
        ("Overdue 91+ days", "overdue_91_plus"),
        ("Credits", "supplier_credits"),
        ("Net", "net"),
    ]:
        assert row[header] == expected[key] == report["totals"][key] == total[header]
    assert row["Overdue 31-60 days"] == "24.6900"
    assert total["Supplier code"] == "Total"
    assert ledger["Supplier code"] == "Ledger control total"
    assert ledger["Net"] == report["ledger_total"]
    assert difference["Supplier code"] == "Difference" and difference["Net"] == "0.0000"
    assert row["As of"] == str(as_of) and row["Currency"] == report["currency"]
    (event,) = audit_events(company, "accounting.report_exported")
    assert event.metadata == {"report": "supplier_aging", "as_of": str(as_of), "rows": 1}
    assert client.get(base + "export/", {"as_of": as_of, "page": 1}).status_code == 400
    assert client.get(base + "export/", {"as_of": "wrong"}).status_code == 400
    # Reads follow the JSON endpoint's grants, module state and company scope.
    client.force_login(world[1])
    assert client.get(base + "export/", {"as_of": as_of}).status_code == 403
    client.force_login(world[2])
    foreign = client.get(base + "export/", {"as_of": as_of})
    assert foreign.status_code == client.get(base, {"as_of": as_of}).status_code == 404
    client.force_login(owner)
    disable_modules(owner, company)
    assert (
        client.get(base + "export/", {"as_of": as_of}).status_code
        == client.get(base, {"as_of": as_of}).status_code
        == 200
    )
    exported = len(audit_events(company, "accounting.report_exported"))
    monkeypatch.setattr("foundation.csv_export.MAX_ROWS", 0)
    limited = client.get(base + "export/", {"as_of": as_of})
    assert limited.status_code == 409 and limited.data["code"] == "report_export_limit"
    assert len(audit_events(company, "accounting.report_exported")) == exported


def test_customer_aging_export_matches_json_scope_and_formula_protection(world, monkeypatch):
    actor, company, delivery, _, client = prepared(world, stock=False)
    today = company_day(company)
    post_receivable(actor, company.pk, "invoice", delivery.pk, uuid.uuid4(), due_date=today)
    Partner.objects.filter(company=company, is_customer=True).update(name=INJECTION)
    base = company_prefix(company) + "receivables/aging/"
    as_of = today + timedelta(days=31)
    report = client.get(base, {"as_of": as_of}).json()
    assert report["count"] == 1
    response = client.get(base + "export/", {"as_of": as_of})
    row, total, ledger, difference = parse(response)
    assert response["Content-Disposition"] == (
        f'attachment; filename="tessuvra-customer-aging-{company.slug}-{as_of}.csv"'
    )
    expected = report["results"][0]
    assert row["Customer code"] == expected["customer_code"] == "CUST"
    assert row["Customer name"] == "'" + INJECTION
    assert row["Overdue 31-60 days"] == expected["overdue_31_60"] == "20.0000"
    assert row["Credits"] == expected["customer_credits"]
    assert row["Net"] == total["Net"] == report["totals"]["net"] == "20.0000"
    assert total["Customer code"] == "Total"
    assert ledger["Net"] == report["ledger_total"] and difference["Net"] == "0.0000"
    (event,) = audit_events(company, "accounting.report_exported")
    assert event.metadata == {"report": "customer_aging", "as_of": str(as_of), "rows": 1}
    assert client.get(base + "export/", {"as_of": as_of, "page": 1}).status_code == 400
    client.force_login(world[1])
    assert client.get(base + "export/", {"as_of": as_of}).status_code == 403
    client.force_login(world[2])
    assert (
        client.get(base + "export/", {"as_of": as_of}).status_code
        == client.get(base, {"as_of": as_of}).status_code
        == 404
    )
    client.force_login(actor)
    disable_modules(actor, company)
    assert (
        client.get(base + "export/", {"as_of": as_of}).status_code
        == client.get(base, {"as_of": as_of}).status_code
        == 200
    )
    exported = len(audit_events(company, "accounting.report_exported"))
    monkeypatch.setattr("foundation.csv_export.MAX_ROWS", 0)
    limited = client.get(base + "export/", {"as_of": as_of})
    assert limited.status_code == 409 and limited.data["code"] == "report_export_limit"
    assert len(audit_events(company, "accounting.report_exported")) == exported


def test_stock_balances_export_matches_json_filters_scope_and_limit(world, monkeypatch):
    state = finance_state(world)
    owner, company, item, warehouse, _, client, _, _ = state
    foreign_owner, foreign = world[2], world[4]
    Item.objects.filter(pk=item.pk).update(name=INJECTION)
    base = company_prefix(company) + "stock-balances/"
    report = client.get(base).json()
    assert report["count"] == 1
    response = client.get(base + "export/")
    (row,) = parse(response)
    today = company_day(company)
    assert response["Content-Disposition"] == (
        f'attachment; filename="tessuvra-stock-balances-{company.slug}-{today}.csv"'
    )
    expected = report["results"][0]
    assert row["Warehouse code"] == expected["warehouse_code"] == warehouse.code
    assert row["Item code"] == expected["item_code"] and row["Unit"] == expected["unit_code"]
    assert row["Item name"] == "'" + INJECTION
    assert row["Quantity"] == expected["quantity"] == "2.000000"
    assert row["Reserved quantity"] == expected["reserved_quantity"] == "0.000000"
    assert row["Available quantity"] == expected["available_quantity"] == "2.000000"
    (event,) = audit_events(company, "inventory.report_exported")
    assert event.metadata == {"report": "stock_balances", "filters": {}, "rows": 1}
    # Filters behave exactly like the JSON report.
    for filters in [
        {"search": "no-such-item"},
        {"search": item.code},
        {"warehouse_id": str(warehouse.pk)},
        {"item_id": str(uuid.uuid4())},
    ]:
        assert (
            len(parse(client.get(base + "export/", filters)))
            == (client.get(base, filters).json()["count"])
        )
    assert client.get(base + "export/", {"page": 1}).status_code == 400
    assert client.get(base + "export/", {"unknown": 1}).status_code == 400
    seen = [e.metadata["filters"] for e in audit_events(company, "inventory.report_exported")]
    assert {"search": "no-such-item"} in seen and {} in seen
    assert all("rows" not in f for f in seen)
    client.force_login(world[1])
    assert client.get(base + "export/").status_code == 403
    client.force_login(foreign_owner)
    assert client.get(base + "export/").status_code == client.get(base).status_code == 404
    other = client.get(company_prefix(foreign) + "stock-balances/export/")
    assert other.status_code == 200 and len(parse(other)) == 0
    assert INJECTION not in other.content.decode("utf-8-sig")
    client.force_login(owner)
    disable_modules(owner, company)
    assert client.get(base + "export/").status_code == client.get(base).status_code == 200
    count = len(audit_events(company, "inventory.report_exported"))
    monkeypatch.setattr("foundation.csv_export.MAX_ROWS", 0)
    limited = client.get(base + "export/")
    assert limited.status_code == 409 and limited.data["code"] == "report_export_limit"
    assert not limited.has_header("Content-Disposition")
    assert len(audit_events(company, "inventory.report_exported")) == count


def test_report_exports_need_a_dedicated_export_grant(world):
    owner, company, *_, client, _, _ = finance_state(world)
    base = company_prefix(company)
    day = {"as_of": company_day(company)}
    cases = [
        (base + "trial-balance/export/", day, ["finance.read"], "finance.export"),
        (
            base + "payables/aging/export/",
            day,
            ["finance.read", "payables.read"],
            "finance.export",
        ),
        (base + "stock-balances/export/", {}, ["inventory.read"], "inventory.export"),
    ]
    assert_export_grants(world, owner, company, client, cases)


def test_customer_aging_export_needs_a_dedicated_export_grant(world):
    owner, company, _, _, client = prepared(world, stock=False)
    path = company_prefix(company) + "receivables/aging/export/"
    reads = ["finance.read", "receivables.read"]
    day = {"as_of": company_day(company)}
    assert_export_grants(world, owner, company, client, [(path, day, reads, "finance.export")])
