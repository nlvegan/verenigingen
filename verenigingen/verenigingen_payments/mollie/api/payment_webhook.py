"""
Mollie Payment Webhook Handler

Hybrid implementation that can optionally use the service layer architecture.
Falls back to direct function calls if service layer is not available.
"""

import frappe
from frappe import _

from verenigingen.services.customer_group_resolver import resolve_non_group_customer_group
from verenigingen.utils.security.constant_time import safe_compare_digest

# Import extracted handlers
from verenigingen.verenigingen_payments.mollie.services.handlers import (
    check_payment_processing_status as _handler_check_payment_processing_status,
    find_donation_for_payment as _handler_find_donation_for_payment,
    find_donation_for_payment_by_id as _handler_find_donation_for_payment_by_id,
    find_donation_for_subscription_payment as _handler_find_donation_for_subscription_payment,
)

# ARCHIVED: handle_mollie_payment_webhook_DISABLED function moved to:
# archived/refund_chargeback_service/handle_mollie_payment_webhook_DISABLED.py
# Reason: Replaced by unified payment processing architecture
# Use unified_payment_api.handle_payment_webhook instead


# ==================================================================================
# LEGACY HELPER FUNCTIONS
# ==================================================================================
# The functions below are preserved for backward compatibility with test utilities.
# Production webhook processing now uses the WebhookService class above.
# These functions may contain outdated business logic and should not be used
# for new implementations.
# ==================================================================================


def find_donation_for_subscription_payment(payment_id, payment, with_lock=False):
    """
    Find donation record for subscription payments by looking at payment metadata.

    DELEGATED: This function now delegates to the extracted DonationLookup handler.

    Args:
        payment_id (str): Mollie payment ID
        payment: Full Mollie payment object (can be None if not available yet)
        with_lock (bool): If True, acquire FOR UPDATE lock
    """
    return _handler_find_donation_for_subscription_payment(payment_id, payment, with_lock)


def find_donation_for_payment_by_id(payment_id, with_lock=False):
    """
    Find donation record by payment_id (primary matching only).

    DELEGATED: This function now delegates to the extracted DonationLookup handler.

    Args:
        payment_id (str): Mollie payment ID
        with_lock (bool): If True, acquire FOR UPDATE lock to prevent race conditions
    """
    return _handler_find_donation_for_payment_by_id(payment_id, with_lock)


def check_payment_processing_status(donation, payment_id):
    """
    Check the processing status of each component with isolated idempotency checks.

    DELEGATED: This function now delegates to the extracted DonationLookup handler.

    Returns dict with status of:
    - payment_entry_created: Whether Payment Entry exists for this transaction ID
    - payment_history_exists: Whether payment history record exists for this transaction
    - donation_status_updated: Whether donation status is properly set
    - all_complete: Whether all components are processed
    """
    return _handler_check_payment_processing_status(donation, payment_id)


def find_donation_for_payment(payment_id, payment):
    """
    Find donation record for the given payment.

    DELEGATED: This function now delegates to the extracted DonationLookup handler.

    Matching strategy:
    1. Primary: Match by donation.payment_id
    2. Fallback: Match by customer + timestamp window (for edge cases)
    """
    return _handler_find_donation_for_payment(payment_id, payment)


def check_payment_processing_status_by_id(payment_id):
    """
    Check payment processing status by payment ID only

    Returns dict with all_complete=False if no donation found for the payment ID
    """
    donation = find_donation_for_payment_by_id(payment_id)
    if not donation:
        return {"all_complete": False, "message": "No donation found for payment ID"}

    return check_payment_processing_status(donation, payment_id)


def _create_customer_for_donor(donor_doc):
    """
    Create a Customer record for a donor (guest donation support)

    Args:
        donor_doc: Donor document

    Returns:
        Customer name if successful, None if failed
    """
    try:
        # Get company for customer creation
        settings = frappe.get_single("Verenigingen Settings")
        company = settings.company or frappe.defaults.get_global_default("company")

        # Resolve Customer Group via the shared helper. The previous code
        # tried "Individual" then "any leaf" then "All Customer Groups" (the
        # last branch is the group-node bug); the resolver does the safe
        # version (Selling Settings → "Individual" leaf → any leaf → throw).
        customer_group = resolve_non_group_customer_group()

        # Validate and get Territory with fallback
        territory = "Netherlands"
        if not frappe.db.exists("Territory", territory):
            frappe.logger().warning("⚠️ Territory 'Netherlands' not found, using fallback")
            # Get any non-group territory as fallback
            fallback_territory = frappe.get_value("Territory", {"is_group": 0}, "name")
            territory = fallback_territory or "All Territories"

        # Validate donor email
        donor_email = donor_doc.donor_email
        if donor_email and not frappe.utils.validate_email_address(donor_email):
            frappe.logger().warning("⚠️ Invalid email for donor %s: %s", donor_doc.name, donor_email)
            donor_email = None  # Customer creation can proceed without email

        # Create customer with validated information
        customer_doc = frappe.get_doc(
            {
                "doctype": "Customer",
                "customer_name": donor_doc.donor_name or f"Donor {donor_doc.name}",
                "customer_type": "Individual",
                "customer_group": customer_group,
                "territory": territory,
                "company": company,
                # Link to donor
                "custom_donor": donor_doc.name,
                # Contact information (only if valid)
                "email_id": donor_email,
            }
        )

        # Webhook user has Customer create permission via role
        customer_doc.insert()

        frappe.logger().info(
            "✅ Created customer %s for donor %s (group: %s, territory: %s)",
            customer_doc.name,
            donor_doc.name,
            customer_group,
            territory,
        )
        return customer_doc.name

    except Exception as e:
        frappe.logger().error("❌ Failed to create customer for donor %s: %s", donor_doc.name, str(e))
        return None


