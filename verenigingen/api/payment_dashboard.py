import traceback
from typing import Any, Dict

import frappe
from frappe import _
from frappe.utils import add_months, flt, getdate, today

from verenigingen.services.billing.billing_period_calculator import add_billing_periods, get_period_length
from verenigingen.utils.boolean_utils import cbool
from verenigingen.utils.constants import Limits, Membership, PaymentStatus, Roles
from verenigingen.utils.csv_safety import neutralise_csv_cell
from verenigingen.utils.error_handling import cache_with_ttl
from verenigingen.utils.member_utils import get_member_name_for_user
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.performance_utils import performance_monitor

# Import security decorators
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    api_security_framework,
    get_security_framework,
)
from verenigingen.utils.security.audit_emitter import get_audit_emitter
from verenigingen.utils.security.staff_operation_gate import holds_staff_profile
from verenigingen.utils.security.types import SecurityLevel
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.utils.mandate_candidates import unambiguous_active_mandate

# Security tier of the member's own payment dashboard (#3748, ruling 2026-12-03):
# api_security_framework(LOW, ...) on every endpoint, so a plain "Verenigingen Member"
# can call it. Ownership is NOT the tier's job: every endpoint resolves the member from
# the session, and one that takes a ``member`` argument runs _authorize_member_access
# (own record, or an ADMIN_ROLES caller). Not self_service_api: its controller refuses
# ANY explicit foreign member id, which would lock staff out of ?member=<id>.


def validate_member_exists(member_id: str | None) -> str:
    """Validate member exists and return member ID - development helper.

    Authorization runs BEFORE the existence check (#1314): an unauthorized
    caller (not the id's owner, not an admin) is refused by
    _authorize_member_access regardless of whether member_id resolves to a
    real Member, so "doesn't exist" and "exists but isn't yours" are
    indistinguishable to them. Only once authorization has passed does a
    None resolution become a distinct "Member not found" -- for the id's
    owner or an admin.
    """
    member = get_member_from_user(member_id)
    _authorize_member_access(member_id, member)
    if not member:
        frappe.throw(_("Member not found"), frappe.DoesNotExistError)
    return member


def _authorize_member_access(explicit_member_id: str | None, resolved_member: str) -> None:
    """Refuse a caller-supplied member id that is not the caller's own record.

    The payment_dashboard PAGE (templates/pages/payment_dashboard.py:get_context)
    already restricts viewing another member's dashboard via ?member=<id> to
    Roles.ADMIN_ROLES. These API endpoints are independently whitelisted and
    directly callable (frappe.call), bypassing that page-level gate entirely:
    any user whose Role Profile clears the endpoint's security level -- e.g. a
    Chapter Board Member, Treasurer, or Volunteer, not only an admin -- could
    pass an arbitrary `member` and read another member's payment history, SEPA
    mandate/IBAN details, and dues schedule. Mirror the page's own rule here.
    """
    if not explicit_member_id:
        return
    # `own_member is not None`: a caller with NO Member record resolves to None, and an
    # unknown explicit id also resolves to None -- None == None would pass the unknown id
    # straight through to "Member not found" while a real foreign id is refused (#966).
    own_member = get_member_from_user()
    if own_member is not None and resolved_member == own_member:
        return
    if _caller_is_staff_with_high_grant():
        return
    frappe.throw(_("You don't have permission to access this member's data"), frappe.PermissionError)


def _caller_is_staff_with_high_grant() -> bool:
    """May this caller read ANOTHER member's dashboard data? An admin ROLE and a HIGH grant.

    The HIGH grant is what the tier decorator demanded on develop: a role PROFILE (a bare role is
    capped at MEDIUM, PROFILE_ONLY_LEVELS, #2280). The tier is LOW now so members can reach their
    own data (#3748), which moves this gate into the code. Same engine the decorator uses, so
    Administrator's break-glass and profile resolution cannot drift from it.
    """
    if not set(frappe.get_roles()) & Roles.ADMIN_ROLES:
        return False
    return get_security_framework().auth_engine.authorize(frappe.session.user, SecurityLevel.HIGH).granted


def _gated_member_read(explicit_member, audited_func, read):
    """Run ``read()`` for the endpoints that take ``member``, behind the foreign-member gate.

    A non-own id is refused before any lookup unless the caller is staff with a HIGH grant. The id
    is NOT resolved first, so an unknown id and a forbidden id take the same path and are refused
    identically (#1314), quietly: a failure envelope, no Error Log row, no message_log entry.
    Both outcomes write the HIGH audit row the decorator wrote on develop, under ``audited_func``'s
    name and with the REAL outcome: a refusal is a failed row (it names no member, so it cannot
    say whether the id exists), a staff read is success or failure as the read ended.
    """
    if not explicit_member:
        return read()
    own_member = get_member_from_user()
    if explicit_member in (own_member, frappe.session.user):
        return read()
    if not _caller_is_staff_with_high_grant():
        refusal = OperationResult.fail(_("Access denied. You do not have permission for this operation."))
        _audit_foreign_member_attempt(audited_func, refusal)
        return refusal
    try:
        result = read()
    except Exception as error:
        _audit_foreign_member_attempt(audited_func, None, error=str(error))
        raise
    _audit_foreign_member_attempt(audited_func, result)
    return result


