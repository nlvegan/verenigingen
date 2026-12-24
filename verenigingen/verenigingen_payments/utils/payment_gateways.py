"""
Payment Gateway Abstraction Layer
Provides a unified interface for different payment methods (Mollie, SEPA, etc.)
"""

from abc import ABC, abstractmethod

import frappe
from frappe import _
from frappe.utils import flt, getdate

from verenigingen.services.payment.sepa_mandate_consent import (
    LIFECYCLE_WRITE_FLAG,
    check_member_consent,
    record_member_consent,
    user_is_staff,
)
from verenigingen.utils.member_utils import validate_member_ownership
from verenigingen.utils.secure_operations import save_as_system_user, secure_document_operation
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api, public_api
from verenigingen.utils.security.permission_existence_guard import require_record_permission
from verenigingen.utils.settings_utils import get_payments_settings
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    rollback_to_savepoint,
    safe_savepoint_name,
)
from verenigingen.utils.validation_utilities import DocumentExistenceValidator
from verenigingen.verenigingen_payments.mollie.exceptions import is_payment_not_found
from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
    CompletePaymentService,
)
from verenigingen.verenigingen_payments.mollie.services.subscription_description import (
    get_member_subscription_description,
)
from verenigingen.verenigingen_payments.mollie.utils.amount_helpers import paid_amount_in_eur
from verenigingen.verenigingen_payments.mollie.utils.common_helpers import (
    convert_frequency_to_mollie_interval,
    create_error_response,
    format_mollie_amount,
    format_mollie_amount_string,
    get_member_by_subscription_id,
    get_members_by_customer,
    is_valid_mollie_interval,
    log_mollie_error,
    validate_mollie_interval,
)
from verenigingen.verenigingen_payments.mollie.utils.subscription_activation_reasons import (
    IDEMPOTENCY_KEY_CONFLICT,
    INVALID_INTERVAL,
    MISSING_CUSTOMER_ID,
    MISSING_SUBSCRIPTION_DETAILS,
    MOLLIE_BAD_REQUEST,
)
from verenigingen.verenigingen_payments.utils import charge_amount
from verenigingen.verenigingen_payments.utils.invoice_candidates import (
    log_ambiguous_refusal,
    unambiguous_invoice,
)
from verenigingen.verenigingen_payments.utils.mandate_candidates import (
    cancel_active_mandates,
    carry_forward_purposes,
)
from verenigingen.verenigingen_payments.utils.mollie_customer_id_list import (
    split_mollie_customer_ids,
)
from verenigingen.verenigingen_payments.utils.mollie_idempotency_key import (
    refuse_staff_cancelled_forward_payment,
)
from verenigingen.verenigingen_payments.utils.payment_data_extractor import get_payment_data_extractor


class PaymentGateway(ABC):
    """Abstract base class for payment gateways"""

    @abstractmethod
    def process_payment(self, donation, form_data):
        """Process payment for a donation"""

    @abstractmethod
    def handle_webhook(self, payload):
        """Handle payment gateway webhook"""

    @abstractmethod
    def get_payment_status(self, payment_id):
        """Get payment status from gateway"""


def _first_real_error(errors, is_not_found=is_payment_not_found):
    """The first error that is NOT a 404 "not this customer's subscription", else the first error.

    Trying each listed customer id (#3251) yields a 404 from every non-owner; a real failure on the
    owning id (outage, 5xx) must not be masked by a later non-owner's 404. ``errors`` are
    exceptions, or gateway error dicts with ``is_not_found=lambda failure: failure.get("not_found")``.
    """
    for error in errors:
        if not is_not_found(error):
            return error
    return errors[0]


def _failure_is_not_found(failure):
    """A gateway error dict's flag, set from the exception where it was caught."""
    return bool(failure.get("not_found"))


def _refuse_sales_invoice(ref_doc):
    """Refusal for a Sales Invoice reference, or None for anything else (#2238).

    BankTransfer, Ponto and SEPA were written for a Donation: they read ``amount`` /
    ``donor`` and write ``payment_id`` / ``sepa_mandate``, none of which a Sales Invoice has.
    They already failed closed, but only by accident and mid-way (Ponto leaked an internal
    AttributeError text to the caller). Maintainer ruling 2026-11-10: refuse BEFORE any side
    effect (the wording the Mollie gate had, #2225; #2244 lifted that gate for Mollie only). Lives
    in the gateways, not the hook, so it covers every caller of ``process_payment``.
    """
    if getattr(ref_doc, "doctype", None) == "Sales Invoice":
        return {
            "status": "error",
            "message": _("Paying an invoice through this page is not available yet."),
        }
    return None


class BankTransferGateway(PaymentGateway):
    """Handler for bank transfer payments"""

    def process_payment(self, donation, form_data):
        """Generate bank transfer instructions"""
        refusal = _refuse_sales_invoice(donation)
        if refusal:
            return refusal

        settings = frappe.get_single("Verenigingen Settings")
        payments_settings = get_payments_settings()
        company = frappe.get_doc("Company", settings.company)

        # Generate unique payment reference
        payment_reference = f"DON-{donation.name}-{donation.creation.strftime('%Y%m%d')}"

        # Update donation with payment reference
        donation.db_set("payment_id", payment_reference)

        return {
            "status": "awaiting_transfer",
            "payment_reference": payment_reference,
            "bank_details": {
                "account_holder": company.company_name,
                "iban": getattr(payments_settings, "company_iban", ""),
                "bic": getattr(payments_settings, "company_bic", ""),
                "reference": payment_reference,
                "amount": donation.amount,
            },
            "instructions": _("Please transfer the exact amount and include the reference number"),
            "expected_days": 1,
        }

    def handle_webhook(self, payload):
        """Bank transfers don't have webhooks - manual reconciliation"""
        return {"status": "not_applicable"}

    def get_payment_status(self, payment_id):
        """Check if bank transfer has been received"""
        # This would typically integrate with bank API or manual reconciliation
        return {"status": "pending", "message": "Manual verification required"}


