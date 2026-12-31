"""
Donation Portal Web Interface and Processing System

This module provides the web interface and backend processing for the public
donation portal, enabling supporters to make both one-time and recurring
donations to the organization. It integrates with Dutch tax compliance
(ANBI) requirements and provides comprehensive donation management capabilities.

Key Features:
    * Public donation form with real-time validation
    * Integration with Dutch ANBI tax reporting requirements
    * Support for one-time and recurring donation workflows
    * Chapter-specific donation routing capabilities
    * Secure payment processing integration
    * Donor information management and privacy compliance
    * Automated receipt generation and distribution

ANBI Compliance:
    Implements Dutch ANBI (Algemeen Nut Beogende Instelling) compliance
    features including minimum reportable amounts, donor information
    collection, and automated reporting capabilities for tax purposes.

User Experience:
    Provides a streamlined donation experience with clear information
    about the organization's mission, transparent fee information,
    and immediate confirmation of donation processing.
"""

import frappe
from frappe import _
from frappe.utils import flt

from verenigingen.services.donation.public_donation_service import (
    get_public_donation_service,
    verify_donation_return_token,
)
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    public_api,
)
from verenigingen.utils.settings_utils import is_chapter_management_enabled
from verenigingen.utils.validation_utilities import QueryBuilder


def get_context(context):
    """Get context for donation page"""

    # Set page properties
    context.no_cache = 1
    context.show_sidebar = False
    context.title = _("Make a Donation")

    # Check if returning from payment (donation_id parameter). This is a
    # guest-reachable GET with no session, so `token` -- an HMAC minted only
    # when we built this donation's own Mollie return_url -- is the only
    # ownership proof available. A missing/wrong token is treated exactly
    # like an unknown donation_id (same payment_status, no donation_result
    # at all) so a stranger walking the sequential donation_id series
    # cannot use this page to learn a donation's amount, date or purpose
    # (#1018).
    donation_id = frappe.form_dict.get("donation_id")
    if donation_id:
        try:
            donation = frappe.get_doc("Donation", donation_id)
        except frappe.DoesNotExistError:
            frappe.log_error(f"Donation {donation_id} not found on return from payment")
            context.payment_status = "error"
        else:
            token = frappe.form_dict.get("token")
            if not verify_donation_return_token(donation.name, token):
                frappe.log_error(
                    title="Donation Return Token Mismatch",
                    message=f"Donation {donation_id} return rejected: missing or invalid token",
                )
                context.payment_status = "error"
            else:
                context.donation_result = donation
                status = get_public_donation_service().resolve_return_payment_status(donation)
                context.payment_status = status["payment_status"]
                context.title = status["title"]
                if status.get("payment_pending_webhook"):
                    context.payment_pending_webhook = True

    # Get verenigingen settings
    from verenigingen.utils.settings_utils import get_verenigingen_settings

    settings = get_verenigingen_settings()
    if not settings:
        frappe.throw(
            _("Verenigingen Settings not configured. Please run app installation setup."),
            frappe.ValidationError,
        )
    from verenigingen.services.donation.public_donation_service import get_online_donation_limits

    online_minimum, online_maximum = get_online_donation_limits()
    context.settings = {
        "company_name": frappe.get_value("Company", settings.company, "company_name"),
        "enable_chapter_management": is_chapter_management_enabled(),
        "organization_email_domain": getattr(settings, "organization_email_domain", ""),
        "anbi_minimum_reportable_amount": flt(getattr(settings, "anbi_minimum_reportable_amount", 500)),
        # Same values the server enforces in PublicDonationService.submit
        "online_donation_minimum_amount": online_minimum,
        "online_donation_maximum_amount": online_maximum,
    }

    # Get chapters for earmarking
    chapters = []
    if is_chapter_management_enabled():
        chapters = QueryBuilder.get_all_active_records(
            "Chapter", additional_filters={"published": 1}, fields=["name"], order_by="name"
        )
    context.chapters = chapters

    # Get available donation campaigns
    campaigns = frappe.get_all("Donation Campaign", fields=["name"], order_by="name")
    context.campaigns = campaigns

    # Get donor types for new donor creation (from Select field options)
    donor_types = [
        {"name": "Individual", "donor_type": "Individual"},
        {"name": "Organization", "donor_type": "Organization"},
    ]
    context.donor_types = donor_types
    context.default_donor_type = getattr(settings, "default_donor_type", "Individual")

    # Payment method configuration - build dynamically based on what's available
    from verenigingen.verenigingen_payments.hooks import PaymentHook

    available_methods = PaymentHook.get_available_methods()

    # Map PaymentHook method IDs back to form values and labels
    method_display = {
        PaymentHook.MOLLIE: {
            "value": "Mollie",
            "label": _("Online Payment"),
            "description": _("Pay online with iDEAL, credit card, or other methods"),
        },
        PaymentHook.PONTO: {
            "value": "Ponto",
            "label": _("Bank Payment"),
            "description": _("Pay directly from your bank account"),
        },
        PaymentHook.SEPA: {
            "value": "SEPA Direct Debit",
            "label": _("SEPA Direct Debit"),
            "description": _("Authorize us to collect the donation from your account"),
        },
        PaymentHook.BANK_TRANSFER: {
            "value": "Bank Transfer",
            "label": _("Bank Transfer"),
            "description": _("Transfer money directly to our bank account"),
        },
        PaymentHook.CASH: {
            "value": "Cash",
            "label": _("Cash"),
            "description": _("Pay in cash at our office or events"),
        },
    }

    # The mandate text a donor agrees to when choosing SEPA Direct Debit (#2423). The form
    # sends back the hash of what it displayed; the server refuses a stale one.
    from verenigingen.services.payment.sepa_mandate_consent import (
        get_mandate_consent_text,
        hash_consent_text,
    )

    context.mandate_consent_text = get_mandate_consent_text()
    context.mandate_consent_text_hash = hash_consent_text(context.mandate_consent_text)

    context.payment_methods = [
        method_display[m["id"]] for m in available_methods if m["id"] in method_display
    ]

    # Check if user is logged in and get existing donor info
    context.user_info = {}
    if frappe.session.user != "Guest":
        user = frappe.get_doc("User", frappe.session.user)
        context.user_info = {
            "email": user.email,
            "full_name": user.get_fullname(),
            "first_name": user.first_name,
            "last_name": user.last_name,
        }

        # Check if user is already a donor. More than one Donor sharing this
        # e-mail is an unresolvable ambiguity -- refuse (do not prefill)
        # rather than silently showing one arbitrary duplicate's name/phone
        # as "your existing donor record" (#1396, same rule as #1356/#1384/
        # #1389/#1392/#1406).
        from verenigingen.services.member.donor.donor_member_reconciliation import find_donors_by_field
        from verenigingen.utils.error_codes import log_operation_error

        matches = find_donors_by_field("donor_email", user.email)
        if len(matches) > 1:
            frappe.logger("verenigingen.donor_mapping").warning(
                f"Multiple donors ({len(matches)}) found for donor_email={user.email!r}. "
                f"Refusing to prefill an arbitrary one: {[d.name for d in matches]}"
            )
            log_operation_error(
                "DONOR_001",
                f"donor_email {user.email}",
                additional_info={
                    "donor_email": user.email,
                    "matching_donors": [d.name for d in matches],
                },
            )
        elif matches:
            donor_doc = frappe.get_doc("Donor", matches[0].name)
            context.existing_donor = {
                "name": donor_doc.name,
                "donor_name": donor_doc.donor_name,
                "donor_email": donor_doc.donor_email,
                "phone": getattr(donor_doc, "phone", ""),
                "donor_type": donor_doc.donor_type,
            }

    return context