def _audit_foreign_member_attempt(audited_func, result, error=None):
    succeeded = result is not None and bool(
        result.get("success") if isinstance(result, dict) else result.success
    )
    if result is not None and not succeeded:
        error = (
            (result.get("error") or {}).get("message") if isinstance(result, dict) else result.error_message
        )
    get_audit_emitter().log_api_call(
        func=audited_func,
        security_level=SecurityLevel.HIGH,
        success=succeeded,
        error=None if succeeded else error,
        user=frappe.session.user,
        args_count=0,
        kwargs_keys=["member"],
    )


def _unwrap_internal_result(result):
    """Normalize the result of an in-process call to another @*_api endpoint.

    The security decorators serialize an OperationResult into a plain dict even for
    internal (non-HTTP) calls, so a sibling endpoint cannot rely on attribute access
    (``.success`` / ``.data``). This helper returns a ``(success, data, raw)`` tuple
    that works whether the callee returned the serialized dict or an OperationResult.
    """
    if isinstance(result, dict):
        return bool(result.get("success")), result.get("data"), result
    return bool(result.success), result.data, result


@frappe.whitelist()
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.MEMBER_DATA)
@performance_monitor()
def get_dashboard_data(member: str = None) -> OperationResult[Dict[str, Any]]:
    """Get payment dashboard summary data"""
    return _gated_member_read(member, get_dashboard_data, lambda: _dashboard_data(member))


def _dashboard_data(member: str = None) -> OperationResult[Dict[str, Any]]:
    try:
        # Get actual member ID
        # Modernized validation with helper
        member = validate_member_exists(member)

        member_doc = frappe.get_doc("Member", member)

        # Get payment summary
        # Site-tz year: bounds a query over site-clock posting dates (#637).
        current_year = getdate().year

        # Get total paid this year
        total_paid_year = (
            frappe.db.sql(
                """
            SELECT COALESCE(SUM(paid_amount), 0)
            FROM `tabPayment Entry`
            WHERE party_type = 'Customer'
            AND party = %s
            AND YEAR(posting_date) = %s
            AND docstatus = 1
        """,
                (member_doc.customer, current_year),
            )[0][0]
            if member_doc.customer
            else 0
        )

        # Get payment count
        payment_count = (
            frappe.db.count(
                "Payment Entry", {"party_type": "Customer", "party": member_doc.customer, "docstatus": 1}
            )
            if member_doc.customer
            else 0
        )

        # Check for failed payments - optimized ORM approach
        has_failed_payments = False
        if member_doc.customer:
            # Get active dues schedule for date range validation - optimized query
            active_schedules = frappe.get_all(
                "Membership Dues Schedule",
                filters={"member": member, "status": Membership.STATUS_ACTIVE},
                fields=["name"],
                limit=1,  # Usually only one active schedule per member
                order_by="creation DESC",  # Get most recent if multiple exist
            )

            if active_schedules:
                # Simply check for any overdue invoices for this customer
                # No need to filter by billing period - overdue is overdue
                invoice_filters = {
                    "customer": member_doc.customer,
                    "status": PaymentStatus.INVOICE_OVERDUE,
                    "docstatus": 1,
                }

                # Use count() for efficiency - indexed query
                failed_count = frappe.db.count("Sales Invoice", invoice_filters)
                has_failed_payments = failed_count > 0

        # Get next payment info
        # _next_payment returns the raw OperationResult; the dict branch is kept for safety
        next_payment_result = _next_payment(member)
        if isinstance(next_payment_result, dict):
            next_payment = next_payment_result.get("data") if next_payment_result.get("success") else None
        else:
            next_payment = next_payment_result.data if next_payment_result.success else None

        # Check if mandate is expiring soon
        mandate_expiring_soon = False
        # Membership-scoped (#605): this dashboard is about the member's DUES, so a
        # donation mandate's expiry is not the warning to show here. Several Active
        # membership mandates are refused, not ordered (#2289): the newest row's expiry
        # is not "the" mandate's, and collection debits neither.
        mandate_choice = unambiguous_active_mandate(member, "Dashboard data: ambiguous mandate")
        if mandate_choice:
            active_mandate = frappe.get_doc("SEPA Mandate", mandate_choice.mandate["name"])
            if active_mandate.expiry_date:
                days_to_expiry = (getdate(active_mandate.expiry_date) - getdate(today())).days
                mandate_expiring_soon = 0 < days_to_expiry <= 30

        data = {
            "total_paid_year": flt(total_paid_year, 2) if total_paid_year else 0.0,
            "payment_count": payment_count or 0,
            "has_failed_payments": has_failed_payments,
            "next_payment": next_payment,
            "mandate_expiring_soon": mandate_expiring_soon,
            "mandate_ambiguous": mandate_choice.is_ambiguous,
        }

        return OperationResult.ok(data, message=_("Dashboard data retrieved successfully"))

    except frappe.DoesNotExistError:
        frappe.log_error(title=_("Member Not Found"), message=traceback.format_exc())
        return OperationResult.fail(_("Member not found"))
    except Exception as e:
        frappe.log_error(title=_("Dashboard Data Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to retrieve dashboard data: {0}").format(str(e)))


@frappe.whitelist()
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.FINANCIAL)
def get_payment_method(member: str = None) -> OperationResult[Dict[str, Any]]:
    """Get active payment method details"""
    return _gated_member_read(member, get_payment_method, lambda: _payment_method(member))