class MollieGateway(PaymentGateway):
    """
    Complete Mollie payment gateway implementation

    Provides full Mollie payment processing functionality including:
    - Payment creation with Mollie API
    - Real-time payment status checking
    - Webhook handling for payment updates
    - Multi-currency and multi-configuration support
    - Error handling and recovery

    This implementation matches the functionality from the Frappe Payments PR
    while integrating with the verenigingen payment gateway architecture.
    """

    def __init__(self, gateway_name="Default"):
        """
        Initialize Mollie gateway with configuration

        Args:
            gateway_name (str): Name of Mollie Settings configuration to use
        """
        frappe.logger().error("🏗️ MollieGateway.__init__ called")
        self.gateway_name = gateway_name

        frappe.logger().error("🏗️ Getting Mollie settings...")
        try:
            self.settings = self._get_mollie_settings()
            frappe.logger().error("✅ Mollie settings loaded successfully")
        except Exception as e:
            frappe.logger().error(f"❌ Failed to load Mollie settings: {str(e)}")
            raise e

        frappe.logger().error("🏗️ Getting Mollie client...")
        try:
            self.client = self._get_mollie_client()
            frappe.logger().error("✅ Mollie client loaded successfully")
        except Exception as e:
            frappe.logger().error(f"❌ Failed to load Mollie client: {str(e)}")
            raise e

    def process_payment(self, donation, form_data):
        """
        Create Mollie payment and return checkout information

        Args:
            donation: Donation document to process payment for
            form_data (dict): Form data containing payment details

        Returns:
            dict: Payment processing result with status and redirect information
        """
        try:
            frappe.logger().info(f"🎯 MollieGateway.process_payment() started for {donation.name}")
            frappe.logger().info(f"📋 Donation object type: {type(donation)}")
            frappe.logger().info(f"📋 Donation attributes: {dir(donation)}")
            frappe.logger().info(f"📋 Form data: {form_data}")

            # Debug donation object fields
            for attr in ["amount", "currency", "name", "doctype"]:
                try:
                    value = getattr(donation, attr, "NOT_FOUND")
                    frappe.logger().info(f"📋 donation.{attr}: {value} (type: {type(value)})")
                except Exception as e:
                    frappe.logger().error(f"📋 Error accessing donation.{attr}: {e}")

            # A Sales Invoice is payable here only when it belongs to a Member (#2244, maintainer
            # ruling 2026-11-20): the webhook books it through the dues path, which needs one.
            # Refused BEFORE any Mollie call, so no payment is taken that cannot be booked.
            if getattr(donation, "doctype", None) == "Sales Invoice" and not getattr(
                donation, "member", None
            ):
                return {
                    "status": "error",
                    "message": _("This invoice cannot be paid through this page."),
                }

            amount = self._amount_to_charge(donation)
            if amount is None:
                return {
                    "status": "error",
                    "message": _("There is nothing left to pay on this document."),
                }

            # Validate currency support - ensure we have a valid currency
            currency = getattr(donation, "currency", "EUR") or "EUR"
            frappe.logger().info(f"💴 Using currency: {currency}")
            self.settings.validate_transaction_currency(currency)
            frappe.logger().info("✅ Currency validation passed")

            # Prepare payment data with redirect URL
            frappe.logger().info("🌐 Generating redirect and webhook URLs...")
            redirect_url = self.settings.get_redirect_url(donation.doctype, donation.name)
            webhook_url = self.settings.get_webhook_url()
            frappe.logger().info(f"🔗 Redirect URL: {redirect_url}")
            frappe.logger().info(f"🪝 Webhook URL: {webhook_url}")

            # Use custom description if provided (for webhook metadata), otherwise default
            description = form_data.get("description_override", f"Donation {donation.name}")

            payment_data = {
                "amount": format_mollie_amount(amount, currency),
                "description": description,
                "redirectUrl": redirect_url,
                "webhookUrl": webhook_url,
                "metadata": {
                    "donation_id": donation.name,
                    "reference_doctype": donation.doctype,
                    "reference_docname": donation.name,
                },
            }

            # A recurring charge is created by the subscription flows, which resolve the
            # customer server-side. This endpoint only takes one-off and first payments.
            if form_data.get("recurring_payment"):
                return {
                    "status": "error",
                    "message": _("Recurring charges cannot be created through this page."),
                }

            # Add billing address if email available
            email = self._get_email_from_form_or_doc(donation, form_data)
            if email:
                payment_data["billingAddress"] = {"email": email}
                frappe.logger().info(f"📧 Added billing email: {email}")

            # Add sequenceType for subscription setup (per Mollie API requirements)
            if form_data.get("subscription_setup"):
                # For first payment in subscription flow - establishes mandate
                payment_data["sequenceType"] = "first"
                frappe.logger().info("🎯 Added sequenceType: 'first' for subscription setup")

                # Add subscription metadata for webhook processing.
                #
                # Validated before the payment exists, so a refusal costs the donor
                # nothing. The throw does not reach the donor verbatim -- process_payment's
                # own except turns it into the generic "Payment setup failed", with the
                # specific interval in the Error Log -- but no payment is created, which
                # is the part that matters.
                #
                # Note this method is NOT the public donation form's path: donate.html
                # reaches Mollie through CompletePaymentService, which validates the same
                # value at its own metadata write. This branch serves the mollie_checkout
                # guest endpoint.
                subscription_interval = validate_mollie_interval(
                    form_data.get("subscription_interval", "1 month"),
                    context=f"donation {donation.name}",
                )
                payment_data["metadata"].update(
                    {
                        "subscription_setup": "true",
                        "subscription_interval": subscription_interval,
                        "subscription_amount": format_mollie_amount_string(amount),
                        "subscription_currency": currency,
                    }
                )
                frappe.logger().info(f"📋 Added subscription metadata: interval={subscription_interval}")

                # The Mollie customer comes from the document being paid, never from the
                # request: it decides whose payment method the payment is attached to.
                customer_id = self._stored_mollie_customer_id(donation)
                if customer_id:
                    payment_data["customerId"] = customer_id
                    payment_data["metadata"]["customer_id"] = customer_id
                    frappe.logger().info(f"👤 Added customerId: {customer_id}")

            frappe.logger().info(
                f"📋 Payment data prepared: amount={payment_data['amount']}, description='{payment_data['description']}'"
            )

            # Create payment with Mollie
            frappe.logger().info("🚀 Calling Mollie API: client.payments.create()")
            payment = self.client.payments.create(payment_data)
            frappe.logger().info("✅ Mollie API responded successfully")

            # Log payment response structure for debugging
            frappe.logger().info(f"💳 Payment ID: {payment.id}")
            frappe.logger().info(f"📊 Payment status: {payment.status}")
            frappe.logger().info(f"⏰ Expires at: {payment.expires_at}")

            # Extract checkout URL according to Mollie spec
            checkout_url = None
            if hasattr(payment, "checkout_url"):
                checkout_url = payment.checkout_url
                frappe.logger().info(f"🔗 Using payment.checkout_url: {checkout_url}")
            elif hasattr(payment, "_links") and hasattr(payment._links, "checkout"):
                checkout_url = payment._links.checkout.href
                frappe.logger().info(f"🔗 Using payment._links.checkout.href: {checkout_url}")
            else:
                frappe.logger().error("❌ No checkout URL found in Mollie response!")
                frappe.logger().error(f"❌ Payment object attributes: {dir(payment)}")
                raise Exception("No checkout URL found in Mollie payment response")

            # Update donation with payment details (only if it's a real document)
            if hasattr(donation, "db_set") and callable(donation.db_set):
                # A Sales Invoice has neither column; db_set on it raised AFTER the Mollie
                # payment existed, so the payer got an error for a live payment (#2225).
                if self._has_field(donation, "payment_id"):
                    donation.db_set("payment_id", payment.id)
                if hasattr(donation, "payment_status") and self._has_field(donation, "payment_status"):
                    donation.db_set("payment_status", "Open")
                frappe.logger().info("📝 Updated donation with payment details")

            # Log payment creation
            frappe.logger().info(
                f"🎉 Successfully created Mollie payment {payment.id} for donation {donation.name}"
            )

            # Handle timezone-aware expires_at from Mollie API
            from ..utils.timezone_utils import ensure_timezone_naive, parse_mollie_datetime

            # Parse and convert timezone-aware datetime to naive for Frappe compatibility
            expires_at_aware = (
                parse_mollie_datetime(payment.expires_at)
                if isinstance(payment.expires_at, str)
                else payment.expires_at
            )
            expires_at_naive = ensure_timezone_naive(expires_at_aware)

            return {
                "status": "redirect_required",
                "payment_url": checkout_url,
                "payment_id": payment.id,
                "expires_at": (
                    expires_at_naive.isoformat() if expires_at_naive else None
                ),  # Convert to string for JSON serialization
                "message": _("Redirecting to Mollie for payment..."),
            }

        except Exception as e:
            frappe.logger().error(f"💥 Exception in MollieGateway.process_payment: {str(e)}")
            frappe.logger().error(
                f"📋 Payment data that failed: {payment_data if 'payment_data' in locals() else 'Not yet created'}"
            )

            # Enhanced error logging with full traceback
            import traceback

            full_traceback = traceback.format_exc()
            frappe.logger().error(f"🔍 Full Python traceback:\n{full_traceback}")

            # Also log donation object details for debugging
            frappe.logger().error(f"🗃️ Donation object type: {type(donation)}")
            frappe.logger().error(f"🗃️ Donation object attributes: {dir(donation)}")

            frappe.log_error(
                f"Mollie payment creation failed for {donation.name}: {str(e)}\nFull traceback: {full_traceback}",
                "Mollie Payment Error",
            )
            return {
                "status": "error",
                "message": _("Payment setup failed. Please try again or contact support."),
            }

    def handle_webhook(self, payload):
        """
        Handle Mollie webhook notifications for payment status updates

        Args:
            payload (dict): Webhook payload from Mollie

        Returns:
            dict: Processing result
        """
        try:
            payment_id = payload.get("id")
            print(f"🔍 WEBHOOK START: Processing payment_id = {payment_id}")
            if not payment_id:
                print("❌ WEBHOOK ERROR: No payment ID in payload")
                return {"status": "ignored", "reason": "No payment ID in payload"}

            # Get payment from Mollie
            print(f"🔍 MOLLIE API: Calling client.payments.get({payment_id})")
            payment = self.client.payments.get(payment_id)
            print("✅ MOLLIE API: Payment retrieved successfully")

            # Debug: Print payment data structure
            print("🔍 MOLLIE API RESPONSE:")
            print(f"   Payment ID: {payment.id}")
            print(f"   Status: {payment.status}")
            print(f"   Amount: {payment.amount}")
            print(
                f"   Currency: {getattr(payment.amount, 'currency', 'N/A') if hasattr(payment, 'amount') else 'N/A'}"
            )
            print(f"   Description: {getattr(payment, 'description', 'N/A')}")
            print(f"   Method: {getattr(payment, 'method', 'N/A')}")
            print(f"   Created: {getattr(payment, 'created_at', 'N/A')}")
            print(f"   Paid at: {getattr(payment, 'paid_at', 'N/A')}")
            print(f"   Metadata: {getattr(payment, 'metadata', 'N/A')}")
            print(f"   Checkout URL: {getattr(payment, 'checkout_url', 'N/A')}")

            # Find the related document
            metadata = getattr(payment, "metadata", {})
            reference_doctype = metadata.get("reference_doctype") if metadata else None
            reference_docname = metadata.get("reference_docname") if metadata else None

            print("🔍 METADATA EXTRACTION:")
            print(f"   reference_doctype: {reference_doctype}")
            print(f"   reference_docname: {reference_docname}")

            if not (reference_doctype and reference_docname):
                print("❌ WEBHOOK IGNORED: No reference document in metadata")
                print(f"   Expected metadata fields but got: {metadata}")
                return {"status": "ignored", "reason": "No reference document in metadata"}

            # Update document based on payment status
            doc = frappe.get_doc(reference_doctype, reference_docname)

            if payment.is_paid():
                print("✅ PAYMENT PAID: Processing payment completion")
                # Payment successful
                doc.db_set("paid", 1)
                print(f"✅ Set paid = 1 on {reference_docname}")

                if hasattr(doc, "payment_status"):
                    doc.db_set("payment_status", "Completed")
                    print(f"✅ Set payment_status = Completed on {reference_docname}")

                # Create payment entry if method exists
                if hasattr(doc, "create_payment_entry"):
                    print(f"🔍 CALLING: doc.create_payment_entry() on {reference_docname}")
                    result = doc.create_payment_entry()
                    print(f"✅ create_payment_entry() returned: {result}")
                else:
                    print(f"❌ NO create_payment_entry method on {reference_doctype}")

                # Call custom payment completion hook if exists
                if hasattr(doc, "on_payment_authorized"):
                    print(f"🔍 CALLING: doc.on_payment_authorized('Completed') on {reference_docname}")
                    doc.on_payment_authorized("Completed")
                    print("✅ on_payment_authorized() completed")
                else:
                    print(f"❌ NO on_payment_authorized method on {reference_doctype}")

                frappe.logger().info(f"Payment {payment_id} completed for {reference_docname}")
                print(f"✅ WEBHOOK SUCCESS: Payment {payment_id} completed for {reference_docname}")
                return {"status": "processed", "payment_status": "completed"}

            elif payment.is_canceled() or payment.is_expired() or payment.is_failed():
                # Payment failed/cancelled
                if hasattr(doc, "payment_status"):
                    doc.db_set("payment_status", "Cancelled")

                frappe.logger().info(f"Payment {payment_id} failed/cancelled for {reference_docname}")
                return {"status": "processed", "payment_status": "failed"}

            else:
                # Payment still pending
                if hasattr(doc, "payment_status"):
                    doc.db_set("payment_status", "Pending")

                return {"status": "processed", "payment_status": "pending"}

        except Exception as e:
            log_mollie_error("Webhook Processing", e)
            return create_error_response(str(e))

    def get_payment_status(self, payment_id):
        """
        Get current payment status from Mollie API

        Args:
            payment_id (str): Mollie payment ID

        Returns:
            dict: Payment status information
        """
        try:
            payment = self.client.payments.get(payment_id)

            if payment.is_paid():
                return {
                    "status": "Completed",
                    "payment_url": None,
                    "message": "Payment completed successfully",
                }
            elif payment.is_pending():
                return {
                    "status": "Pending",
                    "payment_url": payment.checkout_url,
                    "amount": self._payment_amount_value(payment),
                    "message": "Payment is being processed",
                }
            elif payment.is_open():
                return {
                    "status": "Open",
                    "payment_url": payment.checkout_url,
                    "amount": self._payment_amount_value(payment),
                    "message": "Payment is waiting for completion",
                }
            else:
                return {
                    "status": "Cancelled",
                    "payment_url": None,
                    "message": "Payment was cancelled or expired",
                }

        except Exception as e:
            frappe.log_error(
                f"Error checking Mollie payment status {payment_id}: {str(e)}", "Mollie Status Check"
            )
            return {"status": "Error", "message": f"Could not check payment status: {str(e)}"}

    def create_new_payment_for_cancelled(self, donation, form_data):
        """
        Create new payment if previous one was cancelled/expired

        Args:
            donation: Donation document
            form_data (dict): Form data

        Returns:
            dict: New payment result
        """
        try:
            # Clear old payment ID. None, not "": payment_id is unique, and
            # db_set goes through neither validate() nor get_valid_dict(), so ""
            # would be written verbatim -- and MariaDB permits many NULLs under a
            # unique index but only one "". Two donations whose payments were
            # recreated would otherwise collide on the empty string.
            donation.db_set("payment_id", None)
            if hasattr(donation, "payment_status"):
                donation.db_set("payment_status", "")

            # Create new payment
            return self.process_payment(donation, form_data)

        except Exception as e:
            log_mollie_error(
                "Payment Recreation",
                e,
                {"donation": donation.name if hasattr(donation, "name") else "Unknown"},
            )
            return create_error_response(_("Could not create new payment. Please try again."))

    @staticmethod
    def _payment_amount_value(payment):
        """The amount (float) Mollie holds on ``payment``, or None when it cannot be read."""
        amount = getattr(payment, "amount", None)
        if not isinstance(amount, dict):
            return None
        try:
            return flt(amount.get("value"))
        except (TypeError, ValueError):
            return None

    def cancel_payment(self, payment_id):
        """Best-effort cancel of an open Mollie payment; True when Mollie accepted it (#2244).

        Used when an invoice's open payment no longer matches what is owed. A failure is an
        Error Log row, not an exception: the caller creates the replacement anyway, and a stale
        payment that is still paid is caught by the webhook (its id is no longer the invoice's).
        """
        try:
            self.client.payments.delete(payment_id)
            return True
        except Exception:  # swallow-ok: best-effort; the replacement is created anyway (see docstring)
            frappe.log_error(
                title="Mollie Stale Payment Cancel Failed",
                message=f"Could not cancel Mollie payment {payment_id}.\n{frappe.get_traceback()}",
            )
            return False

    @staticmethod
    def _amount_to_charge(doc):
        """What Mollie is asked to collect for ``doc``; None means refuse (nothing to collect).

        A Sales Invoice charges its ``outstanding_amount`` (maintainer ruling, #2225): never
        ``grand_total`` of a partly paid invoice, never a client-sent figure. A draft is refused
        because its outstanding mirrors grand_total (#209/#856); a settled or over-credited one
        has nothing left. Anything else (Donation) keeps its own ``amount``.
        """
        if getattr(doc, "doctype", None) != "Sales Invoice":
            return doc.amount
        return charge_amount.sales_invoice_charge_amount(doc)

    @classmethod
    def _stored_mollie_customer_id(cls, doc):
        """The Mollie customer recorded on ``doc`` itself (a Donation), or None."""
        if not cls._has_field(doc, "mollie_customer_id"):
            return None
        return getattr(doc, "mollie_customer_id", None) or None

    @staticmethod
    def _has_field(doc, fieldname):
        """True unless ``doc`` is a real Document whose doctype lacks ``fieldname``."""
        meta = getattr(doc, "meta", None)
        return meta is None or meta.has_field(fieldname)

    def _get_mollie_settings(self):
        """Get Mollie settings configuration"""
        try:
            from verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings import (
                get_mollie_settings,
            )

            return get_mollie_settings()
        except Exception as e:
            frappe.throw(_("Mollie gateway '{0}' not configured: {1}").format(self.gateway_name, str(e)))

    def _get_mollie_client(self):
        """Get configured Mollie API client"""
        return self.settings.get_mollie_client()

    def _get_redirect_url(self, donation):
        """Get redirect URL after payment"""
        return self.settings.get_redirect_url(donation.doctype, donation.name)

    def _get_email_from_form_or_doc(self, donation, form_data):
        """Extract email from form data or document"""
        # Try form data first
        email = form_data.get("donor_email") or form_data.get("email")

        # Fall back to document fields
        if not email:
            for field in ["donor_email", "email", "contact_email"]:
                if hasattr(donation, field):
                    email = getattr(donation, field)
                    if email:
                        break

        return email

    def create_subscription(self, member, subscription_data):
        """
        Create Mollie subscription for recurring membership dues

        CompletePaymentService owns the Member update (mollie_customer_id,
        mollie_subscription_id, subscription_status, next_payment_date) and
        writes it via frappe.db.set_value - so the passed-in `member` document
        object is stale after this call; reload() it if you need the new values.

        Args:
            member: Member document
            subscription_data (dict): Subscription configuration

        Returns:
            dict: Subscription creation result
        """
        try:
            if not self.settings.enable_subscriptions:
                return {
                    "status": "error",
                    "message": _("Subscriptions are not enabled for this Mollie gateway"),
                }

            # Prepare customer data. owner_doctype/owner_name make the service
            # resolve the Mollie customer against this Member - not against a
            # Donor that happens to share the email address.
            customer_data = {
                "name": f"{member.first_name} {member.last_name}".strip(),
                "email": member.email,
                "owner_doctype": "Member",
                "owner_name": member.name,
                "metadata": {
                    "member_id": member.name,
                    "member_number": getattr(member, "member_id", ""),
                    "reference_doctype": "Member",
                    "reference_docname": member.name,
                },
            }

            # Passthrough allow-list: anything missing is silently rewritten to
            # "1 month" below, so a gap here is an overbilling bug, not a no-op.
            #
            # Scope is exactly what can reach this method. Both production callers
            # -- _activate_subscription_after_first_payment and
            # create_member_subscription -- ultimately carry a Membership Dues
            # Schedule billing_frequency through convert_frequency_to_mollie_interval()
            # (mollie/utils/common_helpers.py), whose output for that vocabulary is
            # the set below. "12 months" (Annual) was missing, which downgraded every
            # annual subscription to monthly.
            #
            # "2 weeks" is deliberately absent: it comes only from Bi-Weekly, which
            # is Donation.recurring_frequency vocabulary, and donation subscriptions
            # bypass this method entirely (they call customer.subscriptions.create()
            # directly). Adding it would widen the allow-list for input that cannot
            # arrive.
            #
            # "1 year" is absent because Mollie rejects it outright -- 422 "The
            # interval unit is invalid", verified against the live test API. An
            # annual subscription must be expressed as "12 months".
            #
            # NOT to be confused with BILLING_INTERVAL_TO_MOLLIE_FORMAT in
            # mollie_subscription_sync_service.py: that map feeds MollieClient
            # directly and never reaches this method.
            interval_mapping = {
                "1 day": "1 day",
                "1 week": "1 week",
                "1 month": "1 month",
                "3 months": "3 months",
                "6 months": "6 months",
                "12 months": "12 months",
            }

            mollie_subscription_data = {
                "amount": format_mollie_amount(
                    subscription_data["amount"], subscription_data.get("currency", "EUR")
                ),
                "interval": interval_mapping.get(subscription_data.get("interval", "1 month"), "1 month"),
                "description": subscription_data.get(
                    "description", get_member_subscription_description(member)
                ),
                "webhookUrl": self.settings.get_subscription_webhook_url(),
                "metadata": {
                    "member_id": member.name,
                    "subscription_type": "membership_dues",
                    "reference_doctype": "Member",
                    "reference_docname": member.name,
                },
            }

            # Pass consumerAccount separately for mandate creation (not part of subscription data)
            mollie_subscription_data["consumerAccount"] = (
                member.iban.replace(" ", "") if member.iban else None
            )

            # Add start date if provided
            if subscription_data.get("start_date"):
                mollie_subscription_data["startDate"] = subscription_data["start_date"]

            # Create subscription via the consolidated Mollie service layer.
            # The service owns the Member update (mollie_customer_id,
            # mollie_subscription_id, subscription_status, next_payment_date)
            # via the owner_doctype/owner_name passed in customer_data.
            result = CompletePaymentService().create_customer_subscription(
                customer_data, mollie_subscription_data
            )

            frappe.logger().info(
                f"Created Mollie subscription {result['subscription_id']} for member {member.name}"
            )

            return {
                "status": "success",
                "customer_id": result["customer_id"],
                "subscription_id": result["subscription_id"],
                "subscription_status": result["subscription_status"],
                "next_payment_date": result.get("next_payment_date"),
                "message": _("Subscription created successfully"),
            }

        except Exception as e:
            frappe.log_error(
                f"Mollie subscription creation failed for {member.name}: {str(e)}",
                "Mollie Subscription Error",
            )
            return {
                "status": "error",
                "message": _("Subscription creation failed. Please try again or contact support."),
            }

    def get_subscription_status(self, customer_id, subscription_id):
        """
        Get current subscription status from Mollie

        Args:
            customer_id (str): Mollie customer ID
            subscription_id (str): Mollie subscription ID

        Returns:
            dict: Subscription status information
        """
        try:
            subscription = self.settings.get_subscription(customer_id, subscription_id)

            if subscription:
                return {
                    "status": "success",
                    "subscription": subscription,
                    "message": _("Subscription status retrieved successfully"),
                }
            else:
                return create_error_response(_("Could not retrieve subscription status"))

        except Exception as e:
            log_mollie_error(
                "Subscription Status Retrieval",
                e,
                {"customer_id": customer_id, "subscription_id": subscription_id},
            )
            return create_error_response(f"Error retrieving subscription status: {str(e)}")

    def cancel_subscription(self, member):
        """
        Cancel Mollie subscription for member

        CompletePaymentService owns the Member status update, so the passed-in
        `member` document object is stale after this call; reload() it if you
        need the new values.

        Args:
            member: Member document with subscription details

        Returns:
            dict: Cancellation result
        """
        try:
            customer_ids = split_mollie_customer_ids(getattr(member, "mollie_customer_id", None))
            subscription_id = getattr(member, "mollie_subscription_id", None)

            if not (customer_ids and subscription_id):
                return create_error_response(_("No active subscription found for this member"))

            # Cancel via the consolidated service. It performs the Mollie
            # cancel and owns the Member status update; it raises on failure,
            # so the surrounding except block is the error path. The owner is
            # passed explicitly so the service updates this Member directly
            # rather than reverse-resolving by the non-unique subscription id.
            # Its return value is the standard cancel result shape.
            #
            # The field may hold a comma-separated list (#3251, #2675): the subscription lives
            # under exactly one listed customer, so only the owner can succeed; first success wins.
            errors = []
            for customer_id in customer_ids:
                try:
                    return CompletePaymentService().cancel_subscription(
                        customer_id, subscription_id, owner_doctype="Member", owner_name=member.name
                    )
                except Exception as cancel_error:
                    errors.append(cancel_error)
            raise _first_real_error(errors)

        except Exception as e:
            log_mollie_error("Subscription Cancellation", e, {"member": member.name})
            return create_error_response(f"Error cancelling subscription: {str(e)}")

    def update_subscription(self, customer_id, subscription_id, update_data):
        """
        Update Mollie subscription with new data

        Args:
            customer_id: Mollie customer ID
            subscription_id: Mollie subscription ID
            update_data: Dictionary with update data (e.g., {"amount": {"value": "25.00", "currency": "EUR"}})

        Returns:
            dict: Status and result information
        """
        try:
            # Get Mollie client
            mollie_client = self.client

            # Get the customer
            customer = mollie_client.customers.get(customer_id)

            # Get the subscription
            subscription = customer.subscriptions.get(subscription_id)

            # Update the subscription
            updated_subscription = subscription.update(update_data)

            return {
                "status": "success",
                "message": _("Subscription updated successfully"),
                "subscription": {
                    "id": updated_subscription.id,
                    "status": updated_subscription.status,
                    "amount": updated_subscription.amount,
                    "next_payment_date": getattr(updated_subscription, "next_payment_date", None),
                },
            }

        except Exception as e:
            frappe.log_error(
                f"Error updating Mollie subscription {subscription_id}: {str(e)}",
                "Mollie Subscription Update",
            )
            return create_error_response(
                f"Error updating subscription: {str(e)}", {"not_found": is_payment_not_found(e)}
            )


