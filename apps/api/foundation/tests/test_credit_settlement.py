from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import IntegrityError, connection, connections, transaction

from accounting.models import JournalEntry, JournalLine, ReceivableEntry
from accounting.receivables import post, post_return, settle_credit
from accounting.services import LedgerConflict, _post, ledger_for, period_for
from accounting.valuation import company_day
from foundation.tenancy import tenant_scope
from masters.models import Partner
from masters.services import save_master
from sales.services import confirm, fulfill

from .test_customer_returns import invoiced, payload
from .test_receivables import prefix
from .test_valuation import net

pytestmark = pytest.mark.django_db


def paid_return(world):
    actor, company, _, _, invoice, line, client, _, mappings = invoiced(world)
    collection, _ = post(
        actor, company.pk, "collection", invoice.pk, uuid4(), reference="FULL", amount="24.69"
    )
    credit, _ = post_return(actor, company.pk, invoice.pk, **payload(line))
    return actor, company, invoice, collection, credit, client, mappings


def destination(actor, company, source, customer_id=None):
    service = source.fulfillment.order.lines.get(item__kind="service")
    order, _ = confirm(
        actor,
        company.pk,
        customer_id or source.fulfillment.order.customer_id,
        uuid4(),
        [{"item_id": str(service.item_id), "quantity": "1", "unit_price": "12.3456"}],
    )
    delivery, _ = fulfill(
        actor,
        company.pk,
        order.pk,
        order.version,
        uuid4(),
        [{"order_line_id": str(order.lines.get().pk), "quantity": "1"}],
    )
    invoice, _ = post(
        actor, company.pk, "invoice", delivery.pk, uuid4(), due_date=company_day(company)
    )
    return invoice


def test_customer_credit_applies_refunds_reconciles_and_reverses(world):
    actor, company, source, collection, credit, client, mappings = paid_return(world)
    target = destination(actor, company, source)
    other = save_master(
        Partner, actor, company.pk, {"code": "OTHER", "name": "Other buyer", "is_customer": True}
    )
    other_invoice = destination(actor, company, source, other.pk)
    root = prefix(company) + "receivables/"
    apply = root + f"{source.pk}/credit-applications/"
    refunds = root + f"{source.pk}/refunds/"

    def command(path, **values):
        request = {"client_token": str(uuid4()), **values}
        return client.post(path, request, format="json")

    def outstanding(invoice):
        return client.get(root + f"{invoice.pk}/").json()["outstanding"]

    eligible = client.get(apply).json()
    assert [row["id"] for row in eligible["results"]] == [str(target.pk)]
    assert command(apply, amount="1", target_id=str(other_invoice.pk)).status_code == 404
    assert command(apply, amount="1", target_id=str(source.pk)).status_code == 404
    assert command(refunds, amount="12.36", reference="OVER").status_code == 409

    body = {"client_token": str(uuid4()), "amount": "7.25", "target_id": str(target.pk)}
    applied = client.post(apply, body, format="json")
    assert applied.status_code == 201, applied.data
    assert client.post(apply, body, format="json").status_code == 200
    assert client.post(apply, {**body, "amount": "7.24"}, format="json").status_code == 409
    transfer = ReceivableEntry.objects.get(pk=applied.json()["id"])
    assert transfer.reference.startswith("CA-") and transfer.target_invoice_id == target.pk
    assert list(transfer.journal.lines.values_list("memo", flat=True)) == [
        source.reference,
        target.reference,
    ]
    assert net(transfer.journal, mappings["receivable_account_id"]) == 0
    assert net(transfer.journal, mappings["bank_account_id"]) == 0
    assert outstanding(source) == "-5.1000" and outstanding(target) == "5.1000"
    aging = client.get(root + "aging/", {"as_of": company_day(company)}).json()
    assert aging["count"] == 2
    buyer = next(row for row in aging["results"] if row["customer_code"] == "CUST")
    assert buyer["current"] == buyer["customer_credits"] == "5.1000"
    assert buyer["net"] == "0.0000"
    assert aging["totals"]["current"] == "17.4500"
    assert aging["totals"]["net"] == aging["ledger_total"] == "12.3500"
    assert aging["difference"] == "0.0000"
    assert [row["id"] for row in client.get(root, {"credit_only": True}).json()["results"]] == [
        str(source.pk)
    ]
    assert client.get(root, {"invoice_id": target.pk}).json()["results"][0]["id"] == str(
        transfer.pk
    )
    assert (
        command(root + f"{target.pk}/collections/", amount="5.11", reference="TOO-MUCH").status_code
        == 409
    )

    refund = command(refunds, amount="5.10", reference="REF-1")
    assert refund.status_code == 201, refund.data
    payment = ReceivableEntry.objects.get(pk=refund.json()["id"])
    assert net(payment.journal, mappings["bank_account_id"]) == Decimal("-5.10")
    assert net(payment.journal, mappings["receivable_account_id"]) == Decimal("5.10")
    assert outstanding(source) == "0.0000"
    report = client.get(root + "summary/").json()
    assert report["total"] == report["ledger_total"] == "17.4500"
    assert report["customer_credits"] == report["difference"] == "0.0000"

    def undo(row):
        return command(root + f"{row.pk}/reverse/", note="Correct settlement")

    assert undo(collection).status_code == 409
    assert undo(credit).status_code == 409
    assert undo(target).status_code == 409
    assert undo(payment).status_code == 201
    assert outstanding(source) == "-5.1000"
    assert undo(transfer).status_code == 201
    assert outstanding(source) == "-12.3500" and outstanding(target) == "12.3500"
    assert undo(credit).status_code == 201
    assert outstanding(source) == "0.0000"