def _payment_method(member: str = None) -> OperationResult[Dict[str, Any]]:
    try:
        # Get actual member ID
        # Modernized validation with helper
        member = validate_member_exists(member)

        member_doc = frappe.get_doc("Member", member)
        # Membership-scoped (#605): the block below shows the member the IBAN they
        # are told their dues are collected from. Unscoped, a member who also
        # donates by direct debit was shown whichever account was registered most
        # recently -- and since #597 the collection would not have used it.
        # Several Active membership mandates are refused, not ordered (#2289): showing
        # the newest one's IBAN told a member their dues come from an account that
        # collection will not debit.
        mandate_choice = unambiguous_active_mandate(member, "Dashboard payment method: ambiguous mandate")

        if mandate_choice:
            active_mandate = frappe.get_doc("SEPA Mandate", mandate_choice.mandate["name"])
            from verenigingen.utils.validation.iban_validator import format_iban

            data = {
                "has_active_mandate": True,
                "mandate": {
                    "mandate_id": active_mandate.mandate_id,
                    "iban": format_iban(active_mandate.iban),
                    "bic": active_mandate.bic,
                    "account_holder": active_mandate.account_holder_name,
                    "sign_date": str(active_mandate.sign_date),
                    "status": active_mandate.status,
                    "expiry_date": str(active_mandate.expiry_date) if active_mandate.expiry_date else None,
                },
                "mandate_ambiguous": False,
            }
        else:
            data = {"has_active_mandate": False, "mandate_ambiguous": mandate_choice.is_ambiguous}

        return OperationResult.ok(data, message=_("Payment method retrieved successfully"))

    except frappe.DoesNotExistError:
        frappe.log_error(title=_("Member Not Found"), message=traceback.format_exc())
        return OperationResult.fail(_("Member not found"))
    except Exception as e:
        frappe.log_error(title=_("Payment Method Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to retrieve payment method: {0}").format(str(e)))


@frappe.whitelist()
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.MEMBER_DATA)
def get_payment_history(
    member: str = None, year=None, status=None, **kwargs
) -> OperationResult[Dict[str, Any]]:
    """Get payment history for member"""
    return _gated_member_read(
        member, get_payment_history, lambda: _payment_history(member, year, status, **kwargs)
    )


