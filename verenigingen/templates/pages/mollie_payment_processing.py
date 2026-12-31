"""
Mollie Payment Processing Page
Streamlined interface for processing Mollie payments as membership dues and bank transactions.
"""

from contextlib import contextmanager

import frappe
from frappe import _

# NOTE: MollieDebugService is no longer used directly in this page body (all
# endpoints delegate to bulk_payment_admin_service), but the shared test helper
# `_patch_service()` patches this module symbol, so the import must remain.
from verenigingen.services.mollie_debug_service import MollieDebugService  # noqa: F401
from verenigingen.utils.constants import Roles
from verenigingen.utils.member_utils import require_login
from verenigingen.utils.secure_operations import authorised_follow_on_steps
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.utils.security.staff_operation_gate import holds_global_operation_scope, holds_staff_profile
from verenigingen.utils.settings_utils import populate_mollie_context
from verenigingen.verenigingen_payments.mollie.services import bulk_payment_admin_service
from verenigingen.verenigingen_payments.mollie.utils.common_helpers import (
    user_has_any_role,
    validate_mollie_payment_ids,
)
from verenigingen.verenigingen_payments.utils import payment_processing_recovery


def get_context(context):
    """Get context for Mollie payment processing page"""
    require_login()

    # Check permissions - only administrators and staff
    if not has_payment_processing_access():
        frappe.throw(_("You don't have permission to access this page"), frappe.PermissionError)

    context.no_cache = 1
    context.show_sidebar = True
    context.title = _("Mollie Payment Processing")

    # Ensure CSRF token is available
    from frappe.sessions import get_csrf_token

    context.csrf_token = get_csrf_token()

    # Get Mollie settings info
    populate_mollie_context(context)

    return context


def has_payment_processing_access():
    """Check if current user has access to payment processing page"""
    return user_has_any_role(Roles.PAYMENT_ADMIN_ROLES)


BATCH_JOB = "verenigingen.templates.pages.mollie_payment_processing.process_payment_batch_job"


def may_book_on_this_page():
    """Who may book here: the Staff profile and administrators.

    The page itself also opens for the national board and the treasurer (they carry the Staff role). Booking never
    worked for them: they may not read the Mollie settings. They get a refusal before anything is written.
    """
    return has_payment_processing_access() and holds_global_operation_scope()


@contextmanager
def staff_scope():
    """For a holder of the Staff PROFILE: the steps run without that user's document rights, still as that user
    (`authorised_follow_on_steps`, #1930). For anybody else nothing changes: their own rights are asked.

    Staff read the accounts and do not book in them; this page is the exception. The page's own check of the real
    user always comes first. Yields whether the user is on the Staff profile.
    """
    if not holds_staff_profile():
        yield False
        return
    with authorised_follow_on_steps():
        yield True


@contextmanager
def page_booking():
    """The page's check, then `staff_scope`. Only this page and its two jobs enter it: large requests
    (`process_payment_batch_job`) and bulk runs (`execute_bulk_run`). A job starts without the scope of the
    request that queued it, so it checks again.
    """
    if not may_book_on_this_page():
        frappe.throw(_("Access denied"), frappe.PermissionError)
    with staff_scope() as for_staff:
        yield for_staff


# =============================================================================
# MEMBERSHIP DUES PAYMENT PROCESSOR API ENDPOINTS
# =============================================================================


@frappe.whitelist(allow_guest=False, methods=["POST"])
@high_security_api(operation_type=OperationType.FINANCIAL)
def retrieve_customer_payments_for_processing(customer_id: str, limit: int = 250):
    """
    Retrieve all payment transactions for a customer ID with processing status.

    This is Phase 1 of the two-stage dues payment processing:
    - Retrieves all payments for the customer
    - Checks which payments are already processed (have Payment Entry)
    - Identifies payment type (dues vs donation)
    - Finds associated member for dues payments
    - Returns list with processable flag for UI selection

    Security: POST-only to prevent CSRF attacks on financial operations
    """
    return bulk_payment_admin_service.retrieve_customer_payments_for_processing(
        customer_id, limit, access_check=has_payment_processing_access, booking_scope=staff_scope
    )


@frappe.whitelist(allow_guest=False, methods=["POST"])
@high_security_api(operation_type=OperationType.FINANCIAL)
def batch_process_dues_payments(payment_ids: str, customer_id: str = None):
    """
    Process selected membership dues payments in batch.

    This is Phase 2 of the two-stage dues payment processing:
    - Takes list of payment IDs selected by user
    - Creates Payment Entry for each dues payment
    - Uses proper idempotency checks
    - Returns detailed results for each payment

    Args:
        payment_ids: JSON string or list of Mollie payment IDs
        customer_id: Optional customer ID for context

    Security: POST-only to prevent CSRF attacks on financial operations
    """
    return bulk_payment_admin_service.batch_process_dues_payments(
        payment_ids, customer_id, access_check=may_book_on_this_page, booking_scope=page_booking
    )


# =============================================================================
# BULK MEMBER PAYMENT PROCESSOR API ENDPOINTS
# =============================================================================


