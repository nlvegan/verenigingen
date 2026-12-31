# Copyright (c) 2025, Vegan Netwerk Nederland and contributors
# For license information, please see license.txt

"""
Ponto Payment Link DocType Controller

Manages incoming payment requests (betaalverzoek) initiated through Ponto.
These are payment requests where customers authorize payments FROM their
bank account TO your organization's account.

Supports:
- One-time payment requests

NOTE: Periodic payment requests (standing orders) are NOT supported by Ponto Connect.
      For recurring payments, use SEPA Direct Debit or Mollie subscriptions.

Workflow:
1. Create payment link (Draft)
2. Submit to create payment initiation request in Ponto API (Pending Authorization)
3. Customer clicks redirect_link and authorizes at their bank (Authorized)
4. Bank executes payment (Executed)

Status Flow:
    Draft -> Pending Authorization -> Authorized -> Executed
                                   -> Rejected (if customer declines)
                                   -> Cancelled (if cancelled before authorization)
                                   -> Expired (if authorization times out)
                                   -> Failed (if execution fails)
"""

from typing import Optional

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import Coalesce
from frappe.utils import get_url

from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.utils.settings_utils import get_payments_settings, payments_settings_unavailable_message
from verenigingen.utils.transaction_errors import atomic_status_transition
from verenigingen.verenigingen_payments.ponto.core.status_maps import is_refused_move, map_link_status
from verenigingen.verenigingen_payments.ponto.core.submitted_rows import (
    LINK_GUARDED_FIELDS,
    PontoSubmitCompensation,
    alert_executed_on_cancelled_row,
    as_system_update,
    as_system_update_from_db,
    persist_cancelled_status,
    refuse_unless_system_update,
)
from verenigingen.verenigingen_payments.ponto.utils.secure_cert_manager import refusal_message_for


class PontoCreateError(frappe.ValidationError):
    """Raised after create_ponto_payment_request has written its own Error Log row (#2182).

    A subclass, so every existing `except frappe.ValidationError` caller still works. Callers
    that would otherwise log the failure again can skip exactly this one.
    """


