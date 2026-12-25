# Copyright (c) 2025, Vegan Netwerk Nederland and contributors
# For license information, please see license.txt

"""
Ponto Payment Request DocType Controller

Manages SEPA payment requests initiated through Ponto.

Workflow:
1. Create payment request (Draft)
2. Submit to create payment in Ponto API (Pending)
3. User signs payment in Ponto portal (Signed)
4. Bank executes payment (Executed)

Status Flow:
    Draft -> Pending -> Signed -> Executed
                    -> Rejected (if signing fails)
                    -> Cancelled (if cancelled before signing)
                    -> Failed (if execution fails)
                    -> Expired (if Ponto reports the request expired)
"""

from datetime import date
from typing import Optional

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.utils.transaction_errors import atomic_status_transition, insert_and_submit_atomically
from verenigingen.verenigingen_payments.ponto.core.status_maps import is_refused_move, map_request_status
from verenigingen.verenigingen_payments.ponto.core.submitted_rows import (
    REQUEST_GUARDED_FIELDS,
    PontoSubmitCompensation,
    alert_executed_on_cancelled_row,
    alert_executed_unbookable,
    alert_payment_entry_conflict,
    as_system_update,
    as_system_update_from_db,
    persist_cancelled_status,
    refuse_unless_system_update,
)
from verenigingen.verenigingen_payments.ponto.utils.secure_cert_manager import refusal_message_for