class SEPAGateway(PaymentGateway):
    """Handler for SEPA Direct Debit"""

    def process_payment(self, donation, form_data):
        """Set up SEPA direct debit mandate"""
        refusal = _refuse_sales_invoice(donation)
        if refusal:
            return refusal

        iban = (form_data.get("donor_iban") or "").replace(" ", "").upper()

        if not iban:
            return create_error_response("IBAN is required for SEPA payments")

        # Validate IBAN format with comprehensive validation
        from verenigingen.utils.validation.iban_validator import validate_iban

        validation_result = validate_iban(iban)
        if not validation_result["valid"]:
            return create_error_response(validation_result["message"])

        # Server-side consent gate (#2423): before anything is written. _create_sepa_mandate
        # checks again, so a direct caller of it is held to the same rule.
        _consent_text, consent_refusal = check_member_consent(
            form_data.get("sepa_consent"), form_data.get("sepa_consent_text_hash")
        )
        if consent_refusal:
            return create_error_response(consent_refusal["error"])

        # Create or update SEPA mandate
        mandate = self._create_sepa_mandate(donation, iban, form_data)

        if mandate:
            # Update donation with SEPA details. Donation has no `payment_method`
            # field (the payment method lives on `mode_of_payment`, which the
            # donation flow already sets), so only the mandate link is persisted
            # here - the old db_set("payment_method", ...) wrote to a nonexistent
            # column and raised, aborting the otherwise-successful mandate flow.
            try:
                donation.db_set("sepa_mandate", mandate.name)
                result = {
                    "status": "mandate_created",
                    "mandate_id": mandate.name,
                    "collection_date": self._calculate_collection_date(donation),
                    "message": _("SEPA mandate created successfully"),
                }
            except Exception:
                # The mandate insert was committed (save_as_system_user), so a failure here
                # would leave an Active mandate no donation points at. Cancel it, then re-raise
                # so the caller reports the failure (#2423).
                self._cancel_orphan_mandate(mandate)
                raise
            return result
        else:
            return create_error_response("Failed to create SEPA mandate")

    def handle_webhook(self, payload):
        """SEPA doesn't use webhooks - batch processing"""
        return {"status": "not_applicable"}

    def get_payment_status(self, payment_id):
        """Check SEPA collection status"""
        # This would check with bank or SEPA processing system
        return {"status": "pending", "message": "SEPA collection pending"}

    def _validate_iban(self, iban):
        """Comprehensive IBAN validation with mod-97 checksum"""
        from verenigingen.utils.validation.iban_validator import validate_iban

        result = validate_iban(iban)
        return result["valid"]

    @staticmethod
    def _cancel_orphan_mandate(mandate):
        """Cancel a just-created mandate whose donation link failed; never masks the real error."""
        try:
            # Same committing path as the insert: a plain set_value is rolled back with a GET
            # request, leaving the orphan Active. Fields mirror cancel_active_mandates.
            orphan = frappe.get_doc("SEPA Mandate", mandate.name)
            orphan.flags[LIFECYCLE_WRITE_FLAG] = True  # system compensation, not a direct edit (#3699)
            orphan.status = "Cancelled"
            orphan.is_active = 0
            orphan.cancelled_date = frappe.utils.today()
            orphan.cancellation_reason = "Donation link failed after mandate creation (#2423)"
            save_as_system_user(
                orphan,
                "save",
                "public_donation_sepa_mandate",
                f"Cancel orphan SEPA mandate {mandate.name}: donation link failed",
            )
        except Exception as cancel_error:
            frappe.log_error(
                title="SEPA Gateway Error",
                message=f"Could not cancel orphan SEPA mandate {mandate.name}: {cancel_error}",
            )

    @staticmethod
    def _member_the_session_may_link(donation):
        """The donor's member, but only when this session is that member's user or staff (#2423).

        A donor is matched to a member by an UNVERIFIED e-mail, and linking a donation mandate to
        a member supersedes the member's Active donation mandate. Anyone else (a Guest typing a
        member's e-mail) therefore gets a member-less mandate for the donation only: it is not
        linked to the member and supersedes nothing. No refusal is shown, so the response is the
        same as for a non-member e-mail (maintainer ruling on #2423, 2026-11-25).
        """
        member = frappe.db.get_value("Donor", donation.donor, "member")
        if not member:
            return None
        if user_is_staff() or frappe.db.get_value("Member", member, "user") == frappe.session.user:
            return member
        return None

    def _create_sepa_mandate(self, donation, iban, form_data):
        """Create SEPA mandate record"""
        # Checked again here, not only in process_payment: any caller of this method is held to
        # the same consent, so a mandate is never built without it (#2423).
        consent_text, consent_refusal = check_member_consent(
            form_data.get("sepa_consent"), form_data.get("sepa_consent_text_hash")
        )
        if consent_refusal:
            return None
        try:
            # Get donor information
            donor = frappe.get_doc("Donor", donation.donor)

            # Validate and format IBAN
            from verenigingen.utils.validation.iban_validator import derive_bic_from_iban, validate_iban

            validation_result = validate_iban(iban)
            formatted_iban = validation_result.get("formatted", iban) if validation_result["valid"] else iban
            bic = derive_bic_from_iban(iban)

            # Create mandate. Field names must match the SEPA Mandate DocType:
            # the signature date field is `sign_date` (required) - NOT
            # `signature_date`. Setting the wrong name left sign_date empty and
            # the insert failed with a MandatoryError, so SEPA mandate creation
            # for donations never succeeded. The DocType also has no `customer`,
            # `mandate_reference`, `reference_doctype` or `reference_name` fields
            # (those were silently dropped); the donation->mandate link is stored
            # on the donation via `donation.db_set("sepa_mandate", mandate.name)`
            # in process_payment(). `mandate_id`/`scheme`/`status` are filled by
            # the controller/field defaults.
            mandate = frappe.new_doc("SEPA Mandate")
            mandate.update(
                {
                    "iban": formatted_iban,
                    "bic": bic,
                    "account_holder_name": form_data.get("donor_name", donor.donor_name),
                    "mandate_type": "RCUR" if donation.status == "Recurring" else "OOFF",
                    "status": "Active",
                    "sign_date": getdate(),
                }
            )

            # Stamp the verified consent (who/when/which text) and mark it server-verified,
            # which is what enforce_consent_provenance accepts from a non-staff donor.
            record_member_consent(mandate, consent_text)

            # Link the mandate to the donor's member (when the donor is a member)
            # so it appears in the member's mandate list and member-scoped
            # permission queries. SEPA Mandate is member-scoped (no donor field);
            # a donor with no linked member yields a member-less mandate, which is
            # acceptable. `member` is not a required field.
            linked_member = self._member_the_session_may_link(donation)
            if linked_member:
                mandate.member = linked_member

                # A member holds at most one Active mandate (#584). Without this the
                # insert below would be rejected for any member-donor who already has
                # a membership mandate, and the rejection would surface to the donor
                # as the generic "Failed to create SEPA mandate" -- a donation failing
                # for a reason nobody could read. Supersede first, and carry the old
                # purposes forward so paying by donation does not silently end the
                # member's membership collections.
                # Donations only: a member's membership mandate is a different
                # collection and must not be cancelled by donating (#584).
                return self._supersede_and_insert_mandate(donation, mandate, linked_member)

            return self._supersede_and_insert_mandate(donation, mandate)

        except NON_RESUMABLE_DB_ERRORS:
            # A deadlock/lock wait leaves no transaction to carry on in; returning None
            # would report "Failed to create SEPA mandate" over discarded state.
            raise
        except Exception as e:
            frappe.log_error(f"SEPA mandate creation failed: {str(e)}", "SEPA Gateway Error")
            return None

    def _supersede_and_insert_mandate(self, donation, mandate, member=None):
        """Cancel the member's Active donation mandate and insert its replacement, or neither.

        Without a member there is nothing to supersede; the insert still needs the savepoint.

        Cancel-first is deliberate (#584); the savepoint is what makes the pair atomic (#3252):
        a failed insert raises before save_as_system_user commits, so rolling back to the
        savepoint restores the cancelled mandate instead of leaving the member with none.

        A lock error is rolled back too (#4699): a 1205 undoes only its own statement, e.g. the
        mandate's audit row, and the callers of process_payment answer a dict, so the request
        commits what is left. After a 1213 the savepoint is gone, which rollback_to_savepoint accepts.
        """
        save_point = safe_savepoint_name("sepa_donation_mandate", donation.name)
        frappe.db.savepoint(save_point)
        try:
            if member:
                superseded = cancel_active_mandates(
                    member,
                    f"Replaced by a donation mandate for donation {donation.name}",
                    purposes=["used_for_donations"],
                )
                carry_forward_purposes(mandate, superseded["purposes"])
                mandate.used_for_donations = 1
            return self._insert_donation_mandate(donation, mandate)
        except Exception:
            rollback_to_savepoint(save_point)
            raise

    def _insert_donation_mandate(self, donation, mandate):
        """Insert the mandate as the configured system user.

        A guest or plain donor holds no create permission on SEPA Mandate, and
        secure_document_operation refuses them outright (#2423). The consent verified by the caller
        is what authorises the write; enforce_consent_provenance re-checks it on insert.
        """
        save_as_system_user(
            mandate,
            "insert",
            "public_donation_sepa_mandate",
            f"Create SEPA mandate for donation {donation.name} with the donor's verified consent",
        )
        return mandate

    def _calculate_collection_date(self, donation):
        """Calculate SEPA collection date (usually T+2 for first collection)"""
        return frappe.utils.add_to_date(getdate(), days=2)