class PontoPaymentLink(PontoSubmitCompensation, Document):
    """Controller for Ponto Payment Link DocType."""

    PONTO_DELETE_METHOD = "delete_ponto_request"

    def validate(self):
        """Validate payment link before save."""
        self.validate_currency()
        self.validate_amount()
        self.validate_creditor()
        self.validate_periodic_settings()
        self.set_defaults_from_settings()

    def before_submit(self):
        """Create payment initiation request in Ponto API before submit."""
        self.create_ponto_payment_request()

    def before_update_after_submit(self):
        """Only system code may change status / debtor / invoice / entry on a submitted row (#1907)."""
        refuse_unless_system_update(self, LINK_GUARDED_FIELDS)

    def on_cancel(self):
        """Handle cancellation."""
        if self.status == "Pending Authorization" and self.ponto_request_id:
            self.cancel_ponto_request()
        persist_cancelled_status(self)

    def validate_currency(self):
        """Ensure currency is EUR for SEPA payments."""
        if self.currency != "EUR":
            frappe.throw(
                _("Only EUR currency is supported for SEPA payments"),
                title=_("Invalid Currency"),
            )

    def validate_amount(self):
        """Ensure amount is positive."""
        if self.amount <= 0:
            frappe.throw(
                _("Payment amount must be greater than zero"),
                title=_("Invalid Amount"),
            )

    def validate_creditor(self):
        """Validate creditor (receiver) details."""
        if not self.creditor_name:
            frappe.throw(
                _("Creditor name is required"),
                title=_("Missing Creditor Name"),
            )

        if not self.creditor_iban:
            frappe.throw(
                _("Creditor IBAN is required"),
                title=_("Missing IBAN"),
            )

        # Same rule as ING Checkout Mandate: a re-save of a legacy row must not trip on an unchanged IBAN.
        if not (self.is_new() or self.has_value_changed("creditor_iban")):
            return

        # Canonical validator (country length, BBAN shape, mod-97): money is sent to this IBAN (#3900)
        from verenigingen.utils.validation.iban_validator import normalize_iban, validate_iban

        iban = normalize_iban(self.creditor_iban)
        result = validate_iban(iban)
        if not result["valid"]:
            frappe.throw(
                _("Invalid IBAN {0}: {1}").format(self.creditor_iban, result["message"]),
                title=_("Invalid IBAN"),
            )

        # Store normalized IBAN
        self.creditor_iban = iban

    def validate_periodic_settings(self):
        """Block periodic payment settings - not supported by Ponto Connect."""
        if self.payment_type == "Periodic":
            frappe.throw(
                _(
                    "Periodic payments are not supported by Ponto Connect. "
                    "For recurring payments, use SEPA Direct Debit or Mollie subscriptions."
                ),
                title=_("Feature Not Supported"),
            )

    def set_defaults_from_settings(self):
        """Set default values from Verenigingen Payments Settings."""
        if not self.creditor_name or not self.creditor_iban:
            payments_settings = get_payments_settings()
            if not payments_settings:
                # A creditor can only be defaulted from settings; refuse rather than
                # submit a payment link with no creditor (#4165).
                frappe.throw(payments_settings_unavailable_message())

            if not self.creditor_name and payments_settings.company_account_holder:
                self.creditor_name = payments_settings.company_account_holder

            if not self.creditor_iban and payments_settings.company_iban:
                self.creditor_iban = payments_settings.company_iban.replace(" ", "").upper()

    def format_description(self, template: str = None) -> str:
        """
        Format description using template placeholders.

        Available placeholders:
        - MEMBER_ID: Member ID number
        - MEMBER_NAME: Member full name
        - COVERAGE_START: Coverage period start date
        - COVERAGE_END: Coverage period end date

        Args:
            template: Description template (uses settings default if not provided)

        Returns:
            Formatted description string
        """
        if not template:
            settings = get_payments_settings()
            template = (
                settings.ponto_payment_description_template if settings else None
            ) or "Membership dues MEMBER_NAME (MEMBER_ID) - COVERAGE_START to COVERAGE_END"

        result = template

        # Replace MEMBER_ID placeholder
        member_id = ""
        if self.member:
            member_id = frappe.db.get_value("Member", self.member, "member_id") or self.member
        result = result.replace("MEMBER_ID", str(member_id))

        # Replace MEMBER_NAME placeholder
        member_name = ""
        if self.member:
            member_name = frappe.db.get_value("Member", self.member, "full_name") or ""
        result = result.replace("MEMBER_NAME", member_name)

        # Replace coverage date placeholders from Sales Invoice
        coverage_start = ""
        coverage_end = ""
        if self.sales_invoice:
            invoice_data = frappe.db.get_value(
                "Sales Invoice",
                self.sales_invoice,
                ["from_date", "to_date"],
                as_dict=True,
            )
            if invoice_data:
                if invoice_data.from_date:
                    coverage_start = frappe.utils.formatdate(invoice_data.from_date, "dd-MM-yyyy")
                if invoice_data.to_date:
                    coverage_end = frappe.utils.formatdate(invoice_data.to_date, "dd-MM-yyyy")

        result = result.replace("COVERAGE_START", coverage_start)
        result = result.replace("COVERAGE_END", coverage_end)

        return result.strip()

    def create_ponto_payment_request(self):
        """
        Create payment initiation request in Ponto API.

        Called during submit. Updates document with Ponto request ID
        and redirect link for customer authorization.
        """
        from verenigingen.verenigingen_payments.ponto.clients.betaalverzoek_client import (
            get_betaalverzoek_client,
        )

        # Format description using template
        formatted_description = self.description
        if self.member or self.sales_invoice:
            formatted_description = self.format_description(self.description)

        # Build redirect URI for callback
        # The cancel_token proves, on the guest-reachable callback, that an
        # `error=access_denied` comes from the browser we sent to Ponto (#1815).
        from verenigingen.utils.security.guest_return_tokens import generate_guest_return_token
        from verenigingen.verenigingen_payments.ponto.api.betaalverzoek_callback import (
            CANCEL_TOKEN_PURPOSE,
            RETURN_PROOF_PURPOSE,
            build_return_url,
        )

        cancel_token = generate_guest_return_token(CANCEL_TOKEN_PURPOSE, self.name)
        # A separate proof (#1833): without it payment_link_callback will not hand out the
        # payment_success token for this link.
        return_proof = generate_guest_return_token(RETURN_PROOF_PURPOSE, self.name)
        # The short guest route, not /api/method/...: Ponto rejects a redirectUri over 255
        # characters and the long path with both 64-hex tokens was 313 on veg11.
        callback_url = build_return_url(self.name, cancel_token, return_proof)

        try:
            client = get_betaalverzoek_client()

            # Create one-time payment request (periodic not supported by Ponto Connect)
            result = client.create_payment_request(
                amount=float(self.amount),
                creditor_name=self.creditor_name,
                creditor_iban=self.creditor_iban,
                remittance_info=formatted_description,
                redirect_uri=callback_url,
                end_to_end_id=self.name,
            )

            # Update document with Ponto response
            self.ponto_request_id = result.id
            self.flags.ponto_created_id = result.id  # _submit deletes it if the save fails (#2294)
            self.redirect_link = result.redirect_link
            self.status = "Pending Authorization"

            frappe.msgprint(
                _(
                    "Payment link created. Share the authorization link with the customer, "
                    "or use the payment link page."
                ),
                indicator="blue",
                alert=True,
            )

        except Exception as e:
            frappe.log_error(
                title=f"Ponto payment link creation failed: {self.name}",
                message=str(e),
            )
            frappe.throw(
                refusal_message_for(e, _("Failed to create payment link in Ponto: {0}").format(str(e))),
                title=_("Ponto API Error"),
                exc=PontoCreateError,
            )

    def cancel_ponto_request(self):
        """
        Cancel/delete payment request in Ponto API.

        Only works for unauthorized requests.
        """
        if not self.ponto_request_id:
            return

        try:
            self.delete_ponto_request()
            frappe.logger().info(f"Cancelled Ponto payment request {self.ponto_request_id}")
        except Exception as e:
            frappe.logger().warning(f"Failed to cancel Ponto payment request {self.ponto_request_id}: {e}")
            # Don't throw - the request may already be authorized or executed

    def delete_ponto_request(self):
        """The Ponto delete call itself; raises on failure (on_cancel swallows, the failed-submit
        compensation reports it, #2294)."""
        from verenigingen.verenigingen_payments.ponto.clients.betaalverzoek_client import (
            get_betaalverzoek_client,
        )

        get_betaalverzoek_client().delete_payment_request(self.ponto_request_id)

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.FINANCIAL)
    @as_system_update_from_db  # whitelisted: never trust the client-built document (#1907)
    def refresh_status(self):
        """
        Refresh payment link status from Ponto API.

        Called from UI button or scheduled job.
        """
        if not self.ponto_request_id:
            frappe.throw(
                _("No Ponto request ID to refresh"),
                title=_("Cannot Refresh"),
            )

        from verenigingen.verenigingen_payments.ponto.clients.betaalverzoek_client import (
            get_betaalverzoek_client,
        )

        try:
            client = get_betaalverzoek_client()
            request = client.get_payment_request(self.ponto_request_id)

            # Map Ponto status to our status. Shared with the webhook (#1835).
            # Ponto API doesn't return a 'status' field here - betaalverzoek_client.
            # from_api_response() infers "pending"/"signed"/"closed" from
            # signedAt/closedAt. "closed" is that client's own marker, not a Ponto
            # status, and closedAt also covers rejected/expired requests, so it is
            # deliberately NOT in the shared map: it maps to None and the status stays
            # as is until the webhook or a later poll reports the real outcome. It must
            # never mean Executed, which books a Payment Entry (#1840, maintainer ruling
            # 2026-10-31). Unmapped keeps the current status; a backward move is refused.
            new_status = map_link_status((request.status or "").lower()) or self.status
            if new_status == "Executed" and alert_executed_on_cancelled_row(self, self.ponto_request_id):
                return {"status": self.status}  # cancelled row: finance alerted, doc untouched (#1848)
            if self._executed_blocked_by_payment_entry(new_status):
                return {"status": self.status}  # booked or ambiguous: doc untouched (#4711)
            if is_refused_move(self.status, new_status):
                new_status = self.status

            if new_status != self.status:
                # Status + Payment Entry are one atomic unit -- #1362 (the
                # #1288/#1323 class). This cannot rely on the CALLER propagating
                # the exception: both real callers of refresh_status()
                # (ponto_api_debug.py's refresh_payment_link_status and
                # betaalverzoek_callback.py's customer-facing redirect) catch
                # Exception here and do NOT re-raise, so Frappe's request-level
                # rollback never fires. atomic_status_transition() takes a
                # savepoint HERE instead, inside this method: on any failure it
                # rolls the status write back to how the document was before
                # this call, and the exception still propagates so a caller that
                # DOES check (the per-link savepoint in webhook_handlers.
                # _update_payment_link_status(), or this method's own outer
                # try/except) also sees the failure. A retry re-enters this same
                # "new_status != self.status" gate, and
                # process_payment_received()'s own "already have
                # self.payment_entry" guard still applies -- so a retry cannot
                # double-create a Payment Entry for a prior COMMITTED success.
                with atomic_status_transition("ppl_status_pe"):
                    self.status = new_status
                    self.save()

                    # If executed, create Payment Entry
                    if new_status == "Executed":
                        self.process_payment_received()

                frappe.msgprint(
                    _("Status updated to {0}").format(new_status),
                    indicator="green",
                    alert=True,
                )

            # Update debtor info if available
            if hasattr(request, "debtor_name") and request.debtor_name:
                self.debtor_name = request.debtor_name
            if hasattr(request, "debtor_iban") and request.debtor_iban:
                self.debtor_iban = request.debtor_iban
            if hasattr(request, "debtor_bank") and request.debtor_bank:
                self.debtor_bank = request.debtor_bank

            self.save()

            return {"status": new_status}

        except Exception as e:
            frappe.log_error(
                title=f"Ponto payment link status refresh failed: {self.name}",
                message=str(e),
            )
            frappe.throw(
                _("Failed to refresh status: {0}").format(str(e)),
                title=_("API Error"),
            )

    @as_system_update
    def process_payment_received(self):
        """
        Process received payment.

        Delegates to the single Ponto Payment Entry creator rather than building one
        here. This method previously hand-rolled a Payment Entry and set
        paid_from_account_currency / paid_to_account_currency but never paid_from /
        paid_to, so every insert raised MandatoryError and was swallowed by its own
        `except` - it has never successfully created an entry. Because it therefore
        never set `self.payment_entry`, the webhook's `not doc.payment_entry` retry
        guard could not latch, which is one of the routes by which the same payment
        could be posted twice.

        It also keyed reference_no on `self.name` while the webhook path keys on
        `ponto_request_id`, so the two creators were mutually invisible for idempotency.
        There is now one creator and one key.
        """
        if self.payment_entry:
            return  # Already processed

        if not self.sales_invoice:
            # Nothing to allocate against. The webhook path records an Error Log for the
            # unmatched case; here the caller is interactive, so a message is enough.
            frappe.logger().warning(
                f"Ponto Payment Link {self.name} has no linked Sales Invoice - " f"no Payment Entry created"
            )
            return

        # Function-local to keep controller import cost down. There is no import cycle:
        # the service reaches this DocType only through frappe.get_doc, a runtime lookup.
        from verenigingen.verenigingen_payments.ponto.services.payment_entry_service import (
            create_ponto_payment_entry,
        )

        if self._link_existing_payment_entry():
            return

        pe_name = create_ponto_payment_entry(self, self.sales_invoice)
        if not pe_name:
            return

        self.payment_entry = pe_name
        # Security: reached from a verified webhook as well as from the desk; the link
        # write must not be refused, or the retry guard never latches.
        self.save(ignore_permissions=True)
        frappe.logger().info(f"Created Payment Entry {pe_name} for Ponto Payment Link {self.name}")

    def _executed_blocked_by_payment_entry(self, new_status) -> bool:
        """Ponto says EXECUTED and a Payment Entry already exists for this link: the same guard
        the Ponto Payment Request has (#4711). True = leave the document as it is (already
        booked by another path, or ambiguous and staff alerted); decided BEFORE the status moves,
        like the request's, so no raise rolls the alert back."""
        if new_status != "Executed" or self.status == "Executed" or self.payment_entry:
            return False
        from verenigingen.verenigingen_payments.ponto.services.payment_entry_service import (
            alert_if_link_executed_blocked,
        )

        return alert_if_link_executed_blocked(self)

    def _link_existing_payment_entry(self) -> bool:
        """Point this link at the Payment Entry that already settles it instead of booking
        another (#4711). Ambiguous entries were alerted before the status moved
        (``_executed_blocked_by_payment_entry``); meeting one here means a race, so it is
        refused rather than booked beside. Runs before the outstanding-amount check so a link
        whose entry already settled the invoice still ends with its entry."""
        from verenigingen.verenigingen_payments.ponto.services.payment_entry_service import (
            link_payment_entry_verdict,
        )

        verdict = link_payment_entry_verdict(self)
        if verdict.action == "none":
            return False
        if verdict.action == "conflict":
            frappe.throw(
                _(
                    "Payment Entry {0} already carries {1} as its Reference No but conflicts: {2}. "
                    "Not booking again; correct or cancel it first."
                ).format(", ".join(verdict.entries), self.name, verdict.reason),
                title=_("Payment Entry Conflict"),
            )
        self.payment_entry = verdict.entries[0]
        # Security: reached from a verified webhook as well as from the desk; the link write must
        # not be refused, or the retry guard never latches (same as process_payment_received).
        self.save(ignore_permissions=True)
        frappe.logger().info(f"Linked existing Payment Entry {self.payment_entry} to {self.name}")
        return True

    @as_system_update
    def update_status_from_webhook(self, new_status: str, debtor_info: dict = None):
        """
        Update status from webhook event.

        Args:
            new_status: New status value
            debtor_info: Optional dict with debtor details from webhook

        Returns:
            True if the status moved; False if it already was ``new_status`` or
            the move was refused (see ``is_refused_move``).

            The webhook handlers do NOT read this value: they decide moved or
            refused from ``doc.status`` after the call, because existing tests
            stub this method (returning None). Only tests read the return value. A refused move also
            drops ``debtor_info``.
        """
        if new_status == "Executed" and alert_executed_on_cancelled_row(self, self.ponto_request_id):
            return False  # cancelled row: finance alerted, doc untouched (#1848)

        if self._executed_blocked_by_payment_entry(new_status):
            return False  # booked or ambiguous: doc untouched (#4711)

        if new_status == self.status or is_refused_move(self.status, new_status):
            return False

        # Status + Payment Entry are one atomic unit -- #1362 (#1288/#1323
        # class). See refresh_status()'s identical
        # `with atomic_status_transition(...)` block above for why: this
        # call is already wrapped in a per-link savepoint one layer up
        # (webhook_handlers._update_payment_link_status()), but this
        # method's own boundary is what protects it if that ever changes or
        # a future caller does not wrap it.
        with atomic_status_transition("ppl_status_pe"):
            self.status = new_status

            # Update debtor info if provided
            if debtor_info:
                if debtor_info.get("name"):
                    self.debtor_name = debtor_info["name"]
                if debtor_info.get("iban"):
                    self.debtor_iban = debtor_info["iban"]
                if debtor_info.get("bank"):
                    self.debtor_bank = debtor_info["bank"]

            frappe.logger("security").info(
                f"Webhook status update: Ponto Payment Link {self.name} "
                f"status changed from {frappe.db.get_value('Ponto Payment Link', self.name, 'status')} "
                f"to {new_status} (debtor: {debtor_info.get('name') if debtor_info else 'N/A'})"
            )
            # Security: Webhook callback with signature verification - only updates status on existing doc
            self.save(ignore_permissions=True)

            if new_status == "Executed":
                self.process_payment_received()

        frappe.logger().info(f"Ponto Payment Link {self.name} status updated to {new_status} via webhook")
        return True

    def increment_payment_count(self):
        """Increment total payments collected for periodic payments."""
        if self.payment_type == "Periodic":
            # total_payments_collected is not allow_on_submit, so saving the submitted row refuses
            # it (#2974); and Select validation refuses a stored "Periodic" first. Write the column
            # alone: no document hooks run, so the #1907 guard is not consulted (it guards only
            # status/entry/invoice/debtor, never this counter). An SQL increment, not a
            # read-modify-write, so two webhook deliveries racing both count. `modified` is left
            # alone so the caller's in-memory doc can still be saved afterwards.
            link = frappe.qb.DocType(self.doctype)
            (
                frappe.qb.update(link)
                .set(link.total_payments_collected, Coalesce(link.total_payments_collected, 0) + 1)
                .where(link.name == self.name)
                .run()
            )
            self.total_payments_collected = frappe.db.get_value(
                self.doctype, self.name, "total_payments_collected"
            )

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.FINANCIAL)
    def get_payment_url(self):
        """
        Get the customer-facing payment URL.

        Returns a URL that can be shared with the customer to initiate payment.

        Embeds an HMAC proof (#1053) since /ponto_pay's `id` query param is a
        small sequential, guessable counter and the page has no session to
        check ownership against.

        Note: this previously returned `/ponto-pay/{name}` (a hyphenated path
        segment) with no route rule to serve it -- confirmed via
        PathResolver on test_site_5 that this 404s, since the page is only
        registered at the underscored `/ponto_pay` route and reads its id
        from the `id` query param, not a path segment. Fixed here alongside
        the token, since a token embedded in an unreachable URL fixes
        nothing; filed separately (see PR description) as its own
        pre-existing-bug finding.
        """
        from verenigingen.templates.pages.ponto_pay import PONTO_PAY_TOKEN_PURPOSE
        from verenigingen.utils.security.guest_return_tokens import generate_guest_return_token

        token = generate_guest_return_token(PONTO_PAY_TOKEN_PURPOSE, self.name)
        return get_url(f"/ponto_pay?id={self.name}&token={token}")

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.FINANCIAL)
    def send_payment_link(self, email: str = None):
        """
        Send the payment link to the customer via email.

        Args:
            email: Email address to send to (uses member email if not provided)
        """
        if not email:
            email = self._stored_member_email()

        if not email:
            frappe.throw(
                _("No email address provided"),
                title=_("Cannot Send"),
            )

        payment_url = self.redirect_link or self.get_payment_url()

        # Send email using EmailService for UI-controllable notifications
        from verenigingen.services.communication.email_service import get_email_service

        email_service = get_email_service()
        context = {
            "member_name": "Dear Customer",
            "notification_message": f"You have received a payment request for {self.amount} EUR.",
            "payment_reference": self.name,
            "amount": f"€{self.amount}",
            "payment_date": str(frappe.utils.today()),
            "payment_method": "Ponto Payment Link",
            "action_required": f"Description: {self.description}\n\nPlease click the following link to authorize the payment:\n{payment_url}",
            "next_steps": f"This payment request was created by {self.creditor_name}.",
            "company": self.creditor_name,
        }

        result = email_service.send_templated_email(
            template_name="payment_notification",
            recipients=[email],
            context=context,
            subject_override=_("Payment Request - {0}").format(self.creditor_name),
            reference_doctype=self.doctype,
            reference_name=self.name,
            notification_key="ponto_payment_link_request",
        )

        # A skipped (disabled key, cooldown, opt-out) or failed mail queued nothing (#2178)
        if not result.success or result.skip_reason:
            frappe.throw(
                _("Payment link was not sent to {0}: {1}").format(
                    email, result.skip_reason or result.error_message or _("email not queued")
                ),
                title=_("Cannot Send"),
            )

        frappe.msgprint(
            _("Payment link sent to {0}").format(email),
            indicator="green",
            alert=True,
        )

    def _stored_member_email(self):
        """The address of the member on the stored link, for a caller who may read that member."""
        member = frappe.db.get_value(self.doctype, self.name, "member")
        if not member or not frappe.db.exists("Member", member):
            return None
        if not frappe.has_permission("Member", "read", doc=member):
            return None
        return frappe.db.get_value("Member", member, "email")