@frappe.whitelist(allow_guest=False, methods=["POST"])
@high_security_api(operation_type=OperationType.FINANCIAL)
def bulk_retrieve_all_member_payments(
    days_back: int = 30,
    max_payments: int = 5000,
    payment_status_filter: str = None,
    retrieval_mode: str = "customer",
):
    """
    Bulk retrieve payments for all members with Mollie customer IDs.

    Uses global payments endpoint for optimal performance - makes ~1 API call
    per 250 payments instead of 1 API call per member (N+1 problem).

    Args:
        days_back: Number of days back to check (default: 30)
        max_payments: Maximum total payments to retrieve (default: 5000)
        payment_status_filter: Optional filter ('paid', 'pending', 'all')
        retrieval_mode: 'customer' (iterate members) or 'balance_transactions' (finds orphans)

    Returns:
        Dict with retrieval results including api_calls_made count

    Security: POST-only to prevent accidental heavy API operations
    """
    return bulk_payment_admin_service.bulk_retrieve_all_member_payments(
        days_back,
        max_payments,
        payment_status_filter,
        retrieval_mode,
        access_check=has_payment_processing_access,
        booking_scope=staff_scope,
    )


@frappe.whitelist(allow_guest=False, methods=["POST"])
@high_security_api(operation_type=OperationType.FINANCIAL)
def bulk_process_member_payments(
    payment_ids: str, docstatus: int = 0, payment_modes: str = None, create_bank_transactions: str = None
):
    """
    Bulk process selected payments with intelligent per-payment mode selection.

    Args:
        payment_ids: JSON string or list of Mollie payment IDs
        docstatus: 0 for Draft, 1 for Submitted (default: 0)
        payment_modes: JSON string or dict mapping payment_id to {mode, matching_invoice}
                      Modes: 'bt_pe_reconcile' (BT + PE + reconcile) or 'bt_only' (BT only)
        create_bank_transactions: DEPRECATED - kept for backward compatibility

    Returns:
        Dict with processing results

    Security: POST-only to prevent accidental data creation
    """
    return bulk_payment_admin_service.bulk_process_member_payments(
        payment_ids,
        docstatus,
        payment_modes,
        create_bank_transactions,
        access_check=may_book_on_this_page,
        booking_scope=page_booking,
        batch_job=BATCH_JOB,
    )


def process_payment_batch_job(batch_num, payment_ids, docstatus, payment_modes, tracking_id):
    """
    Background job for one batch of a large request of this page. Not whitelisted.

    The worker runs it as the user who queued it. The page's check is made again and the booking runs in
    the page's scope; the work itself is the consolidated service's.

    Args:
        batch_num: Batch number for tracking
        payment_ids: List of payment IDs to process
        docstatus: 0 for Draft, 1 for Submitted
        payment_modes: Dict mapping payment_id to {mode, matching_invoice}
        tracking_id: Unique job identifier

    Returns:
        Dict with batch processing results
    """
    with page_booking():
        return bulk_payment_admin_service.process_payment_batch_job(
            batch_num, payment_ids, docstatus, payment_modes, tracking_id
        )


# =============================================================================
# HISTORICAL PAYMENT RECOVERY API ENDPOINTS
# =============================================================================


@frappe.whitelist(allow_guest=False, methods=["POST"])
@high_security_api(operation_type=OperationType.FINANCIAL)
def scan_incomplete_payments() -> dict:
    """
    Scan for payments that are partially processed (missing documents).

    Analyzes all Bank Transactions to find gaps where:
    - Bank Transaction exists but Payment Entry is missing
    - Bank Transaction exists but Sales Invoice is missing
    - Bank Transaction and Payment Entry exist but are not linked

    Returns:
        Dict with gap analysis including statistics and detailed list
    """
    try:
        if not has_payment_processing_access():
            frappe.throw(_("Access denied"))

        with staff_scope() as for_staff:
            # Others go through the endpoint, which asks its own access tier
            result = (
                payment_processing_recovery.find_payment_gaps()
                if for_staff
                else payment_processing_recovery.analyze_payment_gaps()
            )

        # Enhance the result with additional UI-friendly data
        result["has_gaps"] = result["total_bank_transactions"] > result["complete"]
        result["completion_rate"] = (
            round(result["complete"] / result["total_bank_transactions"] * 100, 1)
            if result["total_bank_transactions"] > 0
            else 100
        )

        # Group gaps by missing document type for easier filtering
        gaps_by_type = {
            "missing_invoice": [],
            "missing_payment_entry": [],
            "missing_both": [],
            "missing_link": [],
        }

        for gap in result.get("gap_details", []):
            missing = gap.get("missing", [])
            if "Sales Invoice" in missing and "Payment Entry" in missing:
                gaps_by_type["missing_both"].append(gap)
            elif "Sales Invoice" in missing:
                gaps_by_type["missing_invoice"].append(gap)
            elif "Payment Entry" in missing:
                gaps_by_type["missing_payment_entry"].append(gap)
            elif "Bank Transaction → Payment Entry Link" in missing or "Sales Invoice Link" in missing:
                gaps_by_type["missing_link"].append(gap)

        result["gaps_by_type"] = gaps_by_type

        return result

    except Exception as e:
        frappe.log_error(
            message=f"Scan incomplete payments error: {str(e)}", title="Scan incomplete payments error"
        )
        return {"error": str(e)}