class PontoGateway(PaymentGateway):
    """
    Handler for Ponto payment requests (betaalverzoek).

    Creates a Ponto Payment Link that customers can use to authorize
    a bank-to-bank payment from their account to the organization's account.
    """

    def process_payment(self, donation, form_data):
        """
        Create Ponto payment link for the donation.

        Returns a redirect URL where the customer can authorize the payment
        at their own bank.
        """
        refusal = _refuse_sales_invoice(donation)
        if refusal:
            return refusal

        settings = frappe.get_single("Verenigingen Settings")
        payments_settings = get_payments_settings()

        # Get creditor details
        creditor_name = getattr(payments_settings, "company_account_holder", None) or frappe.get_value(
            "Company", settings.company, "company_name"
        )
        creditor_iban = getattr(payments_settings, "company_iban", "")

        if not creditor_iban:
            return {
                "status": "error",
                "message": _("Company IBAN not configured for Ponto payments"),
            }

        # Build description
        description = f"Donation {donation.name}"
        if form_data.get("donor_name"):
            description = f"Donation from {form_data.get('donor_name')}"

        try:
            # Create Ponto Payment Link document
            payment_link = frappe.new_doc("Ponto Payment Link")
            payment_link.amount = donation.amount
            payment_link.currency = "EUR"
            payment_link.creditor_name = creditor_name
            payment_link.creditor_iban = creditor_iban
            payment_link.description = description
            payment_link.reference_doctype = "Donation"
            payment_link.reference_name = donation.name
            payment_link.payment_type = "One-Time"

            # === System User Context for Public Donation Flow ===
            # WHY allow_system_user=True is required here:
            #
            # 1. CONTEXT: Public donation page (allow_guest=True) runs as Guest user
            #    who has no document creation permissions.
            #
            # 2. SECURITY MODEL:
            #    - Donation has ALREADY been validated and created via secure_document_operation
            #    - Ponto Payment Link is an internal tracking document, not user-facing data
            #    - Payment Link creation is gated by donation existence (can't create orphaned links)
            #    - All input (amount, creditor, description) comes from validated donation/settings
            #
            # 3. AUDIT TRAIL (automatic via secure_document_operation):
            #    - Original user (Guest) is logged in audit_entry
            #    - System user fallback is explicitly recorded with justification
            #    - Full context preserved in SecureOperationResult.audit_trail
            #
            # 4. ALTERNATIVE APPROACHES REJECTED:
            #    - Dedicated "Ponto Payment Processor" role: Over-engineering for single use case
            #    - Anonymous API endpoint: Would bypass all permission checks entirely
            #    - Deferred background job: Would break redirect flow timing
            #
            # See: secure_document_operation() in utils/secure_operations.py for audit implementation
            insert_result = secure_document_operation(
                operation="insert",
                doc=payment_link,
                justification=f"Create Ponto payment link for donation {donation.name}",
                required_permissions=[],  # Guest has no permissions - system fallback expected
                allow_system_user=True,  # Audited system user fallback for public donation flow
            )

            if not insert_result.success:
                frappe.log_error(
                    title=f"Ponto Gateway - Insert Error: {donation.name}",
                    message=f"Failed to create Ponto payment link: {'; '.join(insert_result.errors)}",
                )
                return {
                    "status": "error",
                    "message": _("Failed to create payment link"),
                }

            # Submit triggers Ponto API call
            payment_link.submit()

            # Update donation with payment link reference
            donation.db_set("payment_id", payment_link.name)

            return {
                "status": "redirect_required",
                "payment_url": payment_link.redirect_link,
                "payment_id": payment_link.name,
                "ponto_request_id": payment_link.ponto_request_id,
                "message": _("Redirecting to your bank for payment authorization..."),
            }

        except Exception as e:
            # PontoCreateError is the controller's refusal AFTER it wrote its own row, which
            # names the link (#2114); a second row only duplicated it. Every other failure
            # (a TimestampMismatchError at submit, the donation write-back, ...) was never
            # logged by anyone, whatever its class.
            from verenigingen.verenigingen_payments.doctype.ponto_payment_link.ponto_payment_link import (
                PontoCreateError,
            )

            if not isinstance(e, PontoCreateError):
                frappe.log_error(
                    title=f"Ponto payment link creation failed: {donation.name}",
                    message=frappe.get_traceback(),
                )
            return {
                "status": "error",
                "message": _("Failed to create Ponto payment link: {0}").format(str(e)),
            }

    def handle_webhook(self, payload):
        """
        Handle Ponto webhook for payment status updates.

        Ponto webhooks are handled separately via the betaalverzoek_callback endpoint.
        """
        # Ponto webhooks are handled by the Ponto Payment Link controller
        return {"status": "delegated", "message": "Handled by Ponto Payment Link controller"}

    def get_payment_status(self, payment_id):
        """Get payment status from Ponto Payment Link document."""
        try:
            payment_link = frappe.get_doc("Ponto Payment Link", payment_id)

            # Map Ponto statuses to standard statuses
            status_mapping = {
                "Draft": "pending",
                "Pending Authorization": "pending",
                "Authorized": "pending",
                "Executed": "paid",
                "Rejected": "failed",
                "Cancelled": "cancelled",
                "Expired": "expired",
                "Failed": "failed",
            }

            return {
                "status": status_mapping.get(payment_link.status, "unknown"),
                "ponto_status": payment_link.status,
                "redirect_link": payment_link.redirect_link,
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}


class CashGateway(PaymentGateway):
    """Handler for cash payments"""

    def process_payment(self, donation, form_data):
        """Handle cash payment registration"""
        settings = frappe.get_single("Verenigingen Settings")

        return {
            "status": "cash_pending",
            "reference": f"CASH-{donation.name}",
            "instructions": _("Please bring cash to our office or pay at events"),
            "contact_email": getattr(settings, "member_contact_email", ""),
            "office_hours": _("Monday-Friday 9:00-17:00"),
        }

    def handle_webhook(self, payload):
        """Cash payments don't have webhooks"""
        return {"status": "not_applicable"}

    def get_payment_status(self, payment_id):
        """Cash payments are manually verified"""
        return {"status": "pending", "message": "Manual verification required"}


class INGCheckoutGateway(PaymentGateway):
    """Pay.nl (iDEAL) via ING Checkout, exposed through PaymentHook."""

    def process_payment(self, ref_doc, form_data):
        from verenigingen.verenigingen_payments.ing_checkout.api.payment import create_ideal_order

        amount = form_data.get("amount") or getattr(ref_doc, "amount", None)
        result = create_ideal_order(
            reference_doctype=ref_doc.doctype,
            reference_name=ref_doc.name,
            amount=amount,
            description=form_data.get("description_override"),
        )
        if not result.get("success"):
            return {"status": "error", "message": result.get("message") or "Payment could not be started"}
        # Normalize to the shared "redirect_required" shape (PaymentHook._normalize_gateway_response
        # emits data.url from payment_url).
        return {
            "status": "redirect_required",
            "payment_url": result.get("redirect_url"),
            "payment_id": result.get("transaction_id"),
        }

    def handle_webhook(self, payload):
        # ING owns its webhook route (ing_checkout/api/webhook.py); not used here.
        return {"status": "not_applicable"}

    def get_payment_status(self, payment_id):
        return {"status": "delegated"}


class PaymentGatewayFactory:
    """Factory class to get appropriate payment gateway"""

    _gateways = {
        "Bank Transfer": BankTransferGateway,
        "Mollie": MollieGateway,
        "Ponto": PontoGateway,
        "SEPA Direct Debit": SEPAGateway,
        "Cash": CashGateway,
        "ING Checkout": INGCheckoutGateway,
    }

    @classmethod
    def get_gateway(cls, payment_method, gateway_name="Default"):
        """
        Get payment gateway instance for given method

        Args:
            payment_method (str): Payment method name
            gateway_name (str): Gateway configuration name (for Mollie)

        Returns:
            PaymentGateway: Configured gateway instance
        """
        gateway_class = cls._gateways.get(payment_method)
        if gateway_class:
            # For Mollie, pass the gateway_name parameter
            if payment_method == "Mollie":
                return gateway_class(gateway_name)
            else:
                return gateway_class()
        else:
            raise ValueError(f"Unsupported payment method: {payment_method}")

    @classmethod
    def get_supported_methods(cls):
        """Get list of supported payment methods"""
        return list(cls._gateways.keys())


def member_has_active_mollie_subscription(subscription_id, subscription_status):
    """True when a member already holds a live Mollie subscription.

    Member.subscription_status is a Select whose options, and the value stored from
    Mollie's own status, are lowercase ("active", "pending", ...). Three guards compared
    it to "Active", so none could ever fire (#4010); they all go through here now.
    """
    return bool(subscription_id) and subscription_status == "active"


def _activate_subscription_after_first_payment(gateway, member_name, member_customer, payment_id):
    """
    Activate subscription after first payment establishes a mandate

    Args:
        gateway: MollieGateway instance
        member_name (str): Member document name
        member_customer (str): Customer name linked to member
        payment_id (str): Mollie payment ID that was just completed

    Returns:
        dict: Subscription activation result
    """
    try:
        # Get member and check if subscription is needed
        member = frappe.get_doc("Member", member_name)

        # Skip if member already has an active subscription
        if member_has_active_mollie_subscription(member.mollie_subscription_id, member.subscription_status):
            return {"status": "skipped", "reason": "Member already has active subscription"}

        # Find any Membership Dues Schedule for this member to determine subscription details
        dues_schedules = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member_name, "status": "Active", "auto_generate": 1},
            fields=["name", "dues_rate", "billing_frequency", "next_invoice_date"],
            order_by="creation desc",
            limit=1,
        )

        if not dues_schedules:
            return {"status": "skipped", "reason": "No active dues schedule found for subscription"}

        dues_schedule = dues_schedules[0]

        # Convert billing frequency to Mollie interval format using consolidated utility
        interval = convert_frequency_to_mollie_interval(dues_schedule["billing_frequency"])

        # Create subscription data
        subscription_data = {
            "amount": dues_schedule["dues_rate"],
            "currency": "EUR",
            "interval": interval,
            "description": f"Membership dues for {member.first_name} {member.last_name}",
            "startDate": dues_schedule.get("next_invoice_date")
            or frappe.utils.add_months(frappe.utils.today(), 1),
        }

        # Attempt to create subscription now that mandate is established
        result = gateway.create_subscription(member, subscription_data)

        if result["status"] == "success":
            frappe.logger().info(
                f"Successfully activated subscription {result['subscription_id']} for member {member_name}"
            )

            # The subscription fields (mollie_subscription_id, subscription_status,
            # next_payment_date) are written onto the member by
            # CompletePaymentService - the gateway no longer does its own db_sets.

            return {
                "status": "success",
                "subscription_id": result["subscription_id"],
                "customer_id": result.get("customer_id"),
                "next_payment": subscription_data["startDate"],
            }
        else:
            return {
                "status": "failed",
                "reason": result.get("message", "Unknown error creating subscription"),
            }

    except Exception as e:
        frappe.log_error(
            f"Error activating subscription for member {member_name}: {str(e)}",
            "Mollie Subscription Activation",
        )
        return create_error_response(str(e))


def retry_failed_subscription_activations():
    """
    Retry subscription activation for members who completed first payments
    but don't have active subscriptions yet

    This can be called from a scheduled job or manually to recover from
    failed subscription creations after successful payments

    Returns:
        dict: Summary of retry results
    """
    try:
        # Find members with completed Mollie payments but no active subscriptions
        # Look for Payment Entries with Mollie mode_of_payment in the last 30 days
        recent_payments = frappe.get_all(
            "Payment Entry",
            filters={
                "mode_of_payment": "Mollie",
                "docstatus": 1,
                "posting_date": [">=", frappe.utils.add_days(frappe.utils.today(), -30)],
            },
            fields=["party", "reference_no", "posting_date"],
            order_by="posting_date desc",
        )

        retry_results = {
            "total_payments_checked": len(recent_payments),
            "members_without_subscriptions": 0,
            "retry_attempts": 0,
            "successful_activations": 0,
            "failed_retries": 0,
            "details": [],
        }

        gateway = PaymentGatewayFactory.get_gateway("Mollie", "Default")

        for payment_info in recent_payments:
            customer_name = payment_info["party"]
            payment_id = payment_info["reference_no"]

            # Find member for this customer using consolidated utility
            members = get_members_by_customer(
                customer_name, fields=["name", "mollie_subscription_id", "subscription_status"]
            )

            if not members:
                continue

            member = members[0]

            # Skip if member already has active subscription
            if member_has_active_mollie_subscription(
                member["mollie_subscription_id"], member["subscription_status"]
            ):
                continue

            retry_results["members_without_subscriptions"] += 1

            # Check if this was a first payment by querying Mollie
            try:
                mollie_payment = gateway.client.payments.get(payment_id)
                if mollie_payment.sequence_type != "first":
                    continue

                # Only retry if the payment was actually completed
                if not mollie_payment.is_paid():
                    continue

                retry_results["retry_attempts"] += 1

                # Attempt subscription activation
                activation_result = _activate_subscription_after_first_payment(
                    gateway, member["name"], customer_name, payment_id
                )

                if activation_result["status"] == "success":
                    retry_results["successful_activations"] += 1
                    retry_results["details"].append(
                        {
                            "member": member["name"],
                            "customer": customer_name,
                            "payment_id": payment_id,
                            "result": "success",
                            "subscription_id": activation_result.get("subscription_id"),
                        }
                    )
                    frappe.logger().info(
                        f"Successfully activated subscription for member {member['name']} on retry"
                    )
                else:
                    retry_results["failed_retries"] += 1
                    retry_results["details"].append(
                        {
                            "member": member["name"],
                            "customer": customer_name,
                            "payment_id": payment_id,
                            "result": "failed",
                            "reason": activation_result.get(
                                "reason", activation_result.get("message", "Unknown error")
                            ),
                        }
                    )

            except Exception as e:
                retry_results["failed_retries"] += 1
                retry_results["details"].append(
                    {
                        "member": member["name"],
                        "customer": customer_name,
                        "payment_id": payment_id,
                        "result": "error",
                        "reason": str(e),
                    }
                )
                frappe.log_error(
                    f"Error during subscription retry for member {member['name']}: {str(e)}",
                    "Mollie Subscription Retry Error",
                )

        frappe.logger().info(
            f"Subscription retry completed: {retry_results['successful_activations']} successful, {retry_results['failed_retries']} failed"
        )
        return retry_results

    except Exception as e:
        frappe.log_error(
            f"Error in subscription retry process: {str(e)}", "Mollie Subscription Retry Process"
        )
        return {"error": str(e)}


def _payment_anchor_date(payment):
    """The date a subscription's start date is computed from, fixed per payment.

    Must not be "today": see the startDate comment in
    _activate_direct_subscription_after_first_payment. Returns None -- meaning
    "no anchor, fall back to the clock" -- only when the payment carries no
    timestamp at all, which is the pre-existing behaviour and no worse than it.

    A timestamp that is present but unparseable is NOT caught here. Mollie
    always sends ISO 8601, so that would be a real anomaly, and the caller
    already turns it into a logged, classified activation failure. Swallowing it
    into a silent clock fallback would reintroduce exactly the
    non-determinism this function exists to remove.
    """
    stamp = getattr(payment, "paid_at", None) or getattr(payment, "created_at", None)
    if not stamp:
        return None
    return frappe.utils.getdate(stamp)


# Mollie subscription statuses from which no further charge can ever come
# (mollie.api.objects.Subscription defines active / pending / canceled /
# suspended / completed). The two exclusions are deliberate and both matter:
#
#   `suspended` -- Mollie suspends on an invalid mandate and resumes when a new
#       one arrives, so it can still charge.
#   `pending`   -- "waiting for a valid mandate", which is the NORMAL state of a
#       subscription just created against a first payment. That is exactly when
#       these helpers fire, so treating it as terminal would duplicate on the
#       happy path, not on an edge case.
#
# Adding either to this set double-bills the donor.
_TERMINAL_SUBSCRIPTION_STATUSES = frozenset({"canceled", "completed"})