def _validate_payment_amount(payment):
    """
    Safely extract and validate payment amount with comprehensive error handling

    Args:
        payment: Mollie payment object

    Returns:
        float: Payment amount or 0.0 if invalid/unavailable

    Note:
        - Negative amounts are rejected (logged as error, returns 0.0)
        - Amounts over €100,000 are logged as unusual (but still processed)
    """
    # Maximum reasonable donation/payment amount (€100,000)
    MAX_REASONABLE_AMOUNT = 100000.0

    try:
        payment_id = getattr(payment, "id", "unknown")

        # Handle None payment object
        if not payment:
            frappe.logger().warning("⚠️ Payment object is None")
            return 0.0

        amount_obj = getattr(payment, "amount", None)

        # Handle missing amount entirely
        if not amount_obj:
            frappe.logger().warning("⚠️ Payment %s has no amount field", payment_id)
            return 0.0

        # Extract raw value based on format
        raw_value = None

        # Handle dictionary format (API response)
        if isinstance(amount_obj, dict):
            raw_value = amount_obj.get("value", 0)
        # Handle object format (SDK object)
        elif hasattr(amount_obj, "value"):
            raw_value = getattr(amount_obj, "value", 0)
        # Handle direct numeric value
        elif isinstance(amount_obj, (int, float, str)):
            raw_value = amount_obj
        else:
            frappe.logger().error("⚠️ Unknown amount format for payment %s: %s", payment_id, type(amount_obj))
            return 0.0

        # Convert to float
        if raw_value in [None, "", "0", "0.00"]:
            frappe.log_error(f"Zero/empty payment amount for {payment_id}", "Payment Amount Validation Error")
            frappe.throw(_("Payment {0} has zero or empty amount - cannot process").format(payment_id))

        value = float(raw_value)

        # RANGE VALIDATION: Reject negative amounts
        if value < 0:
            frappe.log_error(
                f"Negative payment amount detected: {payment_id} = {value}", "Payment Amount Validation Error"
            )
            frappe.throw(_("Payment {0} has negative amount ({1}) - rejecting").format(payment_id, value))

        # RANGE VALIDATION: Reject zero amounts
        if value == 0.0:
            frappe.log_error(f"Zero payment amount for {payment_id}", "Payment Amount Validation Error")
            frappe.throw(_("Payment {0} has zero amount - cannot process").format(payment_id))

        # RANGE VALIDATION: Log unusually large amounts (but process them)
        if value > MAX_REASONABLE_AMOUNT:
            frappe.logger().warning("⚠️ Payment %s has unusually large amount: €%.2f", payment_id, value)
            frappe.log_error(
                f"Unusually large payment amount: {payment_id} = €{value:.2f}", "Payment Amount Warning"
            )
            # Still process - just log for review

        return value

    except frappe.ValidationError:
        # Re-raise validation errors (from frappe.throw)
        raise
    except (ValueError, AttributeError, TypeError) as e:
        frappe.log_error(
            f"Payment amount validation error for {getattr(payment, 'id', 'unknown')}: {e}",
            "Payment Amount Validation Error",
        )
        frappe.throw(
            _("Invalid payment amount format for payment {0}").format(getattr(payment, "id", "unknown"))
        )


def _validate_webhook_signature():
    """
    Validate Mollie webhook signature using webhook secret key.

    NOTE: This is a STRICT HMAC validator that REQUIRES a signature header,
    distinct from the lenient ``verify_mollie_webhook_signature`` used by the
    active ``authenticate_mollie_webhook`` path. It currently has no production
    caller (only behavioural tests exercise it). Kept as a maintained utility
    pending a decision to wire it in or remove it.

    Raises:
        frappe.PermissionError: If signature validation fails
    """
    try:
        # Get request data
        request_body = frappe.request.get_data(as_text=True) if frappe.request else ""
        signature_header = frappe.request.headers.get("X-Mollie-Signature") if frappe.request else None

        if not signature_header:
            frappe.logger().warning("⚠️ No X-Mollie-Signature header found in webhook request")
            frappe.throw("Missing webhook signature", frappe.PermissionError)

        # Get webhook secret from Mollie Settings
        mollie_settings = frappe.get_single("Mollie Settings")
        webhook_secret = mollie_settings.get_webhook_secret()

        if not webhook_secret:
            frappe.logger().error("❌ No webhook secret configured in Mollie Settings")
            frappe.throw("Webhook secret not configured", frappe.PermissionError)

        # Calculate expected signature
        import hashlib
        import hmac

        expected_signature = hmac.new(
            webhook_secret.encode("utf-8"), request_body.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        # Extract signature from header (remove "sha256=" prefix if present)
        if signature_header.startswith("sha256="):
            received_signature = signature_header[7:]  # Remove "sha256=" prefix
        else:
            received_signature = signature_header

        # Compare signatures (constant time comparison for security)
        if not safe_compare_digest(received_signature, expected_signature):
            frappe.logger().error("❌ Webhook signature validation failed")
            frappe.logger().error(f"Expected: {expected_signature[:10]}...")
            frappe.logger().error(f"Received: {received_signature[:10]}...")
            frappe.throw("Invalid webhook signature", frappe.PermissionError)

        frappe.logger().info("✅ Webhook signature validated successfully")

    except frappe.PermissionError:
        raise  # Re-raise permission errors
    except Exception as e:
        frappe.logger().error(f"❌ Webhook signature validation error: {e}")
        frappe.throw(f"Webhook validation failed: {e}", frappe.PermissionError)
