"""
Ponto API Debug Page
Administrative interface for debugging Ponto API and creating payment links
"""

import frappe
from frappe import _

from verenigingen.utils.constants import Roles
from verenigingen.utils.member_utils import require_login
from verenigingen.utils.security.api_security_framework import OperationType, standard_api
from verenigingen.utils.settings_utils import get_payments_settings, payments_settings_unavailable_message
from verenigingen.verenigingen_payments.mollie.utils.common_helpers import user_has_any_role


def get_context(context):
    """Get context for Ponto API debug page"""
    require_login()

    # Check permissions - only administrators
    if not has_ponto_debug_access():
        frappe.throw(_("You don't have permission to access this debug page"), frappe.PermissionError)

    context.no_cache = 1
    context.show_sidebar = True
    context.title = _("Ponto API Debug")

    # Ensure CSRF token is available
    from frappe.sessions import get_csrf_token

    context.csrf_token = get_csrf_token()

    # Get Ponto settings info
    try:
        ponto_settings = frappe.get_single("Ponto Settings")
        context.ponto_configured = bool(
            ponto_settings.sandbox_client_id or ponto_settings.production_client_id
        )
        context.sandbox_mode = ponto_settings.sandbox_mode
        context.ponto_settings = ponto_settings

        # Activation status from userinfo
        context.organization_name = ponto_settings.organization_name or ""
        context.onboarding_complete = ponto_settings.onboarding_complete
        context.payments_activated = ponto_settings.payments_activated
        context.payment_requests_activated = ponto_settings.payment_requests_activated
        context.payments_activation_requested = ponto_settings.payments_activation_requested
        context.payment_requests_activation_requested = ponto_settings.payment_requests_activation_requested
        context.last_status_refresh = ponto_settings.last_status_refresh

        # Get default creditor info from Verenigingen Payments Settings
        payments_settings = get_payments_settings()
        # Display-only defaults for a debug form: blank when the read failed (#4165)
        context.default_creditor_name = (
            payments_settings.company_account_holder if payments_settings else None
        ) or ""
        context.default_creditor_iban = (payments_settings.company_iban if payments_settings else None) or ""
        # ponto_payment_description_template now in Verenigingen Payments Settings
        context.description_template = (
            payments_settings.ponto_payment_description_template if payments_settings else None
        ) or "Membership dues MEMBER_NAME (MEMBER_ID) - COVERAGE_START to COVERAGE_END"

    except Exception:
        context.ponto_configured = False
        context.sandbox_mode = True
        context.default_creditor_name = ""
        context.default_creditor_iban = ""
        context.description_template = ""
        context.ponto_settings = frappe._dict({})
        context.organization_name = ""
        context.onboarding_complete = False
        context.payments_activated = False
        context.payment_requests_activated = False
        context.payments_activation_requested = False
        context.payment_requests_activation_requested = False
        context.last_status_refresh = None

    # Get existing payment links for reference
    try:
        context.recent_payment_links = frappe.get_all(
            "Ponto Payment Link",
            filters={},
            fields=["name", "amount", "status", "payment_type", "description", "creation"],
            order_by="creation desc",
            limit=10,
        )
    except Exception:
        context.recent_payment_links = []

    return context


def has_ponto_debug_access():
    """Check if current user has access to Ponto debug page"""
    return user_has_any_role(Roles.PAYMENT_ADMIN_ROLES)


@frappe.whitelist(allow_guest=False)
@standard_api(operation_type=OperationType.FINANCIAL)
def create_payment_link(
    amount,
    description,
    payment_type="One-Time",
    frequency=None,
    creditor_name=None,
    creditor_iban=None,
    member=None,
    sales_invoice=None,
):
    """
    Create a new Ponto Payment Link for testing/debugging.

    Args:
        amount: Payment amount in EUR
        description: Payment description
        payment_type: "One-Time" or "Periodic"
        frequency: For periodic payments: "Monthly", "Quarterly", "Annually"
        creditor_name: Organization name (uses default if not provided)
        creditor_iban: Organization IBAN (uses default if not provided)
        member: Optional linked member
        sales_invoice: Optional linked sales invoice

    Returns:
        Dict with created payment link details
    """
    try:
        if not has_ponto_debug_access():
            frappe.throw(_("Access denied"))

        # Validate amount
        try:
            amount = float(amount)
            if amount <= 0:
                frappe.throw(_("Amount must be greater than zero"))
        except (ValueError, TypeError):
            frappe.throw(_("Invalid amount format"))

        # Get defaults if not provided
        if not creditor_name or not creditor_iban:
            payments_settings = get_payments_settings()
            if not payments_settings:
                frappe.throw(payments_settings_unavailable_message())
            if not creditor_name:
                creditor_name = payments_settings.company_account_holder
            if not creditor_iban:
                creditor_iban = payments_settings.company_iban

        if not creditor_name or not creditor_iban:
            frappe.throw(
                _("Creditor name and IBAN are required. Configure them in Verenigingen Payments Settings.")
            )

        # Create the payment link document
        doc = frappe.new_doc("Ponto Payment Link")
        doc.amount = amount
        doc.currency = "EUR"
        doc.description = description
        doc.payment_type = payment_type
        doc.creditor_name = creditor_name
        doc.creditor_iban = creditor_iban

        if payment_type == "Periodic" and frequency:
            doc.frequency = frequency

        if member:
            doc.member = member

        if sales_invoice:
            doc.sales_invoice = sales_invoice

        doc.insert()

        frappe.msgprint(
            _("Payment Link created: {0}").format(doc.name),
            indicator="green",
            alert=True,
        )

        return {
            "success": True,
            "name": doc.name,
            "status": doc.status,
            "amount": doc.amount,
            "description": doc.description,
            "payment_type": doc.payment_type,
            "creditor_name": doc.creditor_name,
            "creditor_iban": doc.creditor_iban,
        }

    except Exception as e:
        frappe.log_error(title="Ponto Payment Link Error", message=f"Create failed: {str(e)}")
        return {"success": False, "error": str(e)}