@frappe.whitelist(allow_guest=False, methods=["POST"])
@high_security_api(operation_type=OperationType.FINANCIAL)
def preview_payment_recovery(payment_ids: str = None, max_payments: int = 100):
    """
    Preview what documents would be created to complete partial payments.

    Args:
        payment_ids: Optional JSON list of specific payment IDs to preview.
                    If None, previews all incomplete payments.
        max_payments: Maximum number of payments to preview (default: 100)

    Returns:
        Dict with preview of what would be created for each payment
    """
    try:
        if not has_payment_processing_access():
            frappe.throw(_("Access denied"))

        # Parse payment_ids if provided
        if payment_ids and isinstance(payment_ids, str):
            import html

            try:
                payment_ids = frappe.parse_json(html.unescape(payment_ids))
            except (ValueError, TypeError):
                payment_ids = None

        with staff_scope() as for_staff:
            recover = (
                payment_processing_recovery.run_payment_recovery
                if for_staff
                else payment_processing_recovery.complete_partial_payments
            )
            result = recover(
                payment_ids=payment_ids,
                dry_run=True,
                max_payments=int(max_payments),
            )

        # Add summary statistics for UI
        if result.get("results"):
            would_create = {
                "bank_transactions": 0,
                "payment_entries": 0,
                "sales_invoices": 0,
                "links": 0,
            }
            for item in result["results"]:
                for doc_type in item.get("would_create", []):
                    if "Bank Transaction" in doc_type:
                        would_create["bank_transactions"] += 1
                    elif "Payment Entry" in doc_type:
                        would_create["payment_entries"] += 1
                    elif "Sales Invoice" in doc_type:
                        would_create["sales_invoices"] += 1
                    elif "Link" in doc_type:
                        would_create["links"] += 1

            result["would_create_summary"] = would_create

        return result

    except Exception as e:
        frappe.log_error(
            message=f"Preview payment recovery error: {str(e)}", title="Preview payment recovery error"
        )
        return {"error": str(e)}


@frappe.whitelist(allow_guest=False, methods=["POST"])
@high_security_api(operation_type=OperationType.FINANCIAL)
def execute_payment_recovery(payment_ids: str = None, max_payments: int = 50):
    """
    Execute payment recovery to create missing documents.

    Creates missing Bank Transactions, Payment Entries, and Sales Invoices
    for partially processed payments.

    Args:
        payment_ids: Optional JSON list of specific payment IDs to process.
                    If None, processes all incomplete payments.
        max_payments: Maximum number of payments to process (default: 50)

    Returns:
        Dict with processing results including created documents

    Security: Enforces smaller batch size than preview for safety
    """
    try:
        if not may_book_on_this_page():
            frappe.throw(_("Access denied"))

        # Parse payment_ids if provided
        if payment_ids and isinstance(payment_ids, str):
            import html

            try:
                payment_ids = frappe.parse_json(html.unescape(payment_ids))
            except (ValueError, TypeError):
                payment_ids = None

        # Validate payment IDs if provided
        if payment_ids:
            try:
                validate_mollie_payment_ids(payment_ids)
            except ValueError as e:
                frappe.throw(str(e))

        # Enforce reasonable batch size for live execution
        max_payments = min(int(max_payments), 100)

        with page_booking() as for_staff:
            recover = (
                payment_processing_recovery.run_payment_recovery
                if for_staff
                else payment_processing_recovery.complete_partial_payments
            )
            result = recover(
                payment_ids=payment_ids,
                dry_run=False,
                max_payments=max_payments,
            )

        # Add execution summary
        result["execution_summary"] = {
            "documents_created": {
                "bank_transactions": sum(1 for r in result.get("results", []) if r.get("bank_transaction")),
                "payment_entries": sum(1 for r in result.get("results", []) if r.get("payment_entry")),
                "sales_invoices": sum(1 for r in result.get("results", []) if r.get("sales_invoice")),
            }
        }

        return result

    except Exception as e:
        frappe.log_error(
            message=f"Execute payment recovery error: {str(e)}", title="Execute payment recovery error"
        )
        return {"error": str(e)}


@frappe.whitelist(allow_guest=False, methods=["POST"])
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_payment_status(payment_id: str):
    """
    Get detailed processing status for a single payment.

    Args:
        payment_id: Mollie payment ID (tr_xxx format)

    Returns:
        Dict with complete status information for the payment
    """
    try:
        if not has_payment_processing_access():
            frappe.throw(_("Access denied"))

        if not payment_id or not isinstance(payment_id, str):
            frappe.throw(_("Invalid payment_id"))

        # Validate format
        try:
            validate_mollie_payment_ids([payment_id])
        except ValueError as e:
            frappe.throw(str(e))

        with staff_scope():
            return payment_processing_recovery.get_payment_processing_status(payment_id)

    except Exception as e:
        frappe.log_error(message=f"Get payment status error: {str(e)}", title="Get payment status error")
        return {"error": str(e)}