def _find_subscription_for_payment(customer, payment_id, log_category):
    """Return the LIVE subscription this payment already created at Mollie, if any.

    The durable half of the duplicate guard. Every subscription these helpers
    create carries ``metadata.payment_id``; unlike an idempotency key (cached by
    Mollie for one hour, against a webhook retry ladder that runs twenty-six)
    that fingerprint never expires.

    A terminal subscription is not a match. Mollie's list endpoint returns
    canceled subscriptions alongside live ones (measured read-only against the
    test account: all five subscriptions on ``cst_9yahc9xjkb`` are ``canceled``
    and every one is listed). Adopting a canceled subscription would write its id
    to ``Donation.mollie_subscription_id`` and report success, leaving the
    donation recorded as subscribed against something Mollie will never charge --
    silently, with no retry left to repair it.

    Returns None when nothing matches, and also when the lookup itself fails --
    a listing error must not stop a first-time donor subscribing. The
    idempotency key still covers the common, fast retry in that case.

    Args:
        customer: Mollie customer object
        payment_id: the payment whose fingerprint to match
        log_category: Error Log category for a listing failure. Passed in rather
            than hardcoded so the failure is grepable under the category the
            calling helper uses for everything else.
    """
    try:
        # Filtered client-side because it cannot be filtered server-side: Mollie
        # rejects a `status` query parameter on this endpoint outright
        # (measured: 'Non-existent query parameter "status"').
        for subscription in customer.subscriptions.list():
            metadata = getattr(subscription, "metadata", None) or {}
            if not isinstance(metadata, dict) or metadata.get("payment_id") != payment_id:
                continue
            status = getattr(subscription, "status", None)
            if status in _TERMINAL_SUBSCRIPTION_STATUSES:
                frappe.logger().info(
                    f"Mollie subscription {getattr(subscription, 'id', '?')} matches payment "
                    f"{payment_id} but is {status}; it will never charge again, so it is not adopted"
                )
                continue
            return subscription
    except Exception as e:
        frappe.log_error(
            f"Could not list existing subscriptions for payment {payment_id} "
            f"while checking for a duplicate: {e}",
            log_category,
        )
    return None


def _permanent_refusal_reason(error):
    """Name a Mollie refusal a webhook redelivery cannot get past, else None.

    A Mollie 400 says the request as sent is unacceptable. Every redelivery in
    the retry ladder sends the identical request, so it is refused identically
    -- ten attempts over twenty-six hours buying nothing but Error Log noise.
    Without a name here the reason is absent from the error dict, and
    ``_activate_donation_subscription``'s permanent-reason list treats an
    unrecognised reason as retryable.

    The 400 this path exists to survive is a reused Idempotency-Key whose
    payload changed -- see ``_get_or_create_subscription``, and the design note
    at docs/superpowers/specs/2026-08-15-recurring-donation-charges-design.md.
    It is named apart from any other 400 because only a keyed request carries
    the key back on the error: the SDK copies it from the failing request
    (``ResponseError.factory(result, idempotency_key)``), and a GET sends none.
    Neither name changes the classification -- both are permanent -- so a 400
    from somewhere else is still handled correctly, just under the other name.
    """
    from mollie.api.error import BadRequestError

    if not isinstance(error, BadRequestError):
        return None
    return IDEMPOTENCY_KEY_CONFLICT if getattr(error, "idempotency_key", "") else MOLLIE_BAD_REQUEST


def _get_or_create_subscription(customer, payment_id, subscription_data, *, key_prefix, log_category):
    """Adopt the live subscription this payment already has at Mollie, or create it.

    DURABLE duplicate guard, checked before creating anything.

    The idempotency key is only a fast path: Mollie caches keys for ONE HOUR
    ("Keys older than 1 hour will be removed from our cache"), while its webhook
    retry ladder runs TWENTY-SIX hours over 10 attempts (T+0, 1m, 3m, 7m, 15m,
    31m, 1h, 2h, 4h, 26h). Attempts 8-10 therefore arrive with no idempotency
    protection at all -- and those are precisely the attempts a prolonged failure
    reaches. If Mollie committed the subscription but we never recorded it (lost
    response, then a failing local write), a late retry would create a second one
    and charge the donor every period, forever.

    The subscriptions we create carry ``metadata.payment_id``, which never
    expires, so ask Mollie what already exists for this payment instead of
    trusting a cache with a TTL.

    Args:
        customer: Mollie customer object
        payment_id: the payment being activated
        subscription_data: the payload to create, if nothing exists yet
        key_prefix: idempotency-key namespace for the calling helper
        log_category: Error Log category for the calling helper

    ``key_prefix`` and ``log_category`` are keyword-only on purpose. They are
    both bare strings, so transposing them positionally would be silent: the
    idempotency key would become ``"Mollie Direct Subscription Creation-tr_x"``
    and the Error Log category ``"donsub"``, and nothing would raise.

    Returns:
        The Mollie subscription object, whether adopted or created.
    """
    existing = _find_subscription_for_payment(customer, payment_id, log_category)
    if existing is not None:
        # NOT a create. Logged distinctly so an incident reader is not told a
        # subscription was created when one was merely found. `key_prefix` names
        # which activation helper ran -- both route through here, so without it
        # the two paths are indistinguishable in an incident.
        frappe.logger().info(
            f"[{key_prefix}] Adopted the Mollie subscription {existing.id} that payment "
            f"{payment_id} already had; nothing was created"
        )
        return existing

    # Same key + identical payload returns the original subscription and creates
    # only one; different keys create two (measured against Mollie).
    subscription = customer.subscriptions.create(
        data=subscription_data, idempotency_key=f"{key_prefix}-{payment_id}"
    )
    frappe.logger().info(
        f"[{key_prefix}] Created Mollie subscription {subscription.id} for payment {payment_id}"
    )
    return subscription


def _activate_direct_subscription_after_first_payment(gateway, payment):
    """
    Create Mollie subscription directly from payment metadata (no donation agreement needed)

    Args:
        gateway: MollieGateway instance
        payment: Mollie payment object from first payment

    Returns:
        dict: Subscription creation result
    """
    try:
        # Check if this payment has subscription setup metadata
        if payment.metadata.get("subscription_setup") != "true":
            return {"status": "skipped", "reason": "Payment not marked for subscription setup"}

        # Get subscription details from payment metadata
        subscription_interval = payment.metadata.get("subscription_interval")
        subscription_amount = payment.metadata.get("subscription_amount")
        subscription_currency = payment.metadata.get("subscription_currency", "EUR")
        donation_id = payment.metadata.get("donation_id")

        if not (subscription_interval and subscription_amount):
            return create_error_response(
                "Missing subscription details in payment metadata", {"reason": MISSING_SUBSCRIPTION_DETAILS}
            )

        # Named here rather than left to Mollie's 422, which arrives inside the broad
        # except below and reads as a generic API failure. The log_error is not
        # decoration: create_error_response only builds a dict, and the returned dict
        # goes into a webhook response nobody stores -- without this the failure would
        # be quieter after this guard than it was before it.
        if not is_valid_mollie_interval(subscription_interval):
            message = (
                f"Mollie will not accept subscription interval '{subscription_interval}' "
                f"(payment {payment.id}); an annual subscription must be '12 months'"
            )
            frappe.log_error(message, "Mollie Direct Subscription Creation")
            return create_error_response(
                message, {"reason": INVALID_INTERVAL, "interval": subscription_interval}
            )

        # Get customer ID from payment
        customer_id = payment.customer_id
        if not customer_id:
            return create_error_response("No customer ID found in payment", {"reason": MISSING_CUSTOMER_ID})

        mollie_settings = frappe.get_single("Mollie Settings")

        # Create subscription data
        subscription_data = {
            "amount": {"currency": subscription_currency, "value": subscription_amount},
            "interval": subscription_interval,  # Use original format from metadata
            "description": f"Recurring donation {donation_id}" if donation_id else "Recurring donation",
            # Without this Mollie charges the donor every period and announces it
            # to nobody -- issue #345. Deliberately get_webhook_url(), the
            # guest-reachable payment webhook (get_subscription_webhook_url() now
            # resolves to the same endpoint, #1771).
            "webhookUrl": mollie_settings.get_webhook_url(),
            "metadata": {
                "payment_id": payment.id,
                "donation_id": donation_id,
                "created_from": "direct_subscription",
                "original_amount": subscription_amount,
                "original_interval": subscription_interval,
            },
        }

        # For quarterly/yearly subscriptions, calculate optimal start date.
        #
        # Anchored to the PAYMENT, not to the clock. Mollie rejects a reused
        # idempotency key whose parameters differ ("400 Bad Request", documented),
        # so every attempt for one payment must build a byte-identical payload.
        # A clock-derived start date does not: two webhook deliveries straddling
        # the day that `anchor + 2 months` crosses a configured payment month would
        # send different startDates, and Mollie would 400 the retry instead of
        # replaying it -- turning the guard below into its opposite.
        if subscription_interval in ["3 months", "6 months", "12 months"]:
            calculated_start = mollie_settings.get_next_payment_date_for_scheduled_months(
                min_months_ahead=2, anchor=_payment_anchor_date(payment)
            )
            if calculated_start:
                subscription_data["startDate"] = calculated_start
                frappe.logger().info(
                    f"Auto-calculated subscription start date: {calculated_start} "
                    f"(interval: {subscription_interval}, configured months: {mollie_settings.quarterly_yearly_payment_months})"
                )

        customer = gateway.client.customers.get(customer_id)
        subscription = _get_or_create_subscription(
            customer,
            payment.id,
            subscription_data,
            key_prefix="donsub",
            log_category="Mollie Direct Subscription Creation",
        )

        # Update donation with subscription ID if donation exists
        if donation_id:
            try:
                donation = frappe.get_doc("Donation", donation_id)
                donation.db_set("mollie_subscription_id", subscription.id)
            except:
                pass  # Don't fail subscription creation if donation update fails

        return {
            "status": "success",
            "subscription_id": subscription.id,
            "customer_id": customer_id,
            "donation_id": donation_id,
            "interval": subscription_interval,
            "amount": subscription_amount,
        }

    except Exception as e:
        frappe.log_error(
            f"Error creating direct subscription after first payment: {str(e)}",
            "Mollie Direct Subscription Creation",
        )
        reason = _permanent_refusal_reason(e)
        return create_error_response(str(e), {"reason": reason} if reason else None)


def _activate_donation_subscription_after_first_payment(gateway, payment):
    """
    Create Mollie subscription for recurring donation after first payment establishes mandate

    Args:
        gateway: MollieGateway instance
        payment: Mollie payment object from first payment

    Returns:
        dict: Subscription creation result
    """
    try:
        # Get donation from payment metadata
        donation_id = (payment.metadata or {}).get("donation_id")
        if not donation_id:
            return {"status": "skipped", "reason": "No donation ID in payment metadata"}

        # The recurring-subscription configuration lives on the Donation itself
        # (amount / recurring_frequency / mollie_* fields); the optional
        # Periodic Donation Agreement is an ANBI tax construct, not where the
        # Mollie subscription is sourced or stored.
        donation = frappe.get_doc("Donation", donation_id)

        # Get customer ID from the payment (fall back to the donation's Mollie customer)
        customer_id = payment.customer_id or donation.get("mollie_customer_id")
        if not customer_id:
            return create_error_response("No customer ID found in payment", {"reason": MISSING_CUSTOMER_ID})

        # Interval: prefer the Mollie-formatted interval the checkout flow stored in
        # metadata; otherwise derive it from the donation's recurring frequency.
        interval = (payment.metadata or {}).get(
            "subscription_interval"
        ) or convert_frequency_to_mollie_interval(donation.get("recurring_frequency"))

        # The metadata branch is unvalidated input (it comes from the checkout form);
        # the converter branch cannot produce an invalid value. Logged for the same
        # reason as the direct-subscription guard above: the returned dict alone would
        # be quieter than the 422 it replaces.
        if not is_valid_mollie_interval(interval):
            message = (
                f"Mollie will not accept subscription interval '{interval}' for donation "
                f"{donation_id}; an annual subscription must be '12 months'"
            )
            frappe.log_error(message, "Mollie Donation Subscription Creation")
            return create_error_response(message, {"reason": INVALID_INTERVAL, "interval": interval})

        mollie_settings = frappe.get_single("Mollie Settings")

        subscription_data = {
            "amount": format_mollie_amount(donation.amount),
            "interval": interval,
            "description": f"Recurring donation - {donation.donation_purpose_type}",
            # The guest-reachable payment webhook, for the reasons spelled out in
            # _activate_direct_subscription_after_first_payment above (#345/#343).
            "webhookUrl": mollie_settings.get_webhook_url(),
            "metadata": {
                "donation_id": donation_id,
                "donor_id": donation.donor,
                "purpose": donation.donation_purpose_type,
                # Marks which helper built this subscription, so it can be told
                # apart in the Mollie account from the direct path's
                # `created_from: "direct_subscription"`.
                "created_from": "donation_agreement",
                # The fingerprint the durable guard matches on. Unlike an
                # idempotency key it never expires.
                "payment_id": payment.id,
            },
        }

        customer = gateway.client.customers.get(customer_id)
        subscription = _get_or_create_subscription(
            customer,
            payment.id,
            subscription_data,
            key_prefix="donagr",
            log_category="Mollie Donation Subscription Creation",
        )

        # Persist the subscription id on the donation (the doctype that owns the field)
        donation.db_set("mollie_subscription_id", subscription.id)

        # Deliberately does not say "created": _get_or_create_subscription may have
        # adopted one, and it logs which of the two happened.
        frappe.logger().info(f"Donation {donation.name} is subscribed as {subscription.id}")

        return {
            "status": "success",
            "subscription_id": subscription.id,
            "customer_id": customer_id,
            "donation_id": donation.name,
        }

    except Exception as e:
        frappe.log_error(
            f"Error creating donation subscription after first payment: {str(e)}",
            "Mollie Donation Subscription Creation",
        )
        reason = _permanent_refusal_reason(e)
        return create_error_response(str(e), {"reason": reason} if reason else None)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def manual_subscription_retry():
    """
    Manual trigger for subscription activation retry
    Requires appropriate permissions
    """
    return retry_failed_subscription_activations()


# Webhook endpoints
def _create_webhook_processing_log(
    webhook_id, webhook_type, status, payload, processing_result=None, error_details=None
):
    """
    Create a webhook processing log entry for audit trail

    Args:
        webhook_id: Mollie webhook ID (payment ID, subscription ID, etc.)
        webhook_type: Type of webhook (payment, subscription, etc.)
        status: Processing status (success, error, ignored)
        payload: Raw webhook payload for debugging
        processing_result: Success result details
        error_details: Error details if status is 'error'
    """
    try:
        import hashlib
        import json

        # Generate unique hash for deduplication
        payload_str = str(payload) if payload else ""
        webhook_hash = hashlib.sha256(
            f"{webhook_id}_{payload_str}_{frappe.utils.now_datetime()}".encode()
        ).hexdigest()

        log_entry = frappe.new_doc("Webhook Processing Log")
        # Safe payload serialization
        safe_payload = None
        if payload:
            try:
                if isinstance(payload, bytes):
                    safe_payload = payload.decode("utf-8", errors="replace")
                elif isinstance(payload, str):
                    safe_payload = payload
                else:
                    safe_payload = json.dumps(payload, indent=2, default=str)
            except Exception as e:
                safe_payload = f"<Serialization failed: {str(e)}>"

        log_entry.update(
            {
                "webhook_id": webhook_id or "unknown",
                "webhook_type": webhook_type,
                "webhook_hash": webhook_hash,
                "processed_at": frappe.utils.now_datetime(),
                "status": status,
                "processing_result": (
                    json.dumps(processing_result, default=str) if processing_result else None
                ),
                "error_details": error_details,
                "raw_payload": safe_payload,
            }
        )

        print(f"🗃️ Creating webhook processing log: {webhook_id} - {status}")

        # Use secure document operation instead of permission bypass
        result = secure_document_operation(
            operation="insert",
            doc=log_entry,
            justification="System webhook processing log creation for audit trail",
            required_permissions=["Webhook Processing Log:create"],
        )

        if result.success:
            print(f"✅ Webhook processing log created: {log_entry.name}")
        else:
            print(f"❌ Failed to create webhook log: {'; '.join(result.errors)}")

    except Exception as e:
        print(f"❌ Failed to create webhook processing log: {str(e)}")
        frappe.log_error(f"Webhook logging failed: {str(e)}", "Webhook Log Creation Error")