# The _payment_history / _mandate_history / _payment_schedule / _next_payment bodies below are the
# undecorated implementations: the exports and the dashboard call these, not the endpoints, so one
# user action ticks one rate-limit bucket and writes one audit row (#2280).
def _payment_history(member: str = None, year=None, status=None, **kwargs) -> OperationResult[Dict[str, Any]]:
    try:
        # Get actual member ID
        # Modernized validation with helper
        member = validate_member_exists(member)

        member_doc = frappe.get_doc("Member", member)

        if not member_doc.customer:
            return OperationResult.ok([], message=_("No payment history available"))

        # Pagination support with constants for limits
        limit = frappe.utils.cint(kwargs.get("limit", Limits.DEFAULT_PAGE_SIZE * 5))  # 100 default
        offset = frappe.utils.cint(kwargs.get("offset", 0))
        if limit > Limits.MAX_PAGE_SIZE:
            limit = Limits.MAX_PAGE_SIZE  # Max limit for performance

        # Build filters
        filters = {"party_type": "Customer", "party": member_doc.customer, "docstatus": 1}

        if year:
            filters["posting_date"] = ["between", [f"{year}-01-01", f"{year}-12-31"]]

        # Get sales invoices with membership info through dues schedule
        invoice_conditions = "si.customer = %(customer)s AND si.docstatus = 1"
        params = {"customer": member_doc.customer, "member": member}

        if year:
            invoice_conditions += " AND si.posting_date BETWEEN %(start_date)s AND %(end_date)s"
            params["start_date"] = f"{year}-01-01"
            params["end_date"] = f"{year}-12-31"

        invoices = frappe.db.sql(
            """
            SELECT
                si.name,
                si.posting_date as date,
                si.grand_total as amount,
                si.status,
                si.custom_coverage_start_date,
                si.custom_coverage_end_date,
                si.member,
                si.membership_dues_schedule_display as dues_schedule,
                -- Needed to tell a WAIVED invoice from one the member paid most of
                -- after a partial credit: ERPNext gives both status "Credit Note
                -- Issued" (#653). Same definition the payment-history builder uses --
                -- the sum of Payment Entry allocations -- restricted to submitted
                -- entries, correlated rather than joined so the LIMIT still applies to
                -- invoices.
                COALESCE((
                    SELECT SUM(per.allocated_amount)
                    FROM `tabPayment Entry Reference` per
                    INNER JOIN `tabPayment Entry` pe ON pe.name = per.parent
                    WHERE per.reference_doctype = 'Sales Invoice'
                      AND per.reference_name = si.name
                      AND pe.docstatus = 1
                ), 0) as paid_amount
            FROM `tabSales Invoice` si
            WHERE {conditions}
            ORDER BY si.posting_date DESC
            LIMIT %(limit)s OFFSET %(offset)s
        """.format(
                conditions=invoice_conditions
            ),
            {**params, "limit": limit, "offset": offset},
            as_dict=True,
        )

        # Get invoice names for filtering standalone payments
        invoice_names = [inv.name for inv in invoices]

        # Get standalone payments (not linked to any invoice in our list)
        payment_filters = {"party_type": "Customer", "party": member_doc.customer, "docstatus": 1}
        if year:
            payment_filters["posting_date"] = ["between", [f"{year}-01-01", f"{year}-12-31"]]

        standalone_payments = frappe.db.sql(
            """
            SELECT
                pe.name,
                pe.posting_date as date,
                pe.paid_amount as amount,
                pe.remarks,
                pe.mode_of_payment,
                COUNT(per.name) as has_refs
            FROM `tabPayment Entry` pe
            LEFT JOIN `tabPayment Entry Reference` per ON per.parent = pe.name
                AND per.reference_doctype = 'Sales Invoice'
                AND per.reference_name IN %(invoice_names)s
            WHERE pe.party_type = %(party_type)s
            AND pe.party = %(party)s
            AND pe.docstatus = 1
            {year_filter}
            GROUP BY pe.name
            HAVING has_refs = 0
            ORDER BY pe.posting_date DESC
            LIMIT %(limit)s
        """.format(
                year_filter="AND pe.posting_date BETWEEN %(start_date)s AND %(end_date)s" if year else ""
            ),
            {
                "party_type": "Customer",
                "party": member_doc.customer,
                "invoice_names": invoice_names or [""],
                "start_date": f"{year}-01-01" if year else None,
                "end_date": f"{year}-12-31" if year else None,
                "limit": limit,
            },
            as_dict=True,
        )

        # Format payment history
        history = []

        # Add standalone payments (not linked to invoices in our list)
        for payment in standalone_payments:
            history.append(
                {
                    "id": payment.name,
                    "date": str(payment.date),
                    "amount": flt(payment.amount, 2),
                    "description": payment.remarks or f"Payment - {payment.mode_of_payment}",
                    "status": "Paid",
                    "type": "payment",
                }
            )

        for invoice in invoices:
            # Modernized with centralized status constants.
            # Credited FIRST: PAID_STATUSES contains "Credit Note Issued" because it
            # means SETTLED, and reaching it first would tell the member their waived
            # invoice was Paid -- the same conflation the desk grid was fixed for
            # (#653). getStatusBadge() in payment_dashboard.html falls through to a
            # neutral badge for any status it has no colour for, so this renders safely.
            if invoice.status in PaymentStatus.CREDITED_STATUSES:
                inv_status = (
                    PaymentStatus.STATUS_PARTIALLY_CREDITED
                    if invoice.status == PaymentStatus.INVOICE_CREDIT_NOTE_ISSUED
                    and flt(invoice.paid_amount) > 0
                    else PaymentStatus.STATUS_CREDITED
                )
            elif invoice.status in PaymentStatus.PAID_STATUSES:
                inv_status = PaymentStatus.STATUS_PAID
            elif invoice.status == PaymentStatus.INVOICE_OVERDUE:
                inv_status = PaymentStatus.STATUS_FAILED
            else:
                inv_status = PaymentStatus.STATUS_PENDING

            # Build description based on coverage period
            description = "Membership Fee"

            # Use coverage dates for accurate period labeling
            if invoice.custom_coverage_start_date:
                from frappe.utils import formatdate, getdate

                coverage_start = getdate(invoice.custom_coverage_start_date)
                coverage_year = coverage_start.year

                # If there's also an end date, show period
                if invoice.custom_coverage_end_date:
                    coverage_end = getdate(invoice.custom_coverage_end_date)

                    # If same year, just show year
                    if coverage_start.year == coverage_end.year:
                        description = f"Membership Fee {coverage_year}"
                    else:
                        # Multi-year period - show month range
                        description = f"Membership Fee {formatdate(invoice.custom_coverage_start_date, 'MMM yyyy')} - {formatdate(invoice.custom_coverage_end_date, 'MMM yyyy')}"
                else:
                    # Just start date available
                    description = f"Membership Fee {coverage_year}"

            history.append(
                {
                    "id": invoice.name,
                    "date": str(invoice.date),
                    "amount": flt(invoice.amount, 2),
                    "description": description,
                    "status": inv_status,
                    "type": "invoice",
                }
            )

        # Sort by date
        history.sort(key=lambda x: x["date"], reverse=True)

        # Apply status filter if provided
        if status:
            history = [h for h in history if h["status"] == status]

        return OperationResult.ok(history, message=_("Payment history retrieved successfully"))

    except frappe.DoesNotExistError:
        frappe.log_error(title=_("Member Not Found"), message=traceback.format_exc())
        return OperationResult.fail(_("Member not found"))
    except Exception as e:
        frappe.log_error(title=_("Payment History Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to retrieve payment history: {0}").format(str(e)))


@frappe.whitelist()
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.FINANCIAL)
def get_mandate_history(member: str = None) -> OperationResult[Dict[str, Any]]:
    """Get SEPA mandate history"""
    return _gated_member_read(member, get_mandate_history, lambda: _mandate_history(member))


