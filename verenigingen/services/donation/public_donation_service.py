"""
Public Donation Service

Business logic for the public donation portal (`templates/pages/donate.py`),
extracted from the page controller. Handles donation orchestration, creation,
payment dispatch, and the secure guest-donation write helpers.

PaymentHook / Mollie imports are function-level (not module-top) to avoid a
load-order cycle: the Donation DocType controller imports services.donation.*.
"""

import hashlib
import hmac
import math
from decimal import Decimal, InvalidOperation

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from verenigingen.services.infrastructure.base_service import StatelessService
from verenigingen.utils.secure_operations import (
    save_as_system_user,
    secure_document_operation,
)


def generate_donation_return_token(donation_name: str) -> str:
    """Sign a proof that this browser is the one Mollie is redirecting back to
    after a real payment attempt for `donation_name` (#1018).

    Donation.autoname is naming_series: (sequential), so donation_id alone is
    enumerable, and donate.py's return-from-payment page renders the
    donation's amount, date and purpose from it with no session to check
    ownership against (same guest-reachable shape as retry_payment, #969).
    This HMAC is embedded only in the return_url handed to the payment
    provider, so only the browser completing (or having completed) this
    donation's own payment attempt ever receives one -- a stranger who only
    guesses donation_id cannot derive it. Uses the site's own encryption key
    (frappe.utils.password.get_encryption_key) as the HMAC secret so no new
    stored secret or schema change is needed.
    """
    from frappe.utils.password import get_encryption_key

    secret = get_encryption_key().encode("utf-8")
    return hmac.new(secret, donation_name.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_donation_return_token(donation_name: str, token: str) -> bool:
    """Constant-time check of a token produced by generate_donation_return_token.

    Fails closed: a missing/empty token is rejected before any comparison,
    and a non-ASCII token -- which hmac.compare_digest itself rejects with a
    TypeError -- is refused rather than allowed to raise (#1108, same shape
    as guest_return_tokens.verify_guest_return_token, #1103/4339c1b13).
    donate.py's own try/except around this call only catches
    frappe.DoesNotExistError, so an unhandled TypeError here escaped
    get_context as a 500 instead of the ordinary refusal.
    """
    if not token:
        return False
    expected = generate_donation_return_token(donation_name)
    try:
        return hmac.compare_digest(expected, token)
    except TypeError:
        return False


# Shipped defaults of the two Verenigingen Settings fields, used while a site has never stored a value
# for them (a Single keeps no row for a field nobody has saved, and its JSON default is not read back).
ONLINE_DONATION_DEFAULT_MINIMUM = 1.0
ONLINE_DONATION_DEFAULT_MAXIMUM = 10000.0


def _stored_single_row(fieldname: str):
    return frappe.db.sql(
        "select value from `tabSingles` where doctype = %s and field = %s",
        ("Verenigingen Settings", fieldname),
    )


def has_stored_single_value(fieldname: str) -> bool:
    return bool(_stored_single_row(fieldname))


def _stored_single_amount(fieldname: str, default: float) -> float:
    """The stored amount, ``default`` when no value was ever stored, 0 when it was cleared."""
    stored = _stored_single_row(fieldname)
    return flt(stored[0][0]) if stored else default


def get_online_donation_limits() -> tuple[float, float]:
    """(minimum, maximum) for one online donation payment, from Verenigingen Settings.

    A maximum of 0 means no maximum; a minimum of 0 means "more than 0".
    """
    return (
        _stored_single_amount("online_donation_minimum_amount", ONLINE_DONATION_DEFAULT_MINIMUM),
        _stored_single_amount("online_donation_maximum_amount", ONLINE_DONATION_DEFAULT_MAXIMUM),
    )


def online_donation_amount_problem(raw_amount) -> str | None:
    """The sentence to show a donor whose amount cannot be accepted, or None when it is fine.

    Applies to the public donation form only (one-off and, per payment, recurring). Donations
    staff enter, imports and the retry of an existing donation do not pass through here.
    """
    amount = flt(raw_amount)
    if not math.isfinite(amount) or amount <= 0:
        return _("Donation amount must be greater than zero")
    try:
        decimals = -Decimal(str(raw_amount).strip()).normalize().as_tuple().exponent
    except InvalidOperation:
        return _("Please enter a valid donation amount")
    if decimals > 2:
        return _("Please enter the donation amount with at most two decimals, for example 25.00")
    minimum, maximum = get_online_donation_limits()
    if amount < minimum:
        return _("The minimum donation amount is EUR {0}").format(f"{minimum:.2f}")
    if maximum > 0 and amount > maximum:
        return _(
            "The maximum amount for an online donation is EUR {0}. For a larger gift, please contact us."
        ).format(f"{maximum:.2f}")
    return None


class PaymentAlreadyReceived(frappe.ValidationError):
    """An unpaid donation that already holds a received payment (see retry_payment_impl)."""


class PublicDonationService(StatelessService):
    """Business logic for the public donation portal page."""

    def __init__(self):
        super().__init__(service_name="PublicDonationService")

    @staticmethod
    def map_donation_status(status_value):
        """Map form donation status to DocType status values"""
        status_mapping = {
            "One-time donation": "One-time",
            "Monthly recurring": "Recurring",
            "Promised donation": "Promised",
            "One-time": "One-time",
            "Recurring": "Recurring",
            "Promised": "Promised",
        }
        return status_mapping.get(status_value, "One-time")

    def create_donation(self, donor, form_data, *, draft=False):
        """Create a Donation from public-form data.

        draft=True  -> Mollie payment-first flow: status 'Promised', campaign set
                       directly, explicit validate(), info log (mirrors the old
                       create_draft_donation_for_payment).
        draft=False -> traditional flow: status from map_donation_status, campaign
                       existence-checked with notes-fallback, ANBI fields (mirrors
                       the old create_donation_record).
        """
        from verenigingen.utils.settings_utils import get_verenigingen_settings

        settings = get_verenigingen_settings()
        if not settings:
            frappe.throw(
                _("Verenigingen Settings not configured. Please run app installation setup."),
                frappe.ValidationError,
            )

        purpose_type = form_data.get("donation_purpose_type", "General")
        donation_doc = frappe.new_doc("Donation")
        donation_data = {
            "company": settings.company,
            "donor": donor.name,
            "donation_date": getdate(),
            "amount": flt(form_data.amount),
            "mode_of_payment": form_data.get("payment_method"),
            "status": (
                "Promised"
                if draft
                else self.map_donation_status(form_data.get("donation_status", "One-time"))
            ),
            "donation_purpose_type": purpose_type,
            "donation_notes": form_data.get("donation_notes", ""),
            # get_top_donors() already filters `anonymous = 0` (donation_campaign.py),
            # but nothing on either public form set the field, so it was always 0 --
            # an anonymous donor showed up in the campaign's top-donor list anyway.
            "anonymous": cint(form_data.get("anonymous", 0)),
            "paid": 0,
        }

        if draft:
            if purpose_type == "Campaign" and form_data.get("campaign_reference"):
                donation_data["campaign"] = form_data["campaign_reference"]
            elif purpose_type == "Chapter" and form_data.get("chapter_reference"):
                donation_data["chapter_reference"] = form_data["chapter_reference"]
            elif purpose_type == "Specific Goal" and form_data.get("specific_goal_description"):
                donation_data["specific_goal_description"] = form_data["specific_goal_description"]
        else:
            if purpose_type == "Campaign" and form_data.get("campaign_reference"):
                campaign_ref = form_data.get("campaign_reference")
                if frappe.db.exists("Donation Campaign", campaign_ref):
                    donation_data["campaign"] = campaign_ref
                else:
                    user_notes = donation_data.get("donation_notes", "")
                    donation_data["donation_notes"] = (
                        f"Campaign: {campaign_ref}\n\n{user_notes}"
                        if user_notes
                        else f"Campaign: {campaign_ref}"
                    )
            if purpose_type == "Chapter" and form_data.get("chapter_reference"):
                donation_data["chapter_reference"] = form_data.get("chapter_reference")
            if purpose_type == "Specific Goal" and form_data.get("specific_goal_description"):
                donation_data["specific_goal_description"] = form_data.get("specific_goal_description")

        donation_doc.update(donation_data)

        if not draft and form_data.get("anbi_agreement_number"):
            donation_doc.anbi_agreement_number = form_data.anbi_agreement_number
            donation_doc.anbi_agreement_date = getdate(form_data.get("anbi_agreement_date", getdate()))

        if draft:
            donation_doc.validate()  # preserve the explicit pre-insert validate() of the old draft path

        try:
            self._save_donation_as_system_user(
                donation_doc,
                "insert",
                "public_donation_draft_creation" if draft else "public_donation_creation",
                (
                    f"Creating draft donation for public donation: {donor.donor_email}"
                    if draft
                    else f"Creating donation for public donation: {donor.donor_email} amount €{form_data.amount}"
                ),
            )
        except Exception as e:
            if draft:
                frappe.log_error(
                    f"Failed to create draft donation: {str(e)}", "Public Donation - Draft Creation Error"
                )
            else:
                frappe.log_error(
                    message=f"Failed to create donation record: {str(e)}",
                    title="Donation Creation Security",
                )
            frappe.throw(_("Unable to process donation: Failed to create donation record"))

        if draft:
            frappe.logger().info(
                f"Created draft donation for public donation: {donor.donor_name} amount €{form_data.amount}"
            )

        return donation_doc

    def _save_donation_as_system_user(self, doc, operation, operation_context, description):
        """Save or insert a donation/donor document using system user context.

        PUBLIC DONATION FLOW: Guests lack roles in ESCALATION_ALLOWED_ROLES so
        secure_document_operation(allow_system_user=True) fails for them. See
        verenigingen.utils.secure_operations.save_as_system_user for why.
        """
        save_as_system_user(doc, operation, operation_context, description)

    def process_payment_method(self, donation, form_data):
        """
        Process payment based on selected method using PaymentHook.

        This function delegates to the unified PaymentHook service while maintaining
        backward compatibility with the existing response format.
        """
        from verenigingen.verenigingen_payments.hooks import PaymentHook

        payment_method = form_data.payment_method

        # Map form payment method names to PaymentHook method IDs
        method_mapping = {
            "Bank Transfer": PaymentHook.BANK_TRANSFER,
            "SEPA Direct Debit": PaymentHook.SEPA,
            "Mollie": PaymentHook.MOLLIE,
            "Ponto": PaymentHook.PONTO,
            "Cash": PaymentHook.CASH,
        }

        hook_method = method_mapping.get(payment_method)
        if not hook_method:
            return {"status": "pending", "message": _("Payment method not yet implemented")}

        # Update donation's mode_of_payment before processing
        donation.mode_of_payment = payment_method
        try:
            self._save_donation_as_system_user(
                donation,
                "save",
                "public_donation_payment_update",
                f"Update donation {donation.name} with {payment_method} payment method",
            )
        except Exception as e:
            frappe.log_error(
                f"Failed to update donation payment method: {str(e)}",
                "Donation Payment Method Update Error",
            )
            return {
                "status": "error",
                "message": _("Failed to process payment method"),
                "info": _("Please try again or contact support"),
            }

        # Build payer info from form data
        payer_info = {
            "email": form_data.get("donor_email"),
            "name": form_data.get("donor_name"),
            "iban": form_data.get("donor_iban"),
            "sepa_consent": form_data.get("sepa_consent"),
            "sepa_consent_text_hash": form_data.get("sepa_consent_text_hash"),
            "account_holder": form_data.get("account_holder") or form_data.get("donor_name"),
        }

        # Determine if recurring
        is_recurring = form_data.get("is_recurring") or form_data.get("donation_type") == "Recurring"
        interval = form_data.get("subscription_interval") or form_data.get("recurring_interval")

        # Call PaymentHook
        result = PaymentHook.initiate_payment(
            method=hook_method,
            amount=float(donation.amount),
            reference_doctype="Donation",
            reference_name=donation.name,
            payer_info=payer_info,
            recurring=is_recurring,
            interval=interval,
        )

        # Convert PaymentHook response to backward-compatible format
        return self._convert_payment_hook_response(result)

    def _convert_payment_hook_response(self, result: dict) -> dict:
        """
        Convert PaymentHook response format to backward-compatible format.

        PaymentHook returns:
            {"success": True, "action": "redirect", "data": {...}, "payment_id": "...", "message": "..."}

        Old format expected:
            {"status": "redirect_required", "payment_url": "...", "message": "..."}
        """
        from verenigingen.verenigingen_payments.hooks.payment_hook import PaymentAction

        if not result.get("success"):
            return {
                "status": "error",
                "message": result.get("message", _("Payment processing failed")),
                "info": _("Please try again or contact support"),
            }

        action = result.get("action")
        data = result.get("data", {})

        # Map actions back to old status values
        if action == PaymentAction.REDIRECT:
            return {
                "status": "redirect_required",
                "payment_url": data.get("url"),
                "checkout_url": data.get("url"),  # Alias for compatibility
                "payment_id": result.get("payment_id"),
                "expires_at": data.get("expires_at"),
                "message": result.get("message"),
            }

        elif action == PaymentAction.MANDATE_FORM:
            return {
                "status": "mandate_required",
                "mandate_id": data.get("mandate_id"),
                "collection_date": data.get("collection_date"),
                "next_step": "sepa_mandate_form",
                "message": result.get("message"),
                "info": _("You will be redirected to set up a SEPA mandate"),
            }

        elif action == PaymentAction.SHOW_INSTRUCTIONS:
            # Could be bank transfer or cash
            if data.get("bank_details"):
                return {
                    "status": "awaiting_transfer",
                    "bank_details": data.get("bank_details"),
                    "payment_reference": data.get("payment_reference"),
                    "instructions": data.get("instructions"),
                    "message": result.get("message"),
                }
            else:
                return {
                    "status": "cash_pending",
                    "reference": data.get("reference"),
                    "instructions": data.get("instructions"),
                    "contact_email": data.get("contact_email"),
                    "office_hours": data.get("office_hours"),
                    "message": result.get("message"),
                }

        # Fallback
        return {
            "status": "pending",
            "message": result.get("message", _("Payment initiated")),
            "data": data,
        }

    def submit(self, form_data):
        """Process donation form submission (moved from donate.py:submit_donation).

        Orchestrates validation, donor resolution, and payment-method dispatch
        (Mollie payment-first flow vs. traditional create-then-pay flow) for
        the public donation form endpoint.
        """
        try:
            required_fields = ["donor_name", "donor_email", "amount", "payment_method"]
            for field in required_fields:
                if not form_data.get(field):
                    return {"success": False, "message": _("Missing required field: {0}").format(field)}

            # Validate email format
            import re

            email_pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
            if not re.match(email_pattern, form_data.donor_email):
                return {"success": False, "message": _("Invalid email address")}

            # Validate amount, before any Donor, Donation or payment exists
            amount_problem = online_donation_amount_problem(form_data.amount)
            if amount_problem:
                return {"success": False, "message": amount_problem}

            # Create or get donor
            from verenigingen.services.donation.donor_service import get_donation_donor_service

            donor = get_donation_donor_service(None).get_or_create_from_public_form(form_data)
            if not donor:
                return {"success": False, "message": _("Failed to create donor record")}

            # For Mollie payments: payment-first flow (no donation created yet)
            if form_data.get("payment_method") == "Mollie":
                try:
                    # Create draft donation (not submitted) with metadata for payment
                    donation = self.create_donation(donor, form_data, draft=True)
                    if not donation:
                        return {"success": False, "message": _("Failed to create donation record")}

                    # Process Mollie payment (creates payment, donation will be submitted by webhook)
                    payment_result = self.process_mollie_payment(donation, form_data)

                    # Wrap result in expected format for frontend
                    if payment_result.get("status") in [
                        "redirect_required",
                        "subscription_redirect_required",
                    ]:
                        return {
                            "success": True,
                            "donation_id": donation.name,
                            "payment_info": payment_result,
                        }
                    else:
                        return {
                            "success": False,
                            "message": payment_result.get("message", _("Payment setup failed")),
                            "info": payment_result.get("info", _("Please try again")),
                        }

                except Exception as e:
                    frappe.log_error(
                        f"Mollie payment processing error for donation {donation.name if 'donation' in locals() else 'unknown'}: {str(e)}",
                        "Mollie Payment Error",
                    )
                    return {
                        "success": False,
                        "message": _("Payment setup temporarily unavailable"),
                        "info": _("Please try again or contact support"),
                    }

            # For non-Mollie payments: traditional flow (create donation then process payment)
            else:
                # Create donation
                donation = self.create_donation(donor, form_data, draft=False)
                if not donation:
                    return {"success": False, "message": _("Failed to create donation record")}

                # Process payment based on method
                try:
                    payment_result = self.process_payment_method(donation, form_data)
                except Exception:
                    # Return partial success response - donation created but payment setup failed
                    return {
                        "success": False,  # Overall process failed due to payment setup
                        "donation_created": True,  # But donation record was created
                        "donation_id": donation.name,
                        "message": _("Donation record created but payment setup failed"),
                        "payment_info": {
                            "status": "error",
                            "message": "Payment setup failed. Please try again or contact support.",
                            "info": "Your donation is recorded, but payment needs to be completed separately",
                        },
                    }

            if (
                payment_result.get("status") == "error"
                and form_data.get("payment_method") == "SEPA Direct Debit"
            ):
                # SEPA refused or failed (e.g. no mandate consent, #2423): the donation row exists,
                # but the overall submission did not succeed. Scoped to SEPA on purpose: other
                # methods (e.g. Bank Transfer on a site with no company_iban) keep reporting
                # success as before; that silent success is tracked separately.
                return {
                    "success": False,
                    "donation_created": True,
                    "donation_id": donation.name,
                    "message": payment_result.get("message") or _("Payment setup failed"),
                    "payment_info": payment_result,
                }

            return {
                "success": True,
                "donation_created": True,
                "donation_id": donation.name,
                "message": _("Donation submitted successfully"),
                "payment_info": payment_result,
            }

        except Exception as e:
            frappe.log_error(f"Donation submission error: {str(e)}", "Donation Form Error")
            import traceback

            traceback.print_exc()
            return {
                "success": False,
                "message": _("An error occurred while processing your donation. Please try again."),
                "debug_error": str(e),
            }

    def resolve_return_payment_status(self, donation):
        """Determine payment status/title for a donor returning from payment.

        Moved verbatim from donate.py:get_context (the donation.paid /
        donation.payment_id / Mollie-client branch). Returns a dict the
        controller applies to `context`; the frappe.DoesNotExistError
        handling for a missing donation stays in get_context itself.
        """
        if donation.paid:
            return {"payment_status": "success", "title": _("Donation Successful")}

        if not donation.payment_id:
            return {"payment_status": "pending", "title": _("Payment Pending")}

        # Check payment status from Mollie to get real status
        try:
            from verenigingen.verenigingen_payments.mollie.core.client import MollieClient

            client = MollieClient()
            payment = client.get_payment(donation.payment_id)

            if hasattr(payment, "status"):
                mollie_status = payment.status
            elif isinstance(payment, dict):
                mollie_status = payment.get("status", "unknown")
            else:
                mollie_status = "unknown"

            if mollie_status == "paid":
                return {
                    "payment_status": "success",
                    "title": _("Payment Successful"),
                    "payment_pending_webhook": True,  # Webhook hasn't processed yet
                }
            elif mollie_status in ["open", "pending"]:
                return {"payment_status": "pending", "title": _("Payment Pending")}
            elif mollie_status in ["failed", "canceled", "expired"]:
                return {"payment_status": "failed", "title": _("Payment Failed")}
            else:
                return {"payment_status": "pending", "title": _("Payment Status Unknown")}

        except Exception as e:
            frappe.log_error(f"Failed to check Mollie payment status for {donation.payment_id}: {str(e)}")
            return {"payment_status": "pending", "title": _("Payment Status Unknown")}

    def get_donation_status_data(self, donation_id):
        """Get donation status for tracking (moved from donate.py:get_donation_status).

        frappe.get_doc performs no permission check of its own, so without a
        guard here any authenticated caller who cleared the endpoint's HIGH
        security level (Treasurer, Chapter Board Member, Staff, ...) could
        read ANY donation's amount/status/purpose -- bypassing Donation's own
        DocPerm read list (System Manager / Verenigingen Administrator /
        Verenigingen Webhook User). This is not allow_guest=True, so no guest
        donor flow relies on this endpoint (the guest return page renders
        status via get_context's own token-gated path, #1018); the guard
        below only has to match the doctype's existing permission scheme (#1092).

        A cheap existence check (frappe.db.exists, before ever touching
        frappe.get_doc) is what lets an authorized caller be told a real
        "not found" instead of get_doc's own DoesNotExistError -- but it is
        only safe for a caller whose access does NOT depend on donation_id.
        frappe.has_permission("Donation", "read") with no `doc` falls through
        to false_if_not_shared() (frappe/permissions.py), whose no-doc branch
        returns True if the caller has ANY Donation shared with them for read
        -- not specifically donation_id. Donation grants share:1 to System
        Manager / Verenigingen Administrator (donation.json), so a board user
        with exactly one shared donation would pass that check for every id,
        which reopened this issue's oracle for share recipients (round-2
        review, #1284): real data for the shared id, "Insufficient
        permissions" for an unrelated existing id, "Donation not found" for
        an unknown one -- distinguishable again.

        So the existence-check shortcut is gated on genuine ROLE-LEVEL read
        (ignore_share_permissions=True skips false_if_not_shared() entirely,
        per frappe/permissions.py's `if not perm and not
        ignore_share_permissions` guard), which does not depend on
        donation_id at all. Everyone else -- including a legitimate share
        recipient -- skips the shortcut and goes straight to frappe.get_doc +
        the per-document frappe.has_permission(doc=...) check (which DOES
        honour shares); a DoesNotExistError there is caught and collapsed
        into the same refusal an existing-but-unshared id gets, so existence
        is never revealed to them either way. The donation actually shared
        with them still returns real data, because the doc-level check
        passes for that specific id.
        """
        if not donation_id:
            return {"error": "Donation ID required"}

        has_role_level_read = frappe.has_permission("Donation", "read", ignore_share_permissions=True)

        if has_role_level_read:
            if not frappe.db.exists("Donation", donation_id):
                return {"error": _("Donation not found")}
            donation = frappe.get_doc("Donation", donation_id)
        else:
            try:
                donation = frappe.get_doc("Donation", donation_id)
            except frappe.DoesNotExistError:
                return {"error": "Insufficient permissions"}

        if not frappe.has_permission("Donation", "read", doc=donation):
            return {"error": "Insufficient permissions"}

        return {
            "donation_id": donation.name,
            "amount": donation.amount,
            "status": "Paid" if donation.paid else "Pending",
            "payment_method": donation.mode_of_payment,
            # Donation has no "date" field; the actual fieldname is "donation_date".
            # Accessing donation.date raised AttributeError and crashed this endpoint.
            "date": donation.donation_date,
            "purpose": (
                donation.get_earmarking_summary()
                if hasattr(donation, "get_earmarking_summary")
                else donation.donation_purpose_type
            ),
        }

    def mark_donation_paid_impl(self, donation_id, payment_reference=None):
        """Mark donation as paid (moved from donate.py:mark_donation_paid)."""
        if not frappe.has_permission("Donation", "write"):
            return {"error": "Insufficient permissions"}

        donation = frappe.get_doc("Donation", donation_id)
        donation.paid = 1
        donation.payment_id = payment_reference or f"MANUAL-{frappe.utils.now()}"

        if hasattr(donation, "create_payment_entry"):
            donation.create_payment_entry()

        # Use secure operation for saving
        result = secure_document_operation(
            operation="save",
            doc=donation,
            justification=f"Mark donation {donation_id} as paid - manual payment processing",
            required_permissions=["Donation:write"],
        )

        if not result.success:
            return {"error": f"Failed to mark donation as paid: {'; '.join(result.errors)}"}

        return {"success": True, "message": "Donation marked as paid"}

    def retry_payment_impl(self, donation_id, donor_email=None):
        """Retry payment for a failed donation (moved from donate.py:retry_payment).

        This endpoint is guest-reachable by design: a donor whose Mollie
        payment failed has no session to authenticate with, so requiring
        login would break the account-less retry flow that is the whole
        point of the endpoint (#969). With no session, ``donor_email`` is
        the only ownership signal available -- the caller must supply the
        email address on file for the donation's donor. No other
        guest-reachable endpoint in this module discloses a donation's
        donor_email, so it is not derivable from ``donation_id`` alone
        (which, being a sequential naming-series value, is enumerable).

        Returns the payment_url on success; raises otherwise. Every inner
        throw below (missing id, no/wrong donor_email, already paid, wrong
        payment method, provider failure) is converted by the outer
        ``except`` into the same "Unable to retry payment" text, so the
        *returned message* does not distinguish "wrong email" from "no such
        donation" from any other failure.

        That message-level uniformity is NOT a complete oracle defense,
        though: a wrong/missing donor_email is rejected by
        ``load_owned_reference`` before any network call, while a
        correct one proceeds into ``process_mollie_payment`` -- a real,
        network-bound request -- before it can fail for some other reason.
        Measured directly: a wrong email returns in single-digit-to-tens of
        milliseconds; a correct one takes over a second, a ~30-400x gap. That
        timing difference is observable via wall-clock time even though the
        response text is identical, and it is new -- before this endpoint had
        an email check at all, every caller (right or wrong "email", since
        there was no such parameter) reached the slow path. This is not
        mitigated here; the intended mitigation is the per_ip Critical
        Operation Rule (see fixtures/critical_operation_rule.json's
        "retry_payment" entries), which bounds how many timing samples a
        single attacker can collect per hour rather than trying to make the
        two paths take equal time.
        """
        from verenigingen.verenigingen_payments.utils.reference_ownership import load_owned_reference

        try:
            if not donation_id:
                frappe.throw(_("Donation ID is required"))

            # The shared ownership rule (#2183): decided from lightweight reads by name BEFORE
            # loading anything, against the donor's live email, so an unknown id and someone
            # else's donation do the same work and fail the same way (#2097). The refusal is a
            # plain ``raise``: frappe.throw would queue its text in message_log, which reaches
            # the Guest.
            donation = load_owned_reference("Donation", donation_id, donor_email)
            donor = frappe.get_doc("Donor", donation.donor)

            # Only allow retry for unpaid donations with payment method Mollie
            if donation.paid:
                frappe.throw(_("This donation has already been paid"))

            # An unpaid donation that already holds a received payment is one whose payment differed
            # from its amount: paying the full amount again would charge the donor twice. Staff settle
            # it by hand (they hold a ToDo for it).
            if any(row.payment_status == "Paid" for row in donation.payments or []):
                raise PaymentAlreadyReceived

            if donation.mode_of_payment != "Mollie":
                frappe.throw(_("Payment retry is only available for Mollie payments"))

            # Prepare form data for retry (similar to original payment creation)
            form_data = {
                "amount": str(donation.amount),
                "currency": "EUR",
                "return_url": f"{frappe.utils.get_url()}/donate?donation_id={donation.name}",
                "donor_name": donor.donor_name,
                "donor_email": donor.donor_email,
                "payment_method": "Mollie",
                "donation_status": donation.status,
            }

            # Process the retry payment using the same method as original submission
            payment_result = self.process_mollie_payment(donation, form_data)

            # If successful, return the payment URL
            if payment_result.get("status") == "redirect_required":
                payment_url = payment_result.get("payment_url") or payment_result.get("checkout_url")
                if payment_url:
                    return payment_url

            # If redirect failed, raise so the except below wraps it consistently
            frappe.throw(_("Failed to create retry payment. Please try again or contact support."))

        except PaymentAlreadyReceived:
            # Raised only after the caller proved ownership of this donation (load_owned_reference),
            # so telling them why does not reveal anything about other donations.
            frappe.throw(_("A payment was already received for this donation. Please contact us."))
        except Exception as e:
            frappe.log_error(
                f"Payment retry error for donation {donation_id}: {str(e)}", "Payment Retry Error"
            )
            frappe.throw(_("Unable to retry payment. Please try again or contact support."))

    def process_mollie_payment(self, donation, form_data):
        """Handle Mollie payment using the enhanced service layer architecture"""
        try:
            from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
                CompletePaymentService,
            )

            donation.mode_of_payment = "Mollie"
            try:
                self._save_donation_as_system_user(
                    donation,
                    "save",
                    "public_donation_payment_update",
                    f"Update donation {donation.name} with Mollie payment method",
                )
            except Exception as e:
                frappe.log_error(
                    f"Failed to update donation with payment method: {str(e)}",
                    "Donation Payment Method Update Error",
                )
                return {
                    "status": "error",
                    "message": _("Failed to process payment method"),
                    "info": _("Please try again or contact support"),
                }

            # Initialize enhanced payment service
            payment_service = CompletePaymentService()

            # Prepare form data for the new service. The token proves to
            # get_context that THIS browser's return trip is for a payment
            # attempt we actually created for this donation (#1018) --
            # without it, donate.py would render amount/date/purpose for
            # anyone who guesses a sequential donation_id.
            return_token = generate_donation_return_token(donation.name)
            payment_form_data = {
                "amount": str(donation.amount),
                "currency": "EUR",
                "return_url": (
                    f"{frappe.utils.get_url()}/donate?donation_id={donation.name}&token={return_token}"
                ),
                "description": f"Donation to {frappe.get_single('Verenigingen Settings').company_name or frappe.get_value('Company', frappe.db.get_single_value('Verenigingen Settings', 'company'), 'company_name') or 'organization'}",
            }

            # Add payment method preference if specified
            if form_data.get("payment_method_preference"):
                payment_form_data["method"] = form_data["payment_method_preference"]

            # Check if this is a recurring donation (subscription)
            is_recurring = form_data.get("donation_status") == "Recurring"

            if is_recurring:
                # For recurring donations, use the dedicated recurring payment method that follows legacy pattern
                payment_form_data.update(
                    {
                        # donate.html posts `donor_email` / `donor_name` (the
                        # form collects input `name=` attributes, and those are
                        # the names). `email`/`first_name`/`last_name` are posted
                        # by nothing -- donate.py puts them in the PAGE CONTEXT to
                        # prefill the fields, which never reaches form_data. So
                        # this built the Mollie customer with an empty email and
                        # an empty name for every recurring donation. Same defect
                        # as the interval below, same file, one loop later.
                        "donor_email": form_data.get("donor_email") or form_data.get("email", ""),
                        "donor_name": (
                            form_data.get("donor_name")
                            or f"{form_data.get('first_name', '')} {form_data.get('last_name', '')}".strip()
                        ),
                        # donate.html posts `subscription_interval` (the hidden input the
                        # frequency buttons write). Reading only `recurring_interval` --
                        # a key nothing sends -- meant every recurring donation fell to
                        # the "1 month" default, so a quarterly or annual donor was
                        # billed monthly. Same precedence as line 210.
                        "subscription_interval": form_data.get("subscription_interval")
                        or form_data.get("recurring_interval", "1 month"),
                        "locale": "nl_NL",
                    }
                )

                # Use the new recurring payment method that creates customer first
                result = payment_service.create_recurring_donation_payment(donation, payment_form_data)
            else:
                # Create single payment using enhanced service
                result = payment_service.create_donation_payment(donation, payment_form_data)

            return result

        except Exception as e:
            frappe.log_error(
                f"Enhanced Mollie payment processing error for donation {donation.name}: {str(e)}\nFull traceback: {frappe.get_traceback()}",
                "Enhanced Mollie Payment Error",
            )
            return {
                "status": "error",
                "message": _("Payment provider temporarily unavailable"),
                "info": _("Please try again later or use a different payment method"),
            }


_service_instance = None


def get_public_donation_service() -> PublicDonationService:
    """Get or create the PublicDonationService singleton."""
    global _service_instance
    if _service_instance is None:
        _service_instance = PublicDonationService()
    return _service_instance
