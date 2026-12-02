"""Verified tenant scopes for requests and explicitly scoped background/CLI work."""

from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, transaction
from rest_framework.exceptions import NotFound

_tenant_id = ContextVar("tessuvra_tenant_id", default=None)


def current_tenant_id():
    return _tenant_id.get()


def authorized_tenant(user, tenant_id):
    from .models import TenantMembership

    try:
        tenant_id = UUID(str(tenant_id))
    except (ValueError, TypeError, AttributeError):
        raise NotFound("Customer account not found.") from None
    if not user.is_authenticated or not user.is_active:
        raise NotFound("Customer account not found.")
    if settings.ERP_DEPLOYMENT_MODE == "standalone":
        if tenant_id != settings.ERP_STANDALONE_TENANT_ID:
            raise NotFound("Customer account not found.")
    member = (
        TenantMembership.objects.select_related("tenant")
        .filter(
            user=user,
            tenant_id=tenant_id,
            is_active=True,
            tenant__is_active=True,
        )
        .first()
    )
    if member is None:
        raise NotFound("Customer account not found.")
    return member.tenant


def runtime_role_is_safe():
    if connection.vendor != "postgresql":
        return False
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT NOT (r.rolsuper OR r.rolbypassrls OR r.rolcreaterole OR r.rolcreatedb
            OR has_schema_privilege(current_user, 'public', 'CREATE')
            OR pg_has_role(current_user, (SELECT datdba FROM pg_database
                WHERE datname = current_database()), 'MEMBER') OR EXISTS (
                SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND (c.relname LIKE 'foundation_%%' OR c.relname LIKE 'masters_%%'
                    OR c.relname LIKE 'purchasing_%%' OR c.relname LIKE 'accounting_%%'
                    OR c.relname LIKE 'sales_%%')
                  AND pg_has_role(current_user, c.relowner, 'MEMBER') AND c.relrowsecurity
            ) OR EXISTS (
                SELECT 1 FROM pg_roles privileged
                WHERE (privileged.rolsuper OR privileged.rolbypassrls)
                  AND pg_has_role(current_user, privileged.oid, 'MEMBER')
            )) AND (SELECT count(*) = 48 FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname IN (
                    'foundation_company', 'foundation_membership',
                    'foundation_configurationrevision',
                    'foundation_workreference', 'foundation_auditevent',
                    'foundation_companyrole', 'foundation_invitation',
                    'masters_unit', 'masters_item', 'masters_partner',
                    'purchasing_approvalpolicy', 'purchasing_numbersequence',
                    'purchasing_requisition', 'purchasing_requisitionline',
                    'purchasing_approvaldecision', 'purchasing_documentcounter',
                    'purchasing_warehouse', 'purchasing_purchaseorder',
                    'purchasing_purchaseorderline', 'purchasing_goodsreceipt',
                    'purchasing_receiptline', 'purchasing_stockmovement',
                    'purchasing_stockdocument', 'purchasing_stockdocumentline',
                    'accounting_ledgersetup', 'accounting_account', 'accounting_accountingperiod',
                    'accounting_journalcounter', 'accounting_journalentry',
                    'accounting_journalline',
                    'accounting_stockvaluationsetup', 'accounting_stockposting',
                    'accounting_stockvalue', 'accounting_payablesetup',
                    'accounting_payableentry', 'accounting_payablematch',
                    'accounting_payableopening',
                    'accounting_bankstatement', 'accounting_bankstatementline',
                    'accounting_banklinematch',
                    'accounting_receivablesetup', 'accounting_receivableentry',
                    'accounting_receivableopening',
                    'sales_salesorder', 'sales_salesorderline',
                    'sales_salesfulfillment', 'sales_salesfulfillmentline', 'sales_salesreservation'
                ) AND c.relrowsecurity AND c.relforcerowsecurity)
            AND (SELECT count(*) = 51 FROM pg_trigger t
                JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname='public' AND (c.relname LIKE 'accounting_%%'
                    OR c.relname LIKE 'sales_%%'
                    OR c.relname IN ('purchasing_stockmovement','purchasing_goodsreceipt',
                        'purchasing_stockdocument','purchasing_stockdocumentline'))
                AND t.tgname IN ('acct_setup_guard','acct_account_guard','acct_period_guard',
                    'acct_entry_guard','acct_line_guard','acct_stock_setup_guard',
                    'acct_stock_posting_guard','acct_stock_value_guard','acct_stock_movement_guard',
                    'acct_stock_entry_guard','acct_payable_setup','acct_payable_entry',
                    'acct_payable_journal','acct_payable_receipt','acct_payable_return',
                    'acct_payable_account','acct_payable_stock_setup','acct_payable_match','acct_payable_return_match',
                    'acct_payable_opening','acct_payable_opening_commit',
                    'acct_bank_statement','acct_bank_line','acct_bank_import','acct_bank_group_match',
                    'sales_order_guard','sales_line_guard','sales_fulfillment_guard',
                    'sales_fulfillment_line_guard','sales_fulfilled_cancel_guard',
                    'acct_receivable_setup','acct_receivable_entry','acct_receivable_journal',
                    'acct_receivable_account','acct_receivable_stock_setup',
                    'acct_receivable_payable_setup','acct_receivable_fulfillment',
                    'acct_receivable_opening','acct_receivable_opening_commit',
                    'acct_customer_return_line','acct_customer_return_stock',
                    'sales_reservation_guard','sales_reservation_stock_lock',
                    'sales_reservation_stock_guard','sales_reservation_restore_guard',
                    'acct_stock_correction_header','acct_stock_correction_line','acct_stock_correction_move',
                    'acct_stock_correction_commit','acct_stock_correction_undo','acct_cutover_commit')
                AND NOT t.tgisinternal
                AND t.tgenabled IN ('O','A'))
            FROM pg_roles r WHERE r.rolname = current_user
        """)
        return cursor.fetchone()[0]


@contextmanager
def _database_scope(tenant_id):
    """Internal primitive. Call tenant_scope(actor, id) for application work."""
    with transaction.atomic():
        token = _tenant_id.set(tenant_id)
        previous = None
        failed = False
        try:
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SELECT current_setting('tessuvra.tenant_id', true)")
                    previous = cursor.fetchone()[0]
                    cursor.execute(
                        "SELECT set_config('tessuvra.tenant_id', %s, true)",
                        [str(tenant_id) if tenant_id else ""],
                    )
            yield
        except BaseException:
            failed = True
            raise
        finally:
            _tenant_id.reset(token)
            # A savepoint/transaction rollback restores SET LOCAL after database errors.
            if connection.vendor == "postgresql" and not failed and not connection.needs_rollback:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT set_config('tessuvra.tenant_id', %s, true)", [previous or ""]
                    )


@contextmanager
def tenant_scope(user, tenant_id):
    tenant = authorized_tenant(user, tenant_id)
    if settings.ERP_ENFORCE_RUNTIME_ROLE and not runtime_role_is_safe():
        raise ImproperlyConfigured("Use a non-owner PostgreSQL runtime role without BYPASSRLS.")
    with _database_scope(tenant.pk):
        yield tenant