def _mandate_history(member: str = None) -> OperationResult[Dict[str, Any]]:
    try:
        # Get actual member ID
        # Modernized validation with helper
        member = validate_member_exists(member)

        mandates = frappe.get_all(
            "SEPA Mandate",
            filters={"member": member},
            fields=[
                "name",
                "mandate_id",
                "iban",
                "bic",
                "status",
                "sign_date",
                "expiry_date",
                "cancelled_date",
                "cancellation_reason",
                "creation",
            ],
            order_by="creation desc",
        )

        # Format mandate data
        from verenigingen.utils.validation.iban_validator import format_iban, get_bank_from_iban

        for mandate in mandates:
            mandate["iban_formatted"] = format_iban(mandate.iban)
            bank_info = get_bank_from_iban(mandate.iban)
            mandate["bank_name"] = bank_info["bank_name"] if bank_info else "Unknown Bank"
            mandate["is_active"] = mandate.status == "Active"

        return OperationResult.ok(mandates, message=_("Mandate history retrieved successfully"))

    except frappe.DoesNotExistError:
        frappe.log_error(title=_("Member Not Found"), message=traceback.format_exc())
        return OperationResult.fail(_("Member not found"))
    except Exception as e:
        frappe.log_error(title=_("Mandate History Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to retrieve mandate history: {0}").format(str(e)))


@frappe.whitelist()
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.MEMBER_DATA)
def get_payment_schedule(member: str = None) -> OperationResult[Dict[str, Any]]:
    """Get upcoming payment schedule"""
    return _gated_member_read(member, get_payment_schedule, lambda: _payment_schedule(member))


def _payment_schedule(member: str = None) -> OperationResult[Dict[str, Any]]:
    try:
        # Get actual member ID
        # Modernized validation with helper
        member = validate_member_exists(member)

        # Get active dues schedule
        active_dues_schedule = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member, "status": "Active"},
            fields=[
                "name",
                "contribution_mode",
                "billing_frequency",
                "custom_frequency_number",
                "custom_frequency_unit",
                "dues_rate",
                "next_invoice_date",
            ],
            limit=1,
        )

        if not active_dues_schedule:
            return OperationResult.ok([], message=_("No active payment schedule found"))

        dues_schedule = active_dues_schedule[0]
        schedule = []

        # Generate the next 12 months of payments, stepping by the schedule's real period
        # (7 days for Weekly, 1 day for Daily, ...), not by a months table (#1282).
        billing_frequency = dues_schedule.billing_frequency
        custom_interval = (dues_schedule.custom_frequency_number, dues_schedule.custom_frequency_unit)
        if get_period_length(billing_frequency, *custom_interval) is None:
            # Custom without a usable interval: show nothing rather than guess a cadence.
            return OperationResult.ok([], message=_("No active payment schedule found"))

        # dues_rate is already the amount per billing period (e.g., €45/quarter)
        payment_amount = flt(dues_schedule.dues_rate, 2)

        # Start from next_invoice_date if set, otherwise use today
        start_date = (
            getdate(dues_schedule.next_invoice_date) if dues_schedule.next_invoice_date else getdate(today())
        )

        # Generate schedule starting from next_invoice_date
        horizon = add_months(start_date, 12)
        period_index = 0
        while True:
            payment_date = add_billing_periods(start_date, period_index, billing_frequency, *custom_interval)
            period_index += 1
            if payment_date >= horizon:
                break

            # Skip if payment date is in the past
            if payment_date < getdate(today()):
                continue

            # Build user-friendly description
            frequency_label = {
                "Monthly": _("Monthly"),
                "Quarterly": _("Quarterly"),
                "Semi-Annual": _("Semi-Annual"),
                "Annual": _("Annual"),
            }.get(billing_frequency, billing_frequency)

            schedule.append(
                {
                    "date": str(payment_date),
                    "amount": payment_amount,
                    "description": _("{0} Dues").format(frequency_label),
                    "status": "Scheduled",
                }
            )

        return OperationResult.ok(schedule, message=_("Payment schedule retrieved successfully"))

    except frappe.DoesNotExistError:
        frappe.log_error(title=_("Member Not Found"), message=traceback.format_exc())
        return OperationResult.fail(_("Member not found"))
    except Exception as e:
        frappe.log_error(title=_("Payment Schedule Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to retrieve payment schedule: {0}").format(str(e)))


@frappe.whitelist()
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.MEMBER_DATA)
def get_next_payment(member: str = None) -> OperationResult[Dict[str, Any]]:
    """Get next scheduled payment"""
    # Audited under get_payment_schedule: the read the HIGH gate guarded on develop.
    return _gated_member_read(member, get_payment_schedule, lambda: _next_payment(member))


def _next_payment(member: str = None) -> OperationResult[Dict[str, Any]]:
    try:
        # Get actual member ID
        explicit_member = member
        member = get_member_from_user(member)

        # Authorization BEFORE the not-found branch (#1314): otherwise an
        # unauthorized caller could distinguish an unknown member id (silent
        # "no member found" success) from an existing-but-foreign one (a
        # PermissionError caught below as a failure) -- an existence oracle.
        _authorize_member_access(explicit_member, member)

        if not member:
            return OperationResult.ok(None, message=_("No member found for current user"))

        schedule_result = _payment_schedule(member)

        # _unwrap_internal_result accepts a serialized dict or a raw OperationResult.
        success, schedule, raw = _unwrap_internal_result(schedule_result)
        if not success:
            return raw

        if schedule and len(schedule) > 0:
            next_payment_data = {
                "date": schedule[0]["date"],
                "amount": schedule[0]["amount"],
                "description": schedule[0]["description"],
            }
            return OperationResult.ok(next_payment_data, message=_("Next payment retrieved successfully"))

        return OperationResult.ok(None, message=_("No upcoming payments scheduled"))

    except Exception as e:
        frappe.log_error(title=_("Next Payment Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to retrieve next payment: {0}").format(str(e)))