@frappe.whitelist(allow_guest=True)
@public_api
def mollie_webhook():
    """
    Simplified Mollie webhook handler for existing donations

    Redirects to the robust service-based handler for proper PE creation
    """
    frappe.logger().info("🔄 Main Mollie webhook redirecting to service handler")

    # The robust service-based handler lives in mollie.api.webhooks; the old
    # mollie.api.payment_webhook copy was archived/removed, so importing it from
    # there raised ImportError on every guest webhook call (this endpoint is
    # @frappe.whitelist(allow_guest=True)). Import from the module that actually
    # defines the function.
    from verenigingen.verenigingen_payments.mollie.api.webhooks import handle_mollie_payment_webhook

    return handle_mollie_payment_webhook()


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def mollie_subscription_webhook():
    """
    Handle Mollie subscription webhook notifications with security verification.

    Processes subscription payments by:
    1. Verifying webhook signature for security
    2. Finding the member with the subscription
    3. Processing any new payments (creating Payment Entry for unpaid invoices)
    4. Updating member subscription status
    """
    try:
        parsed, error_response = _authenticate_and_parse_subscription_payload()
        if error_response:
            return error_response

        subscription_id = parsed["subscription_id"]
        payment_id = parsed["payment_id"]

        member_name, customer_name, customer_id = _find_member_for_subscription(subscription_id, payment_id)
        if not member_name:
            return {"status": "ignored", "reason": "No member found for subscription"}

        result = {
            "status": "processed",
            "member": member_name,
            "subscription_id": subscription_id,
            "actions": [],
        }

        gateway = PaymentGatewayFactory.get_gateway("Mollie", "Default")

        # Process payment if this webhook includes a payment
        if payment_id:
            try:
                payment_result = _process_subscription_payment(
                    gateway, member_name, customer_name, payment_id, subscription_id
                )
                result["payment_processed"] = payment_result
                result["actions"].append("payment_processed")
                frappe.logger().info(f"Processed subscription payment {payment_id} for member {member_name}")
            except Exception as e:
                frappe.log_error(
                    title="Mollie Subscription Payment Processing",
                    message=f"Failed to process subscription payment {payment_id} "
                    f"for member {member_name}: {str(e)}",
                )
                result["payment_error"] = str(e)

        _update_subscription_status(gateway, customer_id, subscription_id, member_name, result)

        return result

    except Exception as e:
        frappe.log_error(
            title="Mollie Subscription Webhook", message=f"Mollie subscription webhook error: {str(e)}"
        )
        return create_error_response(str(e))


def _authenticate_and_parse_subscription_payload():
    """Authenticate webhook and parse payload into structured subscription data.

    Handles JSON, form-encoded, and truncated payloads. Uses MollieWebhookParser
    for event routing and ID extraction.

    Returns:
        tuple: (parsed_dict, error_response_or_None)
            Success: ({"subscription_id": str, "payment_id": str|None}, None)
            Error/ping: (None, response_dict)
    """
    from verenigingen.utils.webhook_security import log_webhook_security_event
    from verenigingen.verenigingen_payments.mollie.utils.webhook_parser import MollieWebhookParser
    from verenigingen.verenigingen_payments.mollie.utils.webhook_security import (
        authenticate_mollie_webhook,
    )

    # Authenticate webhook. The failure event below is written on EVERY refusal, so the
    # authenticator's own once-per-hour signature row is skipped: with both, the Error Log
    # row count of a refusal depended on whether that window was open, and a non-ASCII and a
    # wrong ASCII signature were told apart by call order alone (#1164, #3903).
    try:
        payload = authenticate_mollie_webhook(log_signature_failure=False)
        log_webhook_security_event(
            "success", {"event": "webhook_authenticated", "payload_length": len(payload)}
        )
    except Exception as auth_error:
        log_webhook_security_event(
            "failure",
            {
                "event": "authentication_failed",
                "error": str(auth_error),
                # Not the header dict: it carries Authorization/Cookie (#2252).
                "has_signature": bool(frappe.request.headers.get("X-Mollie-Signature")),
            },
        )
        # No "details": the reason (limiter state, webhook-user configuration) is in the Error
        # Log and the security event above; the caller gets one answer whatever refused it (#3903).
        return None, create_error_response("Webhook authentication failed")

    frappe.logger().info("Mollie subscription webhook received and authenticated")
    frappe.logger().info(f"Payload length: {len(payload) if payload else 0}")

    # Parse payload - handle both JSON and form-encoded data
    try:
        data = frappe.parse_json(payload)
        frappe.logger().info("Successfully parsed subscription JSON payload")
    except (ValueError, TypeError) as json_error:
        frappe.logger().info(f"Subscription JSON parsing failed, trying form-encoded: {str(json_error)}")

        if "=" in payload and not payload.strip().startswith("{"):
            try:
                from urllib.parse import parse_qs, unquote_plus

                if "&" in payload:
                    parsed_data = parse_qs(payload)
                    data = {k: (v[0] if len(v) == 1 else v) for k, v in parsed_data.items()}
                else:
                    key, value = payload.split("=", 1)
                    data = {unquote_plus(key): unquote_plus(value)}

                frappe.logger().info(f"Successfully parsed subscription form-encoded payload: {data}")
            except Exception as form_error:
                frappe.logger().error(f"Subscription form-encoded parsing also failed: {str(form_error)}")
                frappe.log_error(
                    title="Mollie Subscription Webhook Parsing Error",
                    message=f"Mollie subscription webhook parsing failed: Neither JSON nor form-encoded\n"
                    f"JSON error: {str(json_error)}\nForm error: {str(form_error)}\n"
                    f"Full payload: {repr(payload)}",
                )
                return None, create_error_response("Invalid payload format")
        else:
            is_truncated = (
                payload.endswith("{")
                or payload.endswith(",")
                or payload.count("{") > payload.count("}")
                or payload.count("[") > payload.count("]")
            )
            if is_truncated:
                frappe.logger().error(
                    "Subscription payload appears to be truncated - possible size limit issue"
                )
                error_msg = f"Subscription webhook payload appears truncated: {str(json_error)}"
            else:
                error_msg = f"Invalid JSON in subscription webhook payload: {str(json_error)}"

            frappe.log_error(
                title="Mollie Subscription Webhook JSON Error",
                message=f"Mollie subscription webhook JSON parsing failed: {error_msg}\n"
                f"Full payload: {repr(payload)}",
            )
            return None, create_error_response("Invalid JSON payload")

    # Delegate event routing and ID extraction to MollieWebhookParser
    parsed = MollieWebhookParser.parse_webhook_data(data)

    if parsed["is_ping"]:
        return None, {"status": "success", "message": "Subscription webhook ping received"}

    subscription_id = parsed["subscription_id"]
    payment_id = parsed["payment_id"]

    # Fallback: legacy nested payment.id format not handled by parser
    if not payment_id and isinstance(data.get("payment"), dict):
        payment_id = data["payment"].get("id")

    if not subscription_id:
        return None, {"status": "ignored", "reason": "No subscription ID in payload"}

    # Idempotency: skip already-processed payments
    if payment_id and DocumentExistenceValidator.check_document_exists(
        "Payment Entry", {"reference_no": payment_id}
    ):
        # A row that is only CANCELLED is not a booking: staff cancelled it, so the redelivery is
        # refused loudly instead of acknowledged silently (#2406).
        refuse_staff_cancelled_forward_payment(payment_id, None, "the Mollie subscription webhook")
        frappe.logger().info(f"Payment {payment_id} already processed, skipping webhook")
        return None, {"status": "already_processed", "payment_id": payment_id}

    return {"subscription_id": subscription_id, "payment_id": payment_id}, None


def _find_member_for_subscription(subscription_id, payment_id=None):
    """Find the member and customer linked to a Mollie subscription.

    Returns:
        tuple: (member_name, customer_name, customer_id) or (None, None, None)
    """
    customers = frappe.get_all(
        "Customer",
        filters={"custom_mollie_subscription_id": subscription_id},
        fields=["name", "custom_mollie_customer_id"],
        order_by="name asc",
    )

    if not customers:
        frappe.log_error(
            title="Mollie Subscription Webhook",
            message=f"No customer found for subscription {subscription_id}",
        )
        return None, None, None

    # Neither the Customer field nor the Member link is unique (#2576): several Customers may carry
    # the id and several Members may hang off one Customer. This is a delivery path that writes the
    # subscription status, so more than one distinct Member is refused, never first-wins.
    owners = {}
    for customer in customers:
        for member in get_members_by_customer(customer["name"], fields=["name"]):
            owners.setdefault(member["name"], customer)

    if len(owners) > 1:
        from types import SimpleNamespace

        from verenigingen.verenigingen_payments.mollie.domain.payment_classification import (
            refuse_shared_member_id,
        )

        # The payload's payment id keys the Error Log row and the alert; the subscription id when absent
        refuse_shared_member_id(
            SimpleNamespace(id=payment_id or subscription_id),
            "mollie_subscription_id",
            subscription_id,
            sorted(owners)[:3],
            alert_staff=True,
        )
        return None, None, None

    if not owners:
        frappe.log_error(
            title="Mollie Subscription Webhook",
            message=f"No member found for customer {customers[0]['name']} with subscription {subscription_id}",
        )
        return None, None, None

    member_name, customer = next(iter(owners.items()))
    return member_name, customer["name"], customer["custom_mollie_customer_id"]


def _update_subscription_status(gateway, customer_id, subscription_id, member_name, result):
    """Fetch subscription status from Mollie and update member fields.

    Updates result dict with subscription_status and actions.
    """
    status_result = gateway.get_subscription_status(customer_id, subscription_id)

    if status_result["status"] == "success":
        subscription = status_result["subscription"]

        member = frappe.get_doc("Member", member_name)
        member.db_set("subscription_status", subscription["status"])

        if subscription.get("next_payment_date"):
            member.db_set("next_payment_date", subscription["next_payment_date"])

        if subscription["status"] == "canceled" and subscription.get("canceled_at"):
            member.db_set("subscription_cancelled_date", subscription["canceled_at"])

        result["subscription_status"] = subscription["status"]
        result["actions"].append("status_updated")

        frappe.logger().info(
            f"Updated subscription status for member {member_name}: {subscription['status']}"
        )
    else:
        frappe.log_error(
            title="Mollie Subscription Webhook",
            message=f"Failed to get subscription status: {status_result['message']}",
        )
        result["subscription_error"] = status_result["message"]


def _live_payment_entry_for(payment_id):
    """Name of the non-cancelled Payment Entry already booked for this Mollie payment id, else None."""
    return frappe.db.exists("Payment Entry", {"reference_no": payment_id, "docstatus": ["!=", 2]})