@frappe.whitelist(allow_guest=True, methods=["POST"])
@public_api(operation_type=OperationType.FINANCIAL)
def submit_donation(**kwargs):
    """Process donation form submission (delegates to PublicDonationService)."""
    return get_public_donation_service().submit(frappe._dict(kwargs))


# process_mollie_subscription function removed - now handled by MolliePaymentService


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_donation_status(donation_id):
    """Get donation status for tracking (delegates to PublicDonationService)."""
    return get_public_donation_service().get_donation_status_data(donation_id)


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def mark_donation_paid(donation_id, payment_reference: str | None = None):
    """Mark donation as paid (delegates to PublicDonationService)."""
    return get_public_donation_service().mark_donation_paid_impl(donation_id, payment_reference)


@frappe.whitelist(allow_guest=True)
@public_api(operation_type=OperationType.FINANCIAL)
def retry_payment(donation_id, donor_email: str | None = None):
    """Retry payment for a failed donation by redirecting to Mollie payment page.

    Guest-reachable by design (see retry_payment_impl's docstring). Since
    there is no session to check ownership against, the caller must supply
    the donor_email on file for the donation (#969).
    """
    payment_url = get_public_donation_service().retry_payment_impl(donation_id, donor_email)
    frappe.local.response["type"] = "redirect"
    frappe.local.response["location"] = payment_url