def _audit_retry_call(result):
    """Audit the one exit of retry_failed_payment.

    The LOW tier's profile does not audit (requires_audit is False), so this records every
    outcome, refusals included. A money action must stay in the audit trail (#2596).
    """
    get_audit_emitter().log_api_call(
        func=retry_failed_payment,
        security_level=SecurityLevel.LOW,
        success=result.success,
        error=None if result.success else result.error_message,
        user=frappe.session.user,
        args_count=0,
        kwargs_keys=["invoice_id"],
    )


@frappe.whitelist()
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.FINANCIAL)
def retry_failed_payment(invoice_id: str) -> OperationResult[Dict[str, Any]]:
    """Manually trigger payment retry"""
    result = _retry_failed_payment(invoice_id)
    _audit_retry_call(result)
    return result


def _self_retry_limit_exceeded():
    """Tick the caller's own-invoice retry bucket (COR retry_failed_payment_self, 5/hour).

    The decorator's bucket (COR retry_failed_payment, 30/hour) is the staff cross-member
    limit and also a ceiling for everyone; the member's tighter budget lives here because the
    decorator runs before the endpoint can tell whose invoice it is.
    """
    from verenigingen.utils.security.rate_limit_engine import get_rate_limit_engine

    # Fail closed: without its own row the engine silently falls back to the generic
    # 100/hour limit, which would leave the owner effectively unlimited.
    # The engine's own lifecycle/test bypass (it limits nothing there) is mirrored: fixtures load after patches.
    engine_bypassed = any(
        getattr(frappe.flags, flag, False) for flag in ("in_test", "in_install", "in_migrate", "in_patch")
    )
    if not engine_bypassed and not frappe.db.exists(
        "Critical Operation Rule", {"operation_name": "retry_failed_payment_self", "enabled": 1}
    ):
        frappe.log_error(
            title="retry_failed_payment_self rate limit rule missing",
            message="Critical Operation Rule 'retry_failed_payment_self' is absent or disabled; "
            "refusing member self-retries until it is restored (run the split_retry_failed_payment_rate_limits patch).",
        )
        return True

    key = f"{__name__}.retry_failed_payment_self"
    return not get_rate_limit_engine().check_rate_limit(key).allowed


def _retry_failed_payment(invoice_id):
    try:
        member = get_member_from_user()
        has_write = frappe.has_permission("Sales Invoice", "write")
        # Staff read invoices without write and may still retry: a retry writes its own record, not the invoice
        may_act_for_members = (has_write or holds_staff_profile()) and bool(
            Roles.PAYMENT_RETRY_ON_BEHALF_ROLES & set(frappe.get_roles())
        )

        # Resolve ownership from a cheap field lookup, not frappe.get_doc, and
        # decide authorization BEFORE deciding whether invoice_id exists at
        # all (#1314): an unauthorized caller (no Sales Invoice write, not
        # the invoice's own member) then gets the identical refusal whether
        # invoice_id is real or made up.
        #
        # invoice_exists and invoice_member are tracked SEPARATELY (PR #1335
        # review): member is a custom, optional field -- on veg11, 3009/3471
        # Sales Invoices have it NULL (1495 of them outstanding). A single
        # `invoice_member is None` check conflated "no such invoice" with "a
        # real invoice whose member happens to be blank", so a staff caller
        # (has_write=True, who never needs ownership at all) got a false
        # "Invoice not found" on a real invoice.
        invoice_row = frappe.db.get_value("Sales Invoice", invoice_id, ["name", "member"], as_dict=True)
        invoice_exists = invoice_row is not None
        invoice_member = invoice_row.member if invoice_row else None
        # `invoice_member is not None` also guards a null-member invoice from
        # matching a caller who has no resolved member of their own (None == None).
        is_owner = invoice_member is not None and invoice_member == member

        if not may_act_for_members and not is_owner:
            return OperationResult.fail(_("You don't have permission to retry this payment"))

        # A member retrying their own invoice has the strict self-retry budget; staff acting
        # cross-member are bounded only by the endpoint's own (higher) COR bucket (#2596).
        if is_owner and _self_retry_limit_exceeded():
            return OperationResult.fail(_("Too many retry attempts. Please try again later."))

        if not invoice_exists:
            return OperationResult.fail(_("Invoice not found"))

        # Check if already being retried
        existing_retry = frappe.db.exists(
            "SEPA Payment Retry", {"invoice": invoice_id, "status": ["in", ["Scheduled", "Pending"]]}
        )

        if existing_retry:
            return OperationResult.fail(_("This payment is already scheduled for retry"))

        # Retries are exhausted and staff were told; every further call would re-escalate
        if frappe.db.exists("SEPA Payment Retry", {"invoice": invoice_id, "status": "Escalated"}):
            return OperationResult.fail(_("This payment has been escalated for manual review"))

        # Schedule retry
        from verenigingen.utils.payment_retry import PaymentRetryManager

        retry_manager = PaymentRetryManager()
        result = retry_manager._schedule_retry(invoice_id, "MANUAL", "Manual retry requested by member")
        if result["scheduled"]:
            data = {"next_retry": result["next_retry"]}
            return OperationResult.ok(data, message=result["message"])
        else:
            return OperationResult.fail(result["message"])

    except frappe.DoesNotExistError:
        frappe.log_error(title=_("Invoice Not Found"), message=traceback.format_exc())
        return OperationResult.fail(_("Invoice not found"))
    except NON_RESUMABLE_DB_ERRORS:
        # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        frappe.log_error(title=_("Payment Retry Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to retry payment: {0}").format(str(e)))