def _process_subscription_payment(gateway, member_name, member_customer, payment_id, subscription_id):
    """
    Process a subscription payment by creating Payment Entry for unpaid invoices

    Args:
        gateway: MollieGateway instance
        member_name (str): Member document name
        member_customer (str): Customer name linked to member
        payment_id (str): Mollie payment ID
        subscription_id (str): Mollie subscription ID

    Returns:
        dict: Payment processing result
    """
    try:
        # Get payment details from Mollie
        payment = gateway.client.payments.get(payment_id)

        if not payment.is_paid():
            return {
                "status": "ignored",
                "reason": f"Payment {payment_id} is not paid (status: {payment.status})",
            }

        # The payment amount is the DISCRIMINATOR for which invoice this pays, so it
        # is read before the candidate query rather than after it (#567).
        extractor = get_payment_data_extractor()
        payment_amount = extractor.extract_amount(payment, allow_zero=False)

        # Only a EUR payment is booked: the Payment Entry below states its amount in the invoice
        # currency and assumes rate 1.0, so a USD or blank-currency payment would be booked as the
        # same number of euros (#4051). Same reader and same refusal as the plan finalizer (#3355).
        if paid_amount_in_eur(payment) is None:
            return _refuse_non_eur_subscription_payment(payment, payment_id, member_name)

        # A redelivery of a payment that already paid its invoice in full finds that invoice Paid, so
        # the candidate filter below would call it "no_invoice" and log an Unmatched error for a
        # harmless retry (#4057). Ask first. Lock-free on purpose: nothing is held yet, so there is
        # nothing to release; the locked re-check further down still closes the concurrent race.
        already_booked = _live_payment_entry_for(payment_id)
        if already_booked:
            return {
                "status": "duplicate",
                "payment_entry": already_booked,
                "payment_id": payment_id,
                "reason": "Payment already processed for this Mollie payment ID",
            }

        # Which of the member's open invoices this payment is for.
        #
        # This used to take `order_by="posting_date desc", limit=1` -- so a member
        # with two open invoices had the payment posted against whichever was
        # posted later, and nothing about a subscription charge says which invoice
        # it belongs to. The amount mismatch WAS computed below and then discarded
        # with "# Continue anyway", announced through `frappe.logger().warning`,
        # which is dropped on level and written only to a rotating file -- so no
        # operator ever saw it. This runs unattended off a Mollie webhook.
        #
        # `outstanding_amount`, not `grand_total`: "Partly Paid" is in this status
        # list, and on such an invoice grand_total is a number nobody still owes.
        # It was also the wrong bound for the allocation below -- min(payment,
        # grand_total) exceeds the outstanding and ERPNext then throws
        # "Allocated Amount cannot be greater than outstanding amount", failing the
        # whole webhook. The throw is at payment_entry.py:498, inside
        # `validate_allocated_amount_with_latest_data`: the identically-worded check
        # at :377 is UNREACHABLE here, because `validate_allocated_amount` returns at
        # :373 for `party_type in ("Customer", "Supplier")` and every Payment Entry on
        # this path is a Customer.
        choice = unambiguous_invoice(
            filters={
                "customer": member_customer,
                "docstatus": 1,
                "status": ["in", ["Unpaid", "Overdue", "Partly Paid"]],
            },
            amount=payment_amount,
            fields=["name", "grand_total", "outstanding_amount", "currency", "posting_date", "company"],
        )

        if choice.candidates == 0:
            # KEYWORD form -- see `invoice_candidates.log_ambiguous_refusal` for why
            # (the positional call puts the message in the title field). This branch is
            # NOT a refusal, so it does not go through that helper.
            frappe.log_error(
                title="Mollie Subscription Payment Unmatched",
                message=(
                    f"No unpaid invoices found for member {member_name} "
                    f"(customer: {member_customer}) when processing subscription "
                    f"payment {payment_id}"
                ),
            )
            return {"status": "no_invoice", "reason": "No unpaid invoices found for this member"}

        if choice.is_ambiguous:
            # Refusing leaves the money unallocated on the Mollie side and this
            # webhook retryable, which is recoverable. Posting it against a guess is
            # not: it settles one invoice with another invoice's money.
            log_ambiguous_refusal(
                title="Mollie Subscription Payment Ambiguous",
                refused=choice,
                detail=(
                    f"Mollie payment {payment_id} ({payment_amount}) for member "
                    f"{member_name} matches none of {choice.candidates} open invoices "
                    f"for customer {member_customer}; refusing to choose one. "
                    "Allocate it manually."
                ),
            )
            return {
                "status": "ambiguous_invoice",
                "reason": (
                    f"{choice.candidates} open invoices and none matching the payment amount; "
                    "manual allocation required"
                ),
                "payment_id": payment_id,
            }

        invoice = choice.invoice
        invoice_amount = float(invoice["outstanding_amount"])

        # A payment SMALLER than the outstanding is a legitimate partial payment on
        # the one open invoice, ERPNext handles it, and it needs no operator: that is
        # what "# Continue anyway" was right about. A payment LARGER than the
        # outstanding is different -- the allocation below is bounded by the
        # outstanding, so the surplus stays unallocated on the Payment Entry as an
        # on-account credit that somebody has to place. That one is surfaced.
        #
        # Deliberately NOT logged here. `frappe.db.begin()` below runs under the
        # implicit-commit guard, and a `log_error` on this path writes a row before
        # it, which makes START TRANSACTION raise ImplicitCommitError and fails the
        # whole webhook -- exactly the arming this function's own transaction comment
        # warns about. So the note is emitted after the commit.
        #
        # PROVISIONAL: both this and `invoice_amount` are recomputed from the LOCKED
        # row below, before anything is allocated.
        overpaid_by = payment_amount - invoice_amount if payment_amount - invoice_amount > 0.01 else 0

        # TRANSACTION SAFETY (#1134): this brackets a SELECT ... FOR UPDATE, and
        # the explicit commit() on the duplicate early-return below is what
        # releases that row lock -- so this must NOT be converted to a savepoint.
        # Releasing a savepoint does not free InnoDB row locks (only a real
        # COMMIT/ROLLBACK of the whole transaction does), so a savepoint here
        # would hold the lock until the ambient request ends instead of releasing
        # it at the early return, reintroducing the race this exists to prevent.
        #
        # There used to be a `frappe.db.begin()` immediately above this comment,
        # justified as safe because every caller in the chain only reads before
        # reaching here. That justification does not actually buy anything:
        # `begin()` issues `START TRANSACTION`, which Frappe raises
        # ImplicitCommitError for whenever ANY write is pending on the connection
        # (transaction_writes > 0) -- and when nothing is pending, it is a no-op
        # (there is nothing for the implicit commit to lose). So it was either
        # inert or actively broken, never protective. Confirmed broken: it raised
        # ImplicitCommitError deterministically from
        # test_mollie_financial_safeguards.py, whose setUp() writes a Member/
        # Customer/Invoice that are still uncommitted when a test method calls
        # this function -- the same shape production hits the moment anything
        # upstream performs a single write (the whole-chain invariant the old
        # comment warned nothing enforces). Deleted; the FOR UPDATE lock is taken
        # in the ambient request transaction, same as every other caller before
        # this line, and released by the existing commit()/rollback() below.
        #
        # The "clean caller" invariant itself is NOT gone, and still matters --
        # only WHERE it bites changed. Caller chain re-verified 2026-07-26:
        # mollie_subscription_webhook -> _authenticate_and_parse_subscription_
        # payload (logger only) -> _find_member_for_subscription (writes an
        # Error Log only on branches that abort) -> PaymentGatewayFactory.
        # get_gateway (reads). This is a whole-chain invariant nothing
        # enforces: one frappe.log_error() added to the webhook's happy path
        # arms it. Before this fix, an upstream write made every single call
        # fail loudly with ImplicitCommitError -- impossible to miss. Now it
        # does not fail at all in the common case; it only matters on the
        # race-losing branch below (see the frappe.db.rollback() in the
        # UniqueValidationError recovery), where it silently discards
        # whatever that upstream write was. The failure mode got quieter, not
        # safer -- see that comment for what actually breaks and why nothing
        # here would catch a future regression of this invariant.
        try:
            # IDEMPOTENCY / RACE PROTECTION: concurrent webhooks for the same Mollie
            # payment must not create duplicate Payment Entries. Serialise on the
            # target invoice row (FOR UPDATE) so concurrent callers queue; the first
            # creates the payment, the rest see it and return "duplicate".
            # The allocation bound is re-read HERE, inside the lock. `grand_total`
            # (what this used to allocate against) is immutable, so reading it in the
            # unlocked candidate query above was harmless; `outstanding_amount` is not.
            # If anything settles this invoice between that query and this lock -- a
            # manual Payment Entry, another gateway, a reconciliation job -- a stale
            # bound makes ERPNext throw from
            # validate_allocated_amount_with_latest_data (payment_entry.py:498) and
            # fails the whole webhook.
            locked = frappe.db.sql(
                "SELECT outstanding_amount FROM `tabSales Invoice` WHERE name = %s FOR UPDATE",
                invoice["name"],
                as_dict=True,
            )
            if locked:
                invoice_amount = float(locked[0]["outstanding_amount"])
                overpaid_by = payment_amount - invoice_amount if payment_amount - invoice_amount > 0.01 else 0

            # This is a plain (non-locking) read, so under MySQL's REPEATABLE READ
            # isolation it can answer from the snapshot taken at this
            # transaction's FIRST read (the unlocked candidate-invoice query
            # above), not from what is committed NOW -- two callers that both
            # queued behind the invoice FOR UPDATE and both took their snapshot
            # before either one committed can BOTH see "no existing payment"
            # once unblocked. That is a real, confirmed gap (see the recovery
            # below), but it is deliberately NOT closed by making this read
            # locking too: `reference_no` has no index on Payment Entry, so a
            # `FOR UPDATE` here would next-key-lock the whole table on every
            # subscription payment, on a doctype shared with every other
            # payment path in the app -- trading a narrow race for guaranteed
            # lock contention. This stays a cheap fast-path pre-check; the
            # actual, indexed safety net is `custom_mollie_idempotency_key`
            # (see the recovery around insert() below).
            existing_payment = _live_payment_entry_for(payment_id)
            if existing_payment:
                frappe.db.commit()  # release the lock
                return {
                    "status": "duplicate",
                    "payment_entry": existing_payment,
                    "payment_id": payment_id,
                    "reason": "Payment already processed for this Mollie payment ID",
                }

            # Staff cancelled this payment's entry: do not book it again, staff decide (#2406).
            # The insert below would collide with the cancelled row's key and return "duplicate"
            # with no entry, leaving the payment unbooked and nobody told.
            if refuse_staff_cancelled_forward_payment(
                payment_id, payment_amount, "the Mollie subscription payment writer"
            ):
                frappe.db.commit()  # release the lock
                return {
                    "status": "refused",
                    "payment_entry": None,
                    "payment_id": payment_id,
                    "reason": "Payment Entry was cancelled by staff; not booked again",
                }

            # Create Payment Entry to mark invoice as paid
            payment_entry = frappe.new_doc("Payment Entry")
            payment_entry.payment_type = "Receive"
            payment_entry.party_type = "Customer"
            payment_entry.party = member_customer
            payment_entry.posting_date = frappe.utils.today()
            payment_entry.paid_amount = payment_amount
            payment_entry.received_amount = payment_amount
            payment_entry.reference_no = payment_id
            payment_entry.reference_date = frappe.utils.today()
            payment_entry.mode_of_payment = "Mollie"

            # Set currency. source/target exchange rates are mandatory on Payment
            # Entry; Mollie settles in EUR (the company currency), so both rates are
            # 1.0. Without these, insert() fails with "Source Exchange Rate is
            # mandatory".
            payment_entry.paid_from_account_currency = invoice["currency"]
            payment_entry.paid_to_account_currency = invoice["currency"]
            payment_entry.source_exchange_rate = 1.0
            payment_entry.target_exchange_rate = 1.0

            # The company MUST come from the invoice being paid, not from the
            # session/site default. This previously read
            # frappe.defaults.get_user_default("Company") or Global Defaults, which
            # is unrelated to the invoice: on a multi-company site (or any site whose
            # default company is not the one that issued the invoice) the Payment
            # Entry was stamped with the wrong company while paid_from was taken from
            # the invoice's debit_to. ERPNext's validate_reference_documents then
            # looked for the invoice among that WRONG company's outstanding documents,
            # found nothing, and threw the misleading
            # "Sales Invoice X has already been fully paid." -- for an invoice with
            # its full amount still outstanding. paid_to below is resolved against
            # this company too, so it was also picking a foreign bank account.
            company = invoice["company"]

            # company is a mandatory Payment Entry field; set it (it was previously
            # only used for account lookups, leaving payment_entry.company unset ->
            # "[Payment Entry]: company" MandatoryError).
            payment_entry.company = company

            # Get appropriate Bank account for Mollie electronic payments (not Cash)
            paid_to_account = frappe.db.get_value(
                "Account", {"company": company, "account_type": "Bank", "is_group": 0}, "name"
            )
            if not paid_to_account:
                # Fallback to default cash account if no bank account found
                paid_to_account = frappe.db.get_value("Company", company, "default_cash_account")
                if not paid_to_account:
                    # Final fallback to first cash account
                    paid_to_account = frappe.db.get_value(
                        "Account", {"company": company, "account_type": "Cash", "is_group": 0}, "name"
                    )

            if not paid_to_account:
                frappe.throw(
                    f"No cash account found for company {company}. Please configure Mollie payment accounts."
                )

            payment_entry.paid_to = paid_to_account

            # Link to the invoice
            payment_entry.append(
                "references",
                {
                    "reference_doctype": "Sales Invoice",
                    "reference_name": invoice["name"],
                    "allocated_amount": min(payment_amount, invoice_amount),
                },
            )

            # Add notes about subscription payment. custom_remarks=1 is required:
            # ERPNext's PaymentEntry.set_remarks regenerates remarks on validate
            # unless it is set, which dropped the subscription/payment ids (#3088).
            payment_entry.remarks = (
                f"Automatic payment via Mollie subscription {subscription_id}. Payment ID: {payment_id}"
            )
            payment_entry.custom_remarks = 1

            # Set accounts manually (avoid EmployeePaymentEntry issues)
            # Use the same receivable account as the invoice to avoid validation errors
            invoice_receivable_account = frappe.db.get_value("Sales Invoice", invoice["name"], "debit_to")

            if invoice_receivable_account:
                payment_entry.paid_from = invoice_receivable_account

            # Submit the payment entry
            try:
                payment_entry.insert()
            except frappe.UniqueValidationError as unique_error:
                # #1134: the pre-check above can miss a genuine duplicate under
                # concurrent processing (see its comment) -- this is where that
                # gap is actually closed. `custom_mollie_idempotency_key` is a
                # real, indexed UNIQUE constraint derived from
                # (payment_type, reference_no, party)
                # (mollie_idempotency_key.py), so it always serialises two
                # concurrent inserts for the same payment correctly regardless
                # of snapshot timing -- confirmed empirically: without this,
                # test_race_condition_protection's three concurrent workers
                # produced 2 raw IntegrityErrors instead of 2 clean "duplicate"
                # results. Only handle THIS constraint; any other uniqueness
                # violation on a freshly-built Payment Entry is a different bug
                # and must not be swallowed as "duplicate payment".
                if "custom_mollie_idempotency_key" not in str(unique_error):
                    raise
                # rollback() also resets this transaction's read view (it is
                # COMMIT/ROLLBACK followed by a fresh START TRANSACTION -- see
                # frappe/database/database.py), so the read below sees the
                # winner's already-committed row instead of the stale snapshot
                # that let this insert reach the constraint in the first place.
                #
                # This rollback() undoes the WHOLE transaction, not just this
                # function's own work -- including any write a caller made
                # before invoking this function at all (see the "clean
                # caller" note above the try: block). That is silent and
                # currently harmless only because nothing upstream writes
                # today; if that ever changes, this branch -- reached only
                # when two callers race for the same payment -- would discard
                # the caller's earlier write without telling anyone, and
                # still report an ordinary "duplicate" success. Nothing here
                # tests for that regression; it is documented, not guarded.
                frappe.db.rollback()
                return {
                    "status": "duplicate",
                    "payment_entry": _live_payment_entry_for(payment_id),
                    "payment_id": payment_id,
                    "reason": "Payment already processed for this Mollie payment ID",
                }
            payment_entry.submit()

            frappe.logger().info(
                f"Created Payment Entry {payment_entry.name} for Mollie subscription payment {payment_id} "
                f"against invoice {invoice['name']} for member {member_name}"
            )

            # Commit transaction
            frappe.db.commit()

        except Exception:
            # Rollback on error
            frappe.db.rollback()
            raise

        if overpaid_by:
            # After the commit, for the reason given where overpaid_by is computed.
            frappe.log_error(
                title="Mollie Subscription Payment Overpaid",
                message=(
                    f"Mollie payment {payment_id} is {payment_amount} but invoice "
                    f"{invoice['name']} had only {invoice_amount} outstanding. "
                    f"Allocated {invoice_amount}; {overpaid_by:.2f} remains "
                    f"unallocated on Payment Entry {payment_entry.name} and needs "
                    "placing."
                ),
            )

        # Check if this was a first payment (sequenceType: "first") and activate subscription
        subscription_activation_result = None
        try:
            if payment.sequence_type == "first":
                # Priority 1: Check if payment has direct subscription metadata
                if payment.metadata.get("subscription_setup") == "true":
                    frappe.logger().info(
                        "First payment completed with subscription metadata, attempting direct subscription creation"
                    )
                    subscription_activation_result = _activate_direct_subscription_after_first_payment(
                        gateway, payment
                    )
                # Priority 2: Check if this is for a donation agreement
                elif payment.metadata.get("reference_doctype") == "Donation":
                    frappe.logger().info(
                        "First payment completed for donation, attempting subscription creation via agreement"
                    )
                    subscription_activation_result = _activate_donation_subscription_after_first_payment(
                        gateway, payment
                    )
                # Priority 3: Member subscription (legacy approach)
                else:
                    frappe.logger().info(
                        f"First payment completed for member {member_name}, attempting subscription activation"
                    )
                    subscription_activation_result = _activate_subscription_after_first_payment(
                        gateway, member_name, member_customer, payment_id
                    )
        except Exception as activation_error:
            frappe.log_error(
                title="Mollie Subscription Activation Error",
                message=f"Subscription activation failed for payment {payment_id}: {str(activation_error)}",
            )
            subscription_activation_result = {"status": "error", "message": str(activation_error)}

        result = {
            "status": "success",
            "payment_entry": payment_entry.name,
            "invoice": invoice["name"],
            "amount": payment_amount,
            "payment_id": payment_id,
        }

        if subscription_activation_result:
            result["subscription_activation"] = subscription_activation_result

        return result

    except Exception as e:
        frappe.log_error(
            title="Mollie Subscription Payment Processing",
            message=f"Error processing subscription payment {payment_id} for member {member_name}: {str(e)}",
        )
        raise e