@pytest.mark.django_db(transaction=True)
def test_postgres_competing_refund_and_application_spend_credit_once(world):
    if connection.vendor != "postgresql":
        pytest.skip("Concurrent credit settlement needs PostgreSQL.")
    actor, company, source, _, _, _, _ = paid_return(world)
    target = destination(actor, company, source)
    barrier = Barrier(2)

    def attempt(kind):
        try:
            barrier.wait(timeout=10)
            with tenant_scope(actor, company.tenant_id):
                settle_credit(
                    actor,
                    company.pk,
                    kind,
                    source.pk,
                    uuid4(),
                    amount="12.35",
                    **({"reference": "REF-1"} if kind == "refund" else {"target_id": target.pk}),
                )
            return True
        except LedgerConflict:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(attempt, ["refund", "apply_credit"])) == [False, True]
    assert ReceivableEntry.objects.filter(kind__in=["refund", "apply_credit"]).count() == 1


@pytest.mark.django_db(transaction=True)
def test_postgres_rechecks_a_draft_application_at_journal_posting(world, runtime_role):
    actor, company, source, _, _, _, mappings = paid_return(world)
    target = destination(actor, company, source)
    with runtime_role(), tenant_scope(actor, company.tenant_id):
        amount = Decimal("12.35")
        date = company_day(company)
        journal = JournalEntry.objects.create(
            company=company,
            ledger=ledger_for(company),
            period=period_for(company, date),
            entry_date=date,
            reference="CA-DIRECT",
            client_token=uuid4(),
            creation_hash="direct",
            description="Prepared before customer refund",
            independent_posting=False,
            preparer_ids=[str(actor.pk)],
            created_by=actor,
            updated_by=actor,
            origin="receivable",
        )
        ReceivableEntry.objects.create(
            company=company,
            setup=source.setup,
            fulfillment=source.fulfillment,
            invoice=source,
            target_invoice=target,
            journal=journal,
            kind="apply_credit",
            amount=amount,
            reference=journal.reference,
            client_token=uuid4(),
            creation_hash=journal.creation_hash,
            created_by=actor,
        )
        for position, (debit, credit) in enumerate(((amount, 0), (0, amount)), 1):
            JournalLine.objects.create(
                company=company,
                journal=journal,
                account_id=mappings["receivable_account_id"],
                position=position,
                debit=debit,
                credit=credit,
            )
        settle_credit(
            actor, company.pk, "refund", source.pk, uuid4(), amount="1", reference="SOME-REFUND"
        )
        with pytest.raises(IntegrityError, match="available invoice credit"), transaction.atomic():
            _post(actor, journal)
        journal.refresh_from_db()
        assert journal.status == "draft"