@frappe.whitelist()
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.FINANCIAL)
def download_payment_receipt(payment_id: str) -> OperationResult[Dict[str, Any]]:
    """Generate payment receipt PDF"""
    try:
        member = get_member_from_user()
        member_doc = frappe.get_doc("Member", member)

        # Resolve ownership from a cheap field lookup, not frappe.get_doc, and
        # decide it BEFORE any response could reveal whether payment_id exists
        # at all (#1314): an unauthorized caller then gets the identical
        # refusal whether payment_id is unknown or belongs to someone else.
        #
        # payment_exists and payment_party are tracked SEPARATELY (PR #1335
        # review), same reasoning as retry_failed_payment: a real Payment
        # Entry with a NULL party must not read as "doesn't exist". Measured
        # on veg11: party is NULL on 0 of 3642 Payment Entries, and this
        # endpoint has no staff bypass to begin with (ownership is required
        # for every caller), so there is no reachable regression here today
        # -- kept structurally identical to the fix above so the two lookups
        # can't drift apart if a bypass is ever added.
        payment_row = frappe.db.get_value("Payment Entry", payment_id, ["name", "party"], as_dict=True)
        payment_exists = payment_row is not None
        payment_party = payment_row.party if payment_row else None
        is_owner = payment_party is not None and payment_party == member_doc.customer

        if not payment_exists or not is_owner:
            frappe.log_error(
                title=_("Unauthorized Receipt Download"),
                message=f"User {frappe.session.user} attempted to download receipt for payment {payment_id}",
            )
            return OperationResult.fail(_("You don't have permission to download this receipt"))

        # Generate PDF (this would use a print format). The caller was just shown to own this payment, so
        # the print permission check, which a member's own roles do not satisfy, is skipped for this one
        # render; a board seat used to pass it only through the ERPNext accounting roles.
        previous = frappe.local.flags.ignore_print_permissions
        frappe.local.flags.ignore_print_permissions = True
        try:
            pdf = frappe.get_print("Payment Entry", payment_id, "Payment Receipt", as_pdf=True)
        finally:
            frappe.local.flags.ignore_print_permissions = previous

        frappe.local.response.filename = f"payment_receipt_{payment_id}.pdf"
        frappe.local.response.filecontent = pdf
        frappe.local.response.type = "pdf"

        # For file downloads, we still return OperationResult but the actual file is sent via response
        return OperationResult.ok(
            {"filename": f"payment_receipt_{payment_id}.pdf"},
            message=_("Payment receipt generated successfully"),
        )

    except frappe.DoesNotExistError:
        frappe.log_error(title=_("Payment Not Found"), message=traceback.format_exc())
        return OperationResult.fail(_("Payment entry not found"))
    except Exception as e:
        frappe.log_error(title=_("Receipt Download Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to generate payment receipt: {0}").format(str(e)))


def _payment_csv_row(payment):
    """One payment as CSV cells; text is formula-neutralised (#3831), the amount stays numeric."""
    return [
        payment["date"],
        neutralise_csv_cell(payment["description"]),
        payment["amount"],
        neutralise_csv_cell(payment["status"]),
        neutralise_csv_cell(payment["id"]),
    ]


# GET: the page opens this URL as a file download (#3748); listed in GET_OPT_IN.
@frappe.whitelist(methods=["GET"])
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.MEMBER_DATA)
def export_payment_history_csv(year=None) -> OperationResult[Dict[str, Any]]:
    """Export payment history as CSV"""
    try:
        member = get_member_from_user()

        if not member:
            return OperationResult.fail(_("No member found for current user"))

        history_result = _payment_history(member, year)

        # _unwrap_internal_result accepts a serialized dict or a raw OperationResult.
        success, history, raw = _unwrap_internal_result(history_result)
        if not success:
            return raw

        import csv
        from io import StringIO

        output = StringIO()
        writer = csv.writer(output)

        # Write headers
        writer.writerow(["Date", "Description", "Amount", "Status", "Reference"])

        # Write data
        for payment in history:
            writer.writerow(_payment_csv_row(payment))

        csv_content = output.getvalue()

        frappe.local.response.filename = f"payment_history_{year or 'all'}.csv"
        frappe.local.response.filecontent = csv_content
        # "download" (as_raw), not "csv": frappe's as_csv reads response["doctype"] and
        # ["result"], which this endpoint never sets, so it crashed (#3748). The page
        # navigates to the method URL, so the browser saves the file.
        frappe.local.response.type = "download"

        # For file downloads, we still return OperationResult but the actual file is sent via response
        return OperationResult.ok(
            {"filename": f"payment_history_{year or 'all'}.csv"},
            message=_("Payment history CSV generated successfully"),
        )

    except Exception as e:
        frappe.log_error(title=_("CSV Export Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to export payment history: {0}").format(str(e)))