@frappe.whitelist(allow_guest=False)
@standard_api(operation_type=OperationType.FINANCIAL)
def submit_payment_link(payment_link_name):
    """
    Submit a payment link to create it in Ponto API.

    Args:
        payment_link_name: Name of the Ponto Payment Link document

    Returns:
        Dict with submission result including redirect_link
    """
    try:
        if not has_ponto_debug_access():
            frappe.throw(_("Access denied"))

        doc = frappe.get_doc("Ponto Payment Link", payment_link_name)

        if doc.docstatus != 0:
            frappe.throw(_("Payment link is already submitted"))

        doc.submit()

        return {
            "success": True,
            "name": doc.name,
            "status": doc.status,
            "redirect_link": doc.redirect_link,
            "ponto_request_id": doc.ponto_request_id,
        }

    except Exception as e:
        frappe.log_error(title="Ponto Payment Link Error", message=f"Submit failed: {str(e)}")
        return {"success": False, "error": str(e)}


@frappe.whitelist(allow_guest=False)
@standard_api(operation_type=OperationType.FINANCIAL)
def refresh_payment_link_status(payment_link_name):
    """
    Refresh the status of a payment link from Ponto API.

    Args:
        payment_link_name: Name of the Ponto Payment Link document

    Returns:
        Dict with refreshed status
    """
    try:
        if not has_ponto_debug_access():
            frappe.throw(_("Access denied"))

        doc = frappe.get_doc("Ponto Payment Link", payment_link_name)
        result = doc.refresh_status()

        return {
            "success": True,
            "name": doc.name,
            "status": doc.status,
            "debtor_name": doc.debtor_name,
            "debtor_iban": doc.debtor_iban,
            "debtor_bank": doc.debtor_bank,
        }

    except Exception as e:
        frappe.log_error(title="Ponto Payment Link Error", message=f"Refresh failed: {str(e)}")
        return {"success": False, "error": str(e)}


@frappe.whitelist(allow_guest=False)
@standard_api(operation_type=OperationType.FINANCIAL)
def list_payment_links(limit=20, status_filter=None):
    """
    List Ponto Payment Links.

    Args:
        limit: Maximum number of results
        status_filter: Optional status filter

    Returns:
        Dict with list of payment links
    """
    try:
        if not has_ponto_debug_access():
            frappe.throw(_("Access denied"))

        filters = {}
        if status_filter:
            filters["status"] = status_filter

        links = frappe.get_all(
            "Ponto Payment Link",
            filters=filters,
            fields=[
                "name",
                "amount",
                "currency",
                "description",
                "payment_type",
                "frequency",
                "status",
                "creditor_name",
                "redirect_link",
                "ponto_request_id",
                "member",
                "sales_invoice",
                "creation",
                "modified",
            ],
            order_by="creation desc",
            limit=int(limit),
        )

        return {
            "success": True,
            "count": len(links),
            "links": links,
        }

    except Exception as e:
        frappe.log_error(title="Ponto Payment Link Error", message=f"List failed: {str(e)}")
        return {"success": False, "error": str(e)}


@frappe.whitelist(allow_guest=False)
@standard_api(operation_type=OperationType.FINANCIAL)
def test_ponto_connection():
    """
    Test connection to Ponto API.

    Returns:
        Dict with connection test result
    """
    try:
        if not has_ponto_debug_access():
            frappe.throw(_("Access denied"))

        ponto_settings = frappe.get_single("Ponto Settings")
        result = ponto_settings.test_connection()

        return result

    except Exception as e:
        frappe.log_error(title="Ponto Connection Error", message=f"Test failed: {str(e)}")
        return {"success": False, "error": str(e)}