class PontoPaymentRequest(PontoSubmitCompensation, Document):
    """Controller for Ponto Payment Request DocType."""

    PONTO_DELETE_METHOD = "delete_ponto_payment"

    def validate(self):
        """Validate payment request before save."""
        self.validate_currency()
        self.validate_amount()
        self.validate_iban()
        self.set_ponto_account_name()

    def before_submit(self):
        """Validate Payment Entry prerequisites, then create the payment in Ponto.

        The check runs BEFORE create_ponto_payment() calls the real Ponto API
        and moves real money -- #1379. ``reference_doctype``/``reference_name``
        are not ``allow_on_submit``, so once this document is submitted a
        missing/unresolvable reference can never be corrected on it again: the
        first (and only) safe point to refuse is here, before submission.
        """
        self._validate_payment_entry_prerequisites()
        self.create_ponto_payment()

    def before_update_after_submit(self):
        """Only system code may change status / payment_entry on a submitted row (#1907)."""
        refuse_unless_system_update(self, REQUEST_GUARDED_FIELDS)

    def on_cancel(self):
        """Handle cancellation."""
        if self.status == "Pending" and self.ponto_payment_id:
            self.cancel_ponto_payment()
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

    def validate_iban(self):
        """Basic IBAN validation."""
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

    def set_ponto_account_name(self):
        """Set the Ponto account display name from settings."""
        if self.ponto_account and not self.ponto_account_name:
            settings = frappe.get_single("Ponto Settings")
            for mapping in settings.bank_account_mappings:
                if mapping.ponto_account_id == self.ponto_account:
                    self.ponto_account_name = mapping.ponto_account_name or mapping.ponto_iban
                    break

    def _default_redirect_uri(self):
        """Our callback URL, carrying the cancel_token that proves, on the guest-reachable
        callback, that an `error=access_denied` comes from the browser we sent to Ponto
        (#1815). A custom redirect_uri replaces our callback, so it carries none."""
        from verenigingen.utils.security.guest_return_tokens import generate_guest_return_token
        from verenigingen.verenigingen_payments.ponto.api.payment_callback import (
            CANCEL_TOKEN_PURPOSE,
            build_request_return_url,
        )

        cancel_token = generate_guest_return_token(CANCEL_TOKEN_PURPOSE, self.name)
        # The short guest route (#2274): the /api/method/... form named the module, not its
        # function, and was too long for Ponto's 255-character redirectUri limit.
        return build_request_return_url(self.name, cancel_token)

    def create_ponto_payment(self):
        """
        Create payment request in Ponto API.

        Called during submit. Updates document with Ponto payment ID
        and redirect link for authorization.
        """
        from verenigingen.verenigingen_payments.ponto.clients.payment_client import get_payment_client

        # Build redirect URI for callback
        redirect_uri = self.redirect_uri or self._default_redirect_uri()

        # Parse execution date if set
        exec_date = None
        if self.requested_execution_date:
            exec_date = self.requested_execution_date

        try:
            client = get_payment_client()
            created = client.create_payment(
                account_id=self.ponto_account,
                amount=float(self.amount),
                currency=self.currency,
                creditor_name=self.creditor_name,
                creditor_iban=self.creditor_iban,
                remittance_info=self.remittance_info,
                redirect_uri=redirect_uri,
                creditor_bic=self.creditor_bic or None,
                requested_execution_date=exec_date,
                end_to_end_id=self.name,
            )

            # Update document with Ponto response
            self.ponto_payment_id = created.id
            self.flags.ponto_created_id = created.id  # _submit deletes it if the save fails (#2294)
            self.redirect_link = created.redirect_link
            self.status = "Pending"

            frappe.msgprint(
                _("Payment request created in Ponto. " "Click the authorization link to sign the payment."),
                indicator="blue",
                alert=True,
            )

        except Exception as e:
            frappe.log_error(
                title=f"Ponto payment creation failed: {self.name}",
                message=str(e),
            )
            frappe.throw(
                refusal_message_for(e, _("Failed to create payment in Ponto: {0}").format(str(e))),
                title=_("Ponto API Error"),
            )

    def cancel_ponto_payment(self):
        """
        Cancel/delete payment request in Ponto API.

        Only works for unsigned payments.
        """
        if not self.ponto_payment_id:
            return

        try:
            self.delete_ponto_payment()
            frappe.logger().info(f"Cancelled Ponto payment {self.ponto_payment_id}")
        except Exception as e:
            frappe.logger().warning(f"Failed to cancel Ponto payment {self.ponto_payment_id}: {e}")
            # Don't throw - the payment may already be signed or executed

    def delete_ponto_payment(self):
        """The Ponto delete call itself; raises on failure (on_cancel swallows, the failed-submit
        compensation reports it, #2294)."""
        from verenigingen.verenigingen_payments.ponto.clients.payment_client import get_payment_client

        get_payment_client().delete_payment(
            account_id=self.ponto_account,
            payment_id=self.ponto_payment_id,
        )

    @frappe.whitelist()
    @high_security_api(operation_type=OperationType.FINANCIAL)
    @as_system_update_from_db  # whitelisted: never trust the client-built document (#1907)
    def refresh_status(self):
        """
        Refresh payment status from Ponto API.

        Called from UI button or scheduled job.
        """
        if not self.ponto_payment_id:
            frappe.throw(
                _("No Ponto payment ID to refresh"),
                title=_("Cannot Refresh"),
            )

        from verenigingen.verenigingen_payments.ponto.clients.payment_client import get_payment_client

        try:
            client = get_payment_client()
            payment = client.get_payment(
                account_id=self.ponto_account,
                payment_id=self.ponto_payment_id,
            )

            # Map Ponto status to our status. Shared with the webhook (#1835).
            # Unmapped keeps the current status; a backward move is refused.
            new_status = map_request_status(payment.status) or self.status
            if new_status == "Executed" and alert_executed_on_cancelled_row(self, self.ponto_payment_id):
                return {"status": self.status}  # cancelled row: finance alerted, doc untouched (#1848)
            if new_status == "Executed" and self.status != "Executed" and self._alert_if_executed_blocked():
                return {"status": self.status}  # blocked: staff alerted, doc untouched (#2125)
            if is_refused_move(self.status, new_status):
                new_status = self.status

            if new_status != self.status:
                # Status + Payment Entry are one atomic unit -- #1323, the #1288
                # class of defect. This used to persist the new status (e.g.
                # "Executed") BEFORE calling create_payment_entry(), which then
                # swallowed its own exception, leaving the request permanently
                # stuck "Executed" with no Payment Entry and no automatic retry.
                # atomic_status_transition() takes a savepoint here: on any
                # failure both this status write and the Payment Entry attempt
                # roll back together, and the exception propagates so the caller
                # (the outer try/except below, or the per-row savepoint in
                # webhook_handlers.handle_payment_request_closed()) sees the
                # failure and can retry. A retry re-enters this same
                # "new_status != self.status" gate, and create_payment_entry()'s
                # own "already have self.payment_entry" guard still applies -- so
                # a retry cannot double-create a Payment Entry for a prior
                # COMMITTED success.
                with atomic_status_transition("ppr_status_pe"):
                    self.status = new_status
                    self.save()

                    # If executed, create Payment Entry
                    if new_status == "Executed":
                        self.create_payment_entry()

                frappe.msgprint(
                    _("Status updated to {0}").format(new_status),
                    indicator="green",
                    alert=True,
                )

            return {"status": new_status}

        except Exception as e:
            frappe.log_error(
                title=f"Ponto status refresh failed: {self.name}",
                message=str(e),
            )
            frappe.throw(
                _("Failed to refresh status: {0}").format(str(e)),
                title=_("API Error"),
            )

    def _validate_payment_entry_prerequisites(self):
        """
        Resolve, and RAISE on, everything create_payment_entry() needs to post a
        real Payment Entry: the Bank Account the Ponto account is mapped to, its
        Company, its linked GL Account, and a resolvable reference party.

        Called from two places:

        - before_submit(), so a misconfigured request is refused BEFORE
          create_ponto_payment() calls the real Ponto API and moves real money
          -- #1379. This is what makes the reference-party guard fixable: once
          submitted, reference_doctype/reference_name cannot be edited (not
          allow_on_submit), so that guard would otherwise only ever be reached
          AFTER money has already moved, with no way left to correct it.
        - create_payment_entry() itself, since Ponto Settings/Bank Account can
          still change between submit and execution.

        Every guard below RAISES rather than logging-and-returning (#1323
        review finding): each one runs inside the caller's
        ``atomic_status_transition(...)`` savepoint (transaction_errors.py), and
        a plain ``return`` exits that ``with`` block normally, releasing the
        savepoint -- so "Executed" was committed with no Payment Entry and no
        error trail for exactly the four misconfigurations this method already
        knew how to detect. `frappe.logger().warning()` in particular writes to
        a rotating file handler nothing in CI reads (see CLAUDE.md's "Known
        traps"), so this was invisible even to a diligent operator.

        Returns:
            (bank_account, company, paid_from, party_type, party)
        """
        # Get company and bank account from Ponto settings
        settings = frappe.get_single("Ponto Settings")
        bank_account = None
        for mapping in settings.bank_account_mappings:
            if mapping.ponto_account_id == self.ponto_account:
                self._refuse_unusable_mapping(mapping)
                bank_account = mapping.bank_account
                break

        if not bank_account:
            frappe.throw(
                _(
                    "No bank account is mapped for Ponto account {0} in Ponto Settings. "
                    "Configure a bank account mapping before this payment can be recorded."
                ).format(self.ponto_account),
                title=_("Ponto Account Not Mapped"),
            )

        # Get company from bank account
        company = frappe.db.get_value("Bank Account", bank_account, "company")
        if not company:
            frappe.throw(
                _(
                    "Bank Account {0} (mapped to Ponto account {1}) has no Company set. "
                    "Cannot create a Payment Entry without a company."
                ).format(bank_account, self.ponto_account),
                title=_("Bank Account Misconfigured"),
            )

        # paid_from: the GL account behind the Ponto-mapped Bank Account this SEPA
        # payment is debited from. `bank_account` above is a reconciliation-only
        # Link(Bank Account) field on Payment Entry -- it is NOT paid_from, which is
        # a Link(Account) -- #1200.
        paid_from = frappe.db.get_value("Bank Account", bank_account, "account")
        if not paid_from:
            frappe.throw(
                _(
                    "Bank Account {0} (mapped to Ponto account {1}) has no linked GL Account. "
                    "Cannot create a Payment Entry without one."
                ).format(bank_account, self.ponto_account),
                title=_("Bank Account Misconfigured"),
            )

        # Determine party type and party from reference
        party_type = None
        party = None

        if self.reference_doctype and self.reference_name:
            if self.reference_doctype == "Supplier":
                party_type = "Supplier"
                party = self.reference_name
            elif self.reference_doctype == "Employee":
                party_type = "Employee"
                party = self.reference_name
            # Could add more mappings as needed

        # paid_to (resolved by the caller): for payment_type "Pay", ERPNext needs
        # the PARTY's own Payable/Advance account (Payment Entry.
        # setup_party_account_field: for Pay, party_account = paid_to) -- #1200,
        # the same missing-field shape as #906. Without a party there is no
        # established account to post the other side of this SEPA payment to --
        # refuse rather than guess, matching the no-bank_account / no-company
        # guards above.
        if not (party_type and party):
            frappe.throw(
                _(
                    "Ponto Payment Request {0} has no reference Supplier or Employee, so no "
                    "payable account can be resolved for the Payment Entry."
                ).format(self.name),
                title=_("No Reference Party"),
            )

        return bank_account, company, paid_from, party_type, party

    def _alert_if_executed_unbookable(self) -> bool:
        """Ponto says EXECUTED but this request's mapping is paused or disabled (#2125).

        The Payment Entry would book against a shared or wrong-currency GL, so it is refused,
        but the money has moved: tell staff ONCE, naming the row and amount, and leave the
        row untouched (not Executed, not Paid, no Payment Entry). Returns True if handled.

        Alerts and returns instead of raising, like the #1848 cancelled-row alert: a raise
        would be rolled back by the caller's savepoint together with the Notification Log,
        and the hourly poll would write a new Error Log row every hour. A mapping that is
        simply missing still falls through to the prerequisites' own error.
        """
        from verenigingen.verenigingen_payments.ponto.services.configuration_service import (
            PontoConfigurationService,
        )

        settings = frappe.get_single("Ponto Settings")
        mapping = next(
            (m for m in settings.bank_account_mappings if m.ponto_account_id == self.ponto_account), None
        )
        if not mapping or (mapping.get("enabled") and mapping.get("sync_status") != "Paused"):
            return False
        alert_executed_unbookable(self, PontoConfigurationService.unusable_reason(mapping))
        return True

    def _refuse_unusable_mapping(self, mapping):
        """A paused (or disabled) account's Bank Account may be shared or in the wrong currency:
        never book a Payment Entry against it (#2125). Names the pause reason."""
        from verenigingen.verenigingen_payments.ponto.services.configuration_service import (
            PontoConfigurationService,
        )

        if mapping.get("sync_status") == "Paused" or not mapping.get("enabled"):
            frappe.throw(
                _("Ponto account {0} cannot be used: {1}").format(
                    self.ponto_account, PontoConfigurationService.unusable_reason(mapping)
                ),
                title=_("Ponto Account Paused"),
            )

    def _alert_if_executed_blocked(self) -> bool:
        """Paused mapping, or an ambiguous Payment Entry situation: alert staff, change nothing."""
        return self._alert_if_executed_unbookable() or self._alert_if_payment_entry_conflict()

    def _alert_if_payment_entry_conflict(self) -> bool:
        """Ponto says EXECUTED and a same-Reference Payment Entry makes booking ambiguous (#2125).

        Decided BEFORE the status moves, like the paused-mapping alert: a raise (or a return
        inside the caller's savepoint) would roll the alert back or leave the row Executed with
        no Payment Entry, and the hourly poll would write Error Log rows forever. Prerequisites
        that cannot be resolved fall through to their own error."""
        if self.payment_entry:
            return False
        logged = len(frappe.local.message_log)
        try:
            _, company, paid_from, party_type, party = self._validate_payment_entry_prerequisites()
        except frappe.ValidationError:
            del frappe.local.message_log[logged:]
            return False
        verdict = self._payment_entry_verdict(party, company, paid_from, party_type)
        if verdict.action != "conflict":
            return False
        alert_payment_entry_conflict(self, verdict.reason, verdict.entries)
        return True

    def _payment_entry_verdict(self, party, company, paid_from, party_type):
        """Classify the Payment Entries that carry this request as Reference No (cancelled ones
        are ignored): ``none`` (book), ``link`` (one matching submitted entry) or ``conflict``."""
        entries = frappe.get_all(
            "Payment Entry",
            filters={"reference_no": self.name, "docstatus": ["in", [0, 1]]},
            fields=[
                "name",
                "docstatus",
                "party_type",
                "party",
                "paid_from",
                "paid_amount",
                "payment_type",
                "company",
                "paid_from_account_currency",
            ],
            order_by="creation asc, name asc",
        )
        names = [e.name for e in entries]
        if not entries:
            return frappe._dict(action="none", entries=[])
        drafts = [e.name for e in entries if e.docstatus == 0]
        if drafts:
            return frappe._dict(
                action="conflict",
                entries=names,
                reason=_(
                    "a draft Payment Entry carries this request as its Reference No; booking "
                    "beside it would double-book once the draft is submitted"
                ),
            )
        if len(entries) > 1:
            return frappe._dict(
                action="conflict",
                entries=names,
                reason=_("more than one submitted Payment Entry carries this request as its Reference No"),
            )
        e = entries[0]
        if (
            e.party_type != party_type
            or e.party != party
            or e.paid_from != paid_from
            or flt(e.paid_amount) != flt(self.amount)
            or e.payment_type != "Pay"
            or e.company != company
            or e.paid_from_account_currency != self.currency
        ):
            return frappe._dict(
                action="conflict",
                entries=names,
                reason=_(
                    "the Payment Entry carrying this request as its Reference No differs in "
                    "party, paying bank account, amount, payment type, company or currency"
                ),
            )
        return frappe._dict(action="link", entries=names)

    def _link_existing_payment_entry(self, party, company, paid_from, party_type) -> bool:
        """Link, instead of booking again, a submitted Payment Entry that already carries this
        request as its Reference No (#2125).

        An executed payment on a paused account is not booked; staff may book it by hand while
        it is blocked. Once the pause clears, the next refresh would book it a second time.
        Linking is right when it matches exactly. Anything ambiguous was alerted before the
        status moved (``_alert_if_payment_entry_conflict``); reaching it here means a race, so
        it is refused rather than booked beside.
        """
        verdict = self._payment_entry_verdict(party, company, paid_from, party_type)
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
        self.save()
        frappe.logger().info(
            f"Linked existing Payment Entry {self.payment_entry} to Ponto payment {self.name}"
        )
        return True

    @as_system_update
    def create_payment_entry(self):
        """
        Create Payment Entry when payment is executed.

        Links the Payment Entry to this Ponto Payment Request.

        ``if self.payment_entry: return`` immediately below is a genuine
        idempotency no-op (already succeeded), not a misconfiguration, and
        stays a silent return. Every other prerequisite is validated (and
        raises on failure) in _validate_payment_entry_prerequisites().
        """
        if self.payment_entry:
            return  # Already created

        bank_account, company, paid_from, party_type, party = self._validate_payment_entry_prerequisites()

        if self._link_existing_payment_entry(party, company, paid_from, party_type):
            return

        from erpnext.accounts.party import get_party_account

        paid_to = get_party_account(party_type, party, company)

        # Create Payment Entry. Does NOT swallow its own exception (#1323, the
        # #1288 class): a caller (refresh_status(), update_status_from_webhook())
        # must see a failure here so its own atomic_status_transition() savepoint
        # can roll back the status mutation it made just before this call --
        # logging and returning silently left the request stuck "Executed" with
        # no Payment Entry and no retry.
        pe = frappe.new_doc("Payment Entry")
        pe.payment_type = "Pay"
        pe.company = company
        pe.party_type = party_type
        pe.party = party
        pe.paid_from = paid_from
        pe.paid_to = paid_to
        pe.mode_of_payment = "Bank Transfer"
        pe.paid_from_account_currency = self.currency
        pe.paid_to_account_currency = self.currency
        pe.paid_amount = self.amount
        pe.received_amount = self.amount
        pe.reference_no = self.name
        pe.reference_date = frappe.utils.today()
        pe.bank_account = bank_account

        insert_and_submit_atomically(pe)

        self.payment_entry = pe.name
        self.save()

        frappe.logger().info(f"Created Payment Entry {pe.name} for Ponto payment {self.name}")

    @as_system_update
    def update_status_from_webhook(self, new_status: str):
        """
        Update status from webhook event.

        Args:
            new_status: New status value

        Returns:
            True if the status moved; False if it already was ``new_status`` or
            the move was refused (see ``is_refused_move``).

            The webhook handlers do NOT read this value: they decide moved or
            refused from ``doc.status`` after the call, because existing tests
            stub this method (returning None). Only tests read the return value.
        """
        if new_status == "Executed" and alert_executed_on_cancelled_row(self, self.ponto_payment_id):
            return False  # cancelled row: finance alerted, doc untouched (#1848)

        if new_status == "Executed" and self.status != "Executed" and self._alert_if_executed_blocked():
            return False  # blocked: staff alerted, doc untouched (#2125)

        if new_status == self.status or is_refused_move(self.status, new_status):
            return False

        # Status + Payment Entry are one atomic unit -- #1323 (#1288 class).
        # See refresh_status()'s identical `with atomic_status_transition(...)`
        # block above for why.
        with atomic_status_transition("ppr_status_pe"):
            self.status = new_status
            # Security: Webhook callback - status update from verified Ponto event
            self.save(ignore_permissions=True)

            if new_status == "Executed":
                self.create_payment_entry()

        frappe.logger().info(f"Ponto Payment Request {self.name} status updated to {new_status} via webhook")
        return True