def _refuse_non_eur_subscription_payment(payment, payment_id, member_name):
    """Do not book a subscription payment that is not in EUR; tell staff via the Error Log (#4051).

    Deterministic, so the webhook is acknowledged (a retry cannot change the currency) and the money
    stays unallocated at Mollie until staff place it.
    """
    amount = getattr(payment, "amount", None)
    reported = amount.get("currency") if isinstance(amount, dict) else None
    frappe.log_error(
        title="Mollie Subscription Payment Not EUR",
        message=(
            f"Mollie payment {payment_id} for member {member_name} reported currency "
            f"{reported or '(none)'}, not EUR. NOT BOOKED -> MANUAL REVIEW NEEDED."
        ),
    )
    return {
        "status": "refused",
        "payment_entry": None,
        "payment_id": payment_id,
        "reason": f"Payment currency is {reported or '(none)'}, not EUR; not booked",
    }


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def process_donation_payment(donation_id, payment_method: str, form_data):
    """Process payment for a donation using appropriate gateway"""
    try:
        donation = frappe.get_doc("Donation", donation_id)
        gateway = PaymentGatewayFactory.get_gateway(payment_method)

        result = gateway.process_payment(donation, form_data)

        return {"success": True, "payment_result": result}

    except Exception as e:
        frappe.log_error(f"Payment processing error: {str(e)}", "Payment Gateway Processing")
        return {"success": False, "message": str(e)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_payment_status(donation_id):
    """Get payment status for a donation"""
    try:
        donation = frappe.get_doc("Donation", donation_id)

        if donation.paid:
            return {"status": "paid", "payment_date": donation.modified}

        if donation.mode_of_payment and donation.payment_id:
            gateway = PaymentGatewayFactory.get_gateway(donation.mode_of_payment)
            return gateway.get_payment_status(donation.payment_id)

        return {"status": "pending", "message": "Payment not yet initiated"}

    except Exception as e:
        frappe.log_error(f"Payment status check error: {str(e)}", "Payment Gateway Status")
        return create_error_response(str(e))


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def create_member_subscription(member_id: str, amount, interval="1 month", description=None, start_date=None):
    """Create Mollie subscription for a member with optional start date"""
    # Write on THIS member (#965): the doctype-level form is a blanket grant any board member holds.
    # Unknown and foreign ids are refused alike; the check precedes every read of the member.
    require_record_permission("Member", member_id, "write", _("Insufficient permissions"))

    try:
        member = frappe.get_doc("Member", member_id)

        # Check if member already has an active subscription
        if member_has_active_mollie_subscription(member.mollie_subscription_id, member.subscription_status):
            return {
                "status": "error",
                "message": _(
                    "You already have an active Mollie subscription. Please cancel the existing subscription first if you want to create a new one."
                ),
                "existing_subscription_id": member.mollie_subscription_id,
            }

        # Get Mollie customer ID from member
        if not member.mollie_customer_id:
            return {
                "status": "error",
                "message": _("No Mollie customer ID found. Please set up payment details first."),
            }

        # Validate the interval against what the gateway actually supports.
        # The gateway maps unknown intervals to "1 month", which would
        # silently bill a member monthly when they asked for quarterly or
        # annual - so reject unsupported values explicitly instead.
        # Exactly the intervals Mollie's subscriptions API accepts (verified against
        # the live test API), which is also MollieGateway.create_subscription's
        # allow-list. This used to omit "12 months" -- the value an Annual schedule
        # produces, and the only way to express a yearly subscription -- while
        # accepting "1 year", which Mollie rejects outright with 422 "The interval
        # unit is invalid". So the one annual interval that works was refused and
        # the one that was offered could never have succeeded.
        supported_intervals = (
            "1 day",
            "1 week",
            "1 month",
            "3 months",
            "6 months",
            "12 months",
        )
        if interval not in supported_intervals:
            return {
                "status": "error",
                "message": _("Unsupported subscription interval: {0}. Use one of: {1}.").format(
                    interval, ", ".join(supported_intervals)
                ),
            }

        # Create the subscription via the consolidated Mollie gateway, which
        # routes through CompletePaymentService with owner_doctype/owner_name -
        # so the service owns the Member update (mollie_customer_id,
        # mollie_subscription_id, subscription_status, next_payment_date).
        gateway = PaymentGatewayFactory.get_gateway("Mollie", "Default")
        result = gateway.create_subscription(
            member,
            {
                "amount": float(amount),
                "interval": interval,
                "description": description or f"Membership dues for {member.first_name} {member.last_name}",
                "start_date": start_date,
            },
        )

        # payment_method is not part of the subscription contract the service
        # owns, so it is still set here. db_set writes straight to the DB,
        # which is correct even though `member` is stale after the service's
        # set_value writes.
        if result.get("status") == "success":
            member.db_set("payment_method", "Mollie")

        return result

    except Exception as e:
        frappe.log_error(
            f"Error creating subscription for member {member_id}: {str(e)}", "Member Subscription"
        )
        return create_error_response(str(e))


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def cancel_member_subscription(member_id: str):
    """Cancel Mollie subscription for a member - SECURED: a member may cancel only
    their own subscription; a Roles.ADMIN_ROLES holder (incl. Verenigingen Staff)
    may cancel on a member's behalf (#1101, e.g. a member phones in)."""

    # SECURITY (#1101): allow_admin=True matches the sibling endpoint on the same
    # resource, update_mollie_subscription_amount() (below) -- staff must be able
    # to both raise/lower and cancel a member's subscription, not just one of the
    # two. See that function's docstring for what allow_admin does and does not
    # bypass.
    validate_member_ownership(member_id, _("You can only cancel your own subscription"), allow_admin=True)

    try:
        member = frappe.get_doc("Member", member_id)
        gateway = PaymentGatewayFactory.get_gateway("Mollie", "Default")
        result = gateway.cancel_subscription(member)

        return result

    except Exception as e:
        frappe.log_error(
            f"Error cancelling subscription for member {member_id}: {str(e)}", "Member Subscription Cancel"
        )
        return create_error_response(str(e))


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_member_subscription_status(member_id: str):
    """Get subscription status for a member"""
    try:
        member = frappe.get_doc("Member", member_id)

        customer_ids = split_mollie_customer_ids(getattr(member, "mollie_customer_id", None))
        subscription_id = getattr(member, "mollie_subscription_id", None)

        if not (customer_ids and subscription_id):
            return {"status": "no_subscription", "message": "No active subscription found"}

        gateway = PaymentGatewayFactory.get_gateway("Mollie", "Default")
        # A comma-separated list is supported (#3251, #2675): only the owning customer can answer.
        failures = []
        for customer_id in customer_ids:
            result = gateway.get_subscription_status(customer_id, subscription_id)
            if result.get("status") == "success":
                return result
            failures.append(result)
        return _first_real_error(failures, _failure_is_not_found)

    except Exception as e:
        frappe.log_error(
            f"Error getting subscription status for member {member_id}: {str(e)}",
            "Member Subscription Status",
        )
        return create_error_response(str(e))


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def manual_payment_confirmation(donation_id, payment_reference: str, notes=None):
    """Manually confirm payment (for bank transfers, cash, etc.)"""
    if not frappe.has_permission("Donation", "write"):
        frappe.throw(_("Insufficient permissions"))

    try:
        donation = frappe.get_doc("Donation", donation_id)
        was_paid = donation.paid
        # Donations may be submitted (docstatus=1); paid/payment_id are NOT
        # allow_on_submit, so attribute-assign + save() throws
        # "Not allowed to change ... after submission". Use db_set — the
        # canonical pattern in this controller (cf. Donation.on_payment_authorized
        # -> self.db_set("paid", 1)) — which persists regardless of docstatus.
        # payment_id BEFORE paid, deliberately. payment_reference is
        # operator-supplied and payment_id is unique, so a reference already
        # recorded on another donation raises 1062 here. In the other order the
        # duplicate aborts *after* paid=1 is written: MariaDB does not roll the
        # transaction back on 1062, the except-branch below returns
        # success: False without undoing anything, and the request's own commit
        # then lands paid=1 on a donation the caller was told had failed.
        donation.db_set("payment_id", payment_reference)
        donation.db_set("paid", 1)

        # db_set never runs Donation.on_update, which is where every other 0 -> 1 queues the
        # receipt (#4403, ruling 2026-12-17). Only after both writes succeeded, and only on the
        # first confirmation, so a repeat does not re-send.
        if not was_paid:
            from verenigingen.verenigingen.doctype.donation.donation import queue_payment_receipt

            queue_payment_receipt(donation.name)

        if notes:
            donation.add_comment("Comment", f"Manual payment confirmation: {notes}")

        # Create payment entry if automation is enabled
        if hasattr(donation, "create_payment_entry"):
            donation.create_payment_entry()

        return {"success": True, "message": "Payment confirmed successfully"}

    except Exception as e:
        if frappe.db.is_duplicate_entry(e):
            # Say which donation already owns the reference; the raw 1062 names
            # only the index. Nothing has been written at this point.
            owner = frappe.db.get_value(
                "Donation", {"payment_id": payment_reference, "name": ("!=", donation_id)}, "name"
            )
            message = _("Payment reference {0} is already recorded on donation {1}.").format(
                payment_reference, owner or _("another donation")
            )
            frappe.log_error(f"Manual payment confirmation duplicate: {message}", "Payment Confirmation")
            return {"success": False, "message": message}

        frappe.log_error(f"Manual payment confirmation error: {str(e)}", "Payment Confirmation")
        return {"success": False, "message": str(e)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def cancel_mollie_subscription_by_id(subscription_id):
    """Cancel Mollie subscription by subscription ID"""
    try:
        # Find member with this subscription ID using consolidated utility
        member = get_member_by_subscription_id(subscription_id, fields=["name"])

        if not member:
            return create_error_response("No member found for subscription ID")

        member_id = member["name"]
        return cancel_member_subscription(member_id)

    except Exception as e:
        frappe.log_error(
            f"Error cancelling subscription by ID {subscription_id}: {str(e)}",
            "Mollie Subscription Cancellation",
        )
        return create_error_response(str(e))


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def update_mollie_subscription_amount(subscription_id, new_amount):
    """Update Mollie subscription amount"""
    try:
        # Find member with this subscription ID using consolidated utility
        member_data = get_member_by_subscription_id(subscription_id, fields=["name", "mollie_customer_id"])

        if not member_data:
            return create_error_response("No member found for subscription ID")

        # SECURITY (#957): subscription_id is caller-supplied and
        # get_member_by_subscription_id only LOOKS UP the owning member -- it
        # performs no ownership check. Without this, any caller who clears
        # this endpoint's HIGH security level (board/staff/treasurer, not
        # only an admin -- see #965's role-profile measurement) could rewrite
        # another member's subscription amount.
        #
        # allow_admin=True lets a Roles.ADMIN_ROLES holder act on a member's
        # behalf, and notably lets Administrator through at all -- Administrator
        # has no Member record, so the default contract would refuse it with
        # "No member record found for your account".
        #
        # #1101 (maintainer decision, 2026-09-23): staff MAY act on a member's
        # behalf. cancel_member_subscription() (above) now also passes
        # allow_admin=True, so the two endpoints acting on the same member's
        # subscription agree. Keep them aligned.
        validate_member_ownership(
            member_data["name"],
            _("You can only manage your own subscription"),
            allow_admin=True,
        )

        customer_ids = split_mollie_customer_ids(member_data["mollie_customer_id"])

        if not customer_ids:
            return create_error_response("No Mollie customer ID found")

        # Get Mollie gateway
        gateway = PaymentGatewayFactory.get_gateway("Mollie", "Default")

        # The field may hold a comma-separated list (#3251, #2675): the subscription lives under
        # exactly one listed customer, so try each id and keep the first success (else the first real error).
        failures = []
        for customer_id in customer_ids:
            result = gateway.update_subscription(
                customer_id, subscription_id, {"amount": format_mollie_amount(new_amount)}
            )
            if result.get("status") == "success":
                break
            failures.append(result)
        else:
            result = _first_real_error(failures, _failure_is_not_found)

        if result.get("status") == "success":
            # Update related donation records.
            #
            # The filter matches CHARGE donations too: recurring_donation_charge.py
            # copies the origin's mollie_subscription_id onto each charge and leaves
            # status="Recurring". Rewriting a charge that has already been booked
            # would change the historical amount a Journal Entry and the GL were
            # posted against -- the same thing `update_recurring_donation` refuses
            # to do (#347's charge guard and #355's settled guard). This function
            # reaches the same rows, so it needs the same protection (#957).
            #
            # Settled rows are SKIPPED rather than the whole call refused: raising
            # the subscription amount is this endpoint's purpose, and the
            # forward-looking rows must still move.
            donations = frappe.get_all(
                "Donation",
                filters={"mollie_subscription_id": subscription_id, "status": "Recurring"},
                fields=["name", "paid", "journal_entry", "sales_invoice"],
            )

            skipped = []
            for donation in donations:
                if donation.paid or donation.journal_entry or donation.sales_invoice:
                    skipped.append(donation.name)
                    continue
                frappe.db.set_value("Donation", donation.name, "amount", new_amount)

            if skipped:
                frappe.logger("verenigingen.payments").info(
                    f"update_mollie_subscription_amount({subscription_id}): left "
                    f"{len(skipped)} already-booked donation(s) untouched: {skipped}"
                )

            frappe.db.commit()

            return {
                "status": "success",
                "message": f"Subscription amount updated to €{format_mollie_amount_string(new_amount)}",
                "subscription_id": subscription_id,
                "new_amount": new_amount,
            }
        else:
            return create_error_response(result.get("message", "Failed to update subscription"))

    except (frappe.PermissionError, frappe.DoesNotExistError):
        # A real, deliberate refusal from validate_member_ownership -- let it
        # propagate as-is (fail closed) rather than being re-wrapped below into
        # a generic {"status": "error"} dict that loses the distinction between
        # "you don't own this" and an unrelated failure.
        raise

    except Exception as e:
        frappe.log_error(
            f"Error updating subscription amount for {subscription_id}: {str(e)}",
            "Mollie Subscription Update",
        )
        return create_error_response(str(e))