# GET: the page opens this URL as a file download (#3748); listed in GET_OPT_IN.
@frappe.whitelist(methods=["GET"])
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.MEMBER_DATA)
def export_all_financial_data() -> OperationResult[Dict[str, Any]]:
    """Export the current user's full payment and SEPA mandate history as one CSV.

    Mirrors export_payment_history_csv (always resolves the current session's own
    member, ignoring any ``member`` argument a caller sends) but combines every
    year of payment history with mandate history instead of a single year of
    payments.
    """
    try:
        member = get_member_from_user()

        if not member:
            return OperationResult.fail(_("No member found for current user"))

        # "All" financial data means all of it: get_payment_history's own default
        # (Limits.DEFAULT_PAGE_SIZE * 5 = 100) would otherwise truncate the CSV
        # silently while the mandate history below carries every row.
        success, history, raw = _unwrap_internal_result(_payment_history(member, limit=Limits.MAX_PAGE_SIZE))
        if not success:
            return raw

        mandate_success, mandates, mandate_raw = _unwrap_internal_result(_mandate_history(member))
        if not mandate_success:
            return mandate_raw

        import csv
        from io import StringIO

        output = StringIO()
        writer = csv.writer(output)

        writer.writerow(["Payment History"])
        writer.writerow(["Date", "Description", "Amount", "Status", "Reference"])
        for payment in history:
            writer.writerow(_payment_csv_row(payment))

        writer.writerow([])
        writer.writerow(["SEPA Mandate History"])
        writer.writerow(["Mandate ID", "IBAN", "Bank", "Status", "Signed", "Expiry"])
        for mandate in mandates:
            writer.writerow(
                [
                    neutralise_csv_cell(mandate["mandate_id"]),
                    neutralise_csv_cell(mandate["iban_formatted"]),
                    neutralise_csv_cell(mandate["bank_name"]),
                    neutralise_csv_cell(mandate["status"]),
                    mandate["sign_date"],
                    mandate["expiry_date"],
                ]
            )

        csv_content = output.getvalue()

        frappe.local.response.filename = "financial_data_export.csv"
        frappe.local.response.filecontent = csv_content
        # "download" (as_raw), not "csv": frappe's as_csv reads response["doctype"] and
        # ["result"], which this endpoint never sets, so it crashed (#3748). The page
        # navigates to the method URL, so the browser saves the file.
        frappe.local.response.type = "download"

        return OperationResult.ok(
            {"filename": "financial_data_export.csv"},
            message=_("Financial data exported successfully"),
        )

    except Exception as e:
        frappe.log_error(title=_("Financial Data Export Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to export financial data: {0}").format(str(e)))


# Toggles the payment dashboard's "Notification Settings" panel exposes. Any key
# outside this set is dropped rather than persisted, so the endpoint can't be used
# to write arbitrary data onto the Member document.
_NOTIFICATION_SETTING_KEYS = {"email_notifications", "reminder_notifications", "failure_notifications"}


@frappe.whitelist(methods=["POST"])
@api_security_framework(security_level=SecurityLevel.LOW, operation_type=OperationType.MEMBER_DATA)
def save_notification_settings(settings) -> OperationResult[Dict[str, Any]]:
    """Persist the payment dashboard's notification-preference toggles.

    Always writes to the current session's own member (like export_payment_history_csv,
    ignores any ``member`` argument a caller sends) -- this is a write endpoint, so
    resolving an explicit member id here would let one user edit another's settings.

    @api_security_framework(LOW), not @critical_api: this is ordinary self-service (any member
    manages their own toggles), and @critical_api's authorization rules only grant
    access to admin-tier role profiles -- switching to it locked out the plain
    "Verenigingen Member" role this endpoint exists for (measured: a plain-member
    test call 403'd with "No authorization rule grants critical access"). POST-only
    is enforced at the Frappe dispatch layer instead, via @frappe.whitelist's own
    ``methods=`` (frappe/handler.py checks this before the function -- or its
    security decorator -- ever runs), independent of and unaffected by which
    security tier the app-level framework assigns.
    """
    try:
        member = get_member_from_user()
        if not member:
            return OperationResult.fail(_("No member found for current user"))

        if isinstance(settings, str):
            settings = frappe.parse_json(settings)

        # cbool, not bool(): bool("false") is True, and a JS boolean posted through
        # frappe.call can arrive here as the string "false".
        preferences = {k: cbool(v) for k, v in (settings or {}).items() if k in _NOTIFICATION_SETTING_KEYS}

        # db_set bypasses the read-only/hidden field to write this internal blob;
        # see CLAUDE.md's "Pattern 1: Explicit Commit After db_set()".
        frappe.db.set_value("Member", member, "payment_notification_preferences", frappe.as_json(preferences))
        frappe.db.commit()

        return OperationResult.ok(preferences, message=_("Notification settings saved"))

    except Exception as e:
        frappe.log_error(title=_("Save Notification Settings Error"), message=traceback.format_exc())
        return OperationResult.fail(_("Failed to save notification settings: {0}").format(str(e)))


@cache_with_ttl(ttl=300)  # Cache for 5 minutes - frequently accessed lookup
def get_member_from_user(user: str = None) -> str | None:
    """Get member record for logged in user or specified user"""
    if not user:
        user = frappe.session.user

    if user == "Guest":
        return None

    # First check if the passed value is already a member ID
    if frappe.db.exists("Member", user):
        return user

    # Try to find by email
    member = get_member_name_for_user(user)
    if member:
        return member

    # Try to find by user link
    member = frappe.db.get_value("Member", {"user": user}, "name")
    if member:
        return member

    # Try to find by user's email (in case user email differs from member email)
    user_email = frappe.db.get_value("User", user, "email")
    if user_email:
        member = get_member_name_for_user(user_email)
        if member:
            return member

    return None
