"""
Mollie Webhook Wrapper Service - UNIFIED IDEMPOTENCY VERSION

Complete consolidation of idempotency checks using the UnifiedIdempotencyManager.
This replaces the fragmented approach with a single authoritative source for
payment processing state across all webhook code paths.
"""

import json
import time
from types import SimpleNamespace
from typing import Any, Dict, Optional, Tuple

import frappe
from frappe.utils import cint, flt

from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    insert_and_submit_atomically,
    reraise_if_connection_lost,
)
from verenigingen.verenigingen_payments.core.resilience import CircuitBreakerConfig, RetryConfig

# Import services for correct donation processing flow
from verenigingen.verenigingen_payments.services.bank_transaction_creator import get_bank_transaction_creator
from verenigingen.verenigingen_payments.services.donation_journal_entry_creator import (
    get_donation_journal_entry_creator,
)
from verenigingen.verenigingen_payments.services.journal_entry_booking_support import (
    mollie_amount_or_none,
    resolve_journal_entry_by_reference,
)

# Import payment data extraction utilities
from verenigingen.verenigingen_payments.utils.bank_transaction_reference_key import SYSTEM_ISSUED_FIELDNAME
from verenigingen.verenigingen_payments.utils.mollie_customer_id_list import (
    split_mollie_customer_ids,
)
from verenigingen.verenigingen_payments.utils.payment_data_extractor import get_payment_data_extractor

# Import custom exceptions
from ..exceptions import MolliePaymentError, MollieSecurityError, MollieWebhookError, is_payment_not_found

# Import logging and monitoring utilities
from ..utils import subscription_activation_reasons
from ..utils.logging import MollieLogger, log_payment_processing, log_webhook_received
from ..utils.monitoring import record_operation_performance
from ..utils.reversal_idempotency import has_booked_chargeback

# REMOVED: Old payment_webhook functions archived to break hybrid system
# These functions were causing duplicate Payment Entries by competing with unified idempotency
# TODO: Reimplement needed functionality using UnifiedIdempotencyManager


def is_permanent_subscription_refusal(reason: Optional[str]) -> bool:
    """Is ``reason`` one of the refusals a webhook redelivery cannot get past?

    ``reason`` comes from ``payment_gateways``'s error-response dicts (an
    invalid interval, missing metadata, or ``_permanent_refusal_reason``'s
    naming of a permanent Mollie 400). Membership is checked against
    ``subscription_activation_reasons.PERMANENT_SUBSCRIPTION_ACTIVATION_REASONS``
    -- the single source both modules import, so a reason renamed on one side
    and not the other is caught as a missing name rather than agreeing only
    by spelling (issue #353).
    """
    return reason in subscription_activation_reasons.PERMANENT_SUBSCRIPTION_ACTIVATION_REASONS


def _respond_service_unavailable() -> None:
    """Answer 503 with a real ``Retry-After`` HTTP header (#2487).

    ``frappe.local.response[...]`` keys are serialised into the JSON body, never headers;
    only ``frappe.local.response_headers`` reaches the wire. Whether Mollie honours the
    header is not established; the 503 itself is what makes it retry.
    """
    frappe.local.response.http_status_code = 503
    frappe.local.response_headers.set("Retry-After", "60")


# Donation Payment.payment_status per reversal type. "chargeback_reversed" is the counter-entry for a
# chargeback Mollie reports as reversed (#638): its own status, so a Chargeback row is never offset
# by another "Chargeback" row, and its amount is POSITIVE (the money came back) so the rows net to 0.
_REVERSAL_ROW_STATUS = {
    "refund": "Refunded",
    "chargeback": "Chargeback",
    "chargeback_reversed": "Chargeback Reversed",
}


def _reversal_history_row(
    doctype: str, name: str, amount: float, payment_date, reversal_id: str, reversal_type: str = "refund"
) -> dict:
    """One Donation Payment row for a booked reversal.

    `Donation Payment` carries BOTH a `payment_entry` and a `journal_entry` Link, so
    the artefact that was actually booked decides which one is filled. Putting a
    Journal Entry name into `payment_entry` is a broken link, not a near miss.
    """
    row = {
        "amount": -float(amount),  # negative: this is a reversal
        "payment_date": payment_date,
        "mollie_payment_id": reversal_id,
        "payment_status": _REVERSAL_ROW_STATUS.get(reversal_type, "Chargeback"),
        "payment_method": "Mollie",
    }
    row["journal_entry" if doctype == "Journal Entry" else "payment_entry"] = name
    return row


class UnifiedWebhookWrapperService:
    """
    UNIFIED webhook wrapper using UnifiedIdempotencyManager.

    This eliminates all fragmented idempotency checks by using a single
    authoritative source for payment processing state. Prevents duplicate
    payment entries by ensuring all code paths check the same unified state.
    """

    def __init__(self):
        self.logger = MollieLogger("unified_webhook_wrapper")
        # Enable verbose debug logging via site_config.mollie_debug_webhooks = True
        self._debug_mode = frappe.conf.get("mollie_debug_webhooks", False)
        # Import the unified idempotency manager - single source of truth
        from .unified_idempotency_manager import get_unified_idempotency_manager

        self.idempotency_manager = get_unified_idempotency_manager()

    def _process_pending_refunds(self, donation, payment_id: str, pending_refunds: list) -> list:
        """
        Process pending refunds for a payment.

        Extracted method to avoid duplication between new payment and fully processed paths.
        Both paths can have pending refunds that need processing.

        Architecture (mirrors donation processing):
            Mollie Refund → Bank Transaction → Journal Entry → Record Updates
                            (withdrawal)       (Debit: Income, Credit: Clearing)

        Args:
            donation: Donation document
            payment_id: Mollie payment ID
            pending_refunds: List of pending refund dicts with refund_id, amount, refund_date

        Returns:
            List of refund processing results
        """
        refund_results = []

        if not pending_refunds:
            return refund_results

        self.logger.info(f"🔄 Processing {len(pending_refunds)} pending refunds for {payment_id}")

        # Get configuration for Bank Transaction creation
        from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
            get_bank_transaction_creator,
        )
        from verenigingen.verenigingen_payments.services.donation_refund_journal_entry_creator import (
            get_donation_refund_journal_entry_creator,
        )

        from ..utils.reversal_idempotency import (
            AMBIGUOUS,
            build_reversal_key,
            find_booked_payment,
            find_booked_reversal,
        )

        # Fail fast on a misconfigured site rather than once per refund. The booker
        # re-reads this itself; checking here keeps the "all refunds" error shape.
        config = get_bank_transaction_creator().get_mollie_bank_account_config()
        if config.get("error"):
            self.logger.error(f"❌ Mollie config error for refunds: {config['error']}")
            return [{"status": "error", "refund_id": "all", "message": config["error"]}]

        # What did the forward payment book? Asked once, outside the loop: every
        # refund here belongs to the same payment.
        booked = find_booked_payment(payment_id)
        if booked and booked[0] == AMBIGUOUS:
            message = (
                f"Payment {payment_id} is booked as more than one artefact; refusing to "
                f"guess which to reverse"
            )
            self.logger.error(message)
            frappe.log_error(title="Mollie Reversal Ambiguous Booking", message=message)
            return [{"status": "error", "refund_id": "all", "message": message}]
        # No forward booking found: fall back to the donation path's own artefact, a
        # Journal Entry. This method is only ever called with a Donation in hand.
        forward_doctype = booked[1] if booked else "Journal Entry"

        # Collect all payment history entries first (don't save in loop)
        payment_history_entries = []
        over_notes = []

        for pending_refund in pending_refunds:
            try:
                refund_id = pending_refund["refund_id"]
                refund_amount = pending_refund["amount"]
                refund_date = self._reversal_date_or_today(
                    pending_refund.get("refund_date"), "refund", refund_id
                )

                # Parse refund_date to proper date format (site-local day, #2162)
                parsed_date = self._parse_reversal_date(refund_date)

                # Build unique reference number for this refund -- the one key every
                # reversal route agrees on.
                refund_reference = build_reversal_key(payment_id, "refund", refund_id)

                # Has this refund already been booked, as ANY artefact? Without this
                # the sweep is protected only by accident: the Bank-Transaction and
                # Journal-Entry creators each dedupe on their own doctype, and
                # _check_refund_processing_state builds pending_refunds from a
                # Payment-Entry-only query -- so a refund the *refund webhook* booked
                # as a Payment Entry is invisible to every layer here, and the sweep
                # books BT + JE on top of it (#370). Two blind checks covering each
                # other's blind spots is not a guard.
                already_booked = find_booked_reversal(refund_reference, flt(refund_amount))
                if already_booked:
                    self.logger.info(
                        f"⏭️ Refund {refund_id} already booked as "
                        f"{already_booked[0]} {already_booked[1]} - skipping"
                    )
                    # Still collect the history row. Before this guard existed the
                    # creators returned their existing artefacts and the batch filter
                    # below added any missing row -- that was the only self-heal for
                    # the history save this method deliberately swallows, and
                    # _update_missing_payment_history cannot substitute (it is built
                    # from a Payment-Entry-only query, so a JE-booked refund is never
                    # in it). Skipping the booking must not skip the repair.
                    payment_history_entries.append(
                        _reversal_history_row(
                            already_booked[0], already_booked[1], refund_amount, parsed_date, refund_id
                        )
                    )
                    refund_results.append(
                        {
                            "status": "already_processed",
                            "refund_id": refund_id,
                            "reversal_doctype": already_booked[0],
                            "reversal_name": already_booked[1],
                            "idempotent": True,
                        }
                    )
                    continue

                over_note = (
                    self._donation_over_reversal_note(payment_id, refund_amount, booked[1], booked[2])
                    if booked
                    else None
                )

                # Book it the same way process_reversal_webhook does, so the
                # reversal mirrors the artefact the FORWARD payment created.
                #
                # This route used to book Bank Transaction + Journal Entry
                # unconditionally. For a donation forward-booked as a Payment Entry
                # that debits income the payment never recognised and leaves the
                # receivable it cleared still cleared -- the exact posting the
                # dispatch fix exists to prevent. Booking once is not the same as
                # booking correctly; find_booked_reversal gives the first, only
                # dispatch gives the second (#370).
                booking = self._book_donation_reversal(
                    donation_doc=donation,
                    payment_id=payment_id,
                    reversal_type="refund",
                    reversal_id=refund_id,
                    amount=refund_amount,
                    reversal_date=refund_date,
                    description=f"Refund {refund_id} of EUR {float(refund_amount):.2f}",
                    forward_doctype=forward_doctype,
                    forward_name=booked[2] if booked else None,
                )

                if not booking:
                    self.logger.error(f"❌ Failed to book refund {refund_id}")
                    refund_results.append(
                        {
                            "status": "error",
                            "refund_id": refund_id,
                            "message": f"Failed to book refund {refund_id}",
                        }
                    )
                    continue

                reversal_doctype, reversal_name = booking
                over_notes.append(over_note)
                self.logger.info(f"✅ Booked refund as {reversal_doctype} {reversal_name}")

                # Collect payment history entry (don't save yet). Donation Payment
                # carries BOTH links; record the artefact actually booked.
                payment_history_entries.append(
                    _reversal_history_row(
                        reversal_doctype, reversal_name, refund_amount, parsed_date, refund_id
                    )
                )

                refund_results.append(
                    {
                        "status": "success",
                        "refund_id": refund_id,
                        "reversal_doctype": reversal_doctype,
                        "journal_entry"
                        if reversal_doctype == "Journal Entry"
                        else "payment_entry": (reversal_name),
                        "amount": refund_amount,
                    }
                )
                # Mark as processed in unified manager
                self.idempotency_manager.mark_refund_processed(payment_id, refund_id, reversal_name)

            except Exception as e:
                self.logger.error(f"Failed to process pending refund {pending_refund.get('refund_id')}: {e}")
                refund_results.append(
                    {"status": "error", "refund_id": pending_refund.get("refund_id"), "message": str(e)}
                )

        # Now append all payment history entries in one batch and save once
        if payment_history_entries:
            try:
                donation.reload()  # Single reload before batch update

                # Filter out entries that already exist (idempotency check)
                # Check both payment_entry (for Payment Entries) and journal_entry (for Journal Entries)
                entries_to_add = []
                for entry in payment_history_entries:
                    # Check which type of entry this is
                    pe_name = entry.get("payment_entry")
                    je_name = entry.get("journal_entry")

                    already_exists = False
                    for p in donation.payments or []:
                        if pe_name and getattr(p, "payment_entry", None) == pe_name:
                            already_exists = True
                            break
                        if je_name and getattr(p, "journal_entry", None) == je_name:
                            already_exists = True
                            break

                    if already_exists:
                        doc_name = pe_name or je_name
                        self.logger.info(f"⏭️ Payment history entry already exists for {doc_name}, skipping")
                        continue

                    entries_to_add.append(entry)

                # Only save if we have new entries to add
                if entries_to_add:
                    # Allow modifying submitted document
                    donation.flags.ignore_validate_update_after_submit = True

                    for entry in entries_to_add:
                        donation.append("payments", entry)

                    donation.save()  # Single save after all appends
                    self.logger.info(f"✅ Updated payment history with {len(entries_to_add)} refund entries")
                else:
                    self.logger.info("⏭️ All refund payment history entries already exist, nothing to add")
            except Exception as hist_err:
                self.logger.error(f"❌ Failed to batch update payment history: {hist_err}")
                frappe.log_error(
                    title="Payment History Update Error",
                    message=f"Payment history batch update failed for {donation.name}: {hist_err}",
                )
                # Sibling of the swallow above, and of the forward path's #449. By
                # the time this batch save runs every refund is already marked
                # "success", and BOTH callers decide the webhook's HTTP status by
                # filtering these results for status == "error" -- so logging alone
                # sent Mollie a 200 for reversals whose history rows do not exist.
                # Reported as one entry because the save is one transaction: either
                # all of entries_to_add landed or none did.
                # `refund_id` is None on purpose: this entry is about the batch save,
                # not about one refund, and `payment_history_entries` includes rows for
                # refunds that were already processed and rows the idempotency filter
                # skipped -- naming those as failed would be wrong. The ids go in the
                # message, where they are diagnostic rather than identifying.
                refund_results.append(
                    {
                        "status": "error",
                        "refund_id": None,
                        "failure_kind": "payment_history",
                        "message": (
                            f"Refund payment history batch update failed for "
                            f"[{', '.join(str(e.get('mollie_payment_id')) for e in payment_history_entries)}]: "
                            f"{hist_err}"
                        ),
                    }
                )

        # After the history write, so a failing log_error cannot strand a booked refund without its row (#3419).
        for over_note in over_notes:
            self._flag_donation_over_reversal(over_note, donation.name)

        return refund_results

    def _update_missing_payment_history(
        self, donation, payment_id: str, missing_entries: list
    ) -> Tuple[int, Optional[str]]:
        """
        Update payment history for refunds that have Payment Entries but missing history rows.

        Args:
            donation: Donation document
            payment_id: Payment ID
            missing_entries: List of dicts with refund_id, payment_entry, amount

        Returns:
            (count, failure_reason) -- count of entries actually appended, and
            the failure reason if the batch save raised (None otherwise,
            including the "nothing to add" no-op). Both used to collapse onto a
            bare ``0``, indistinguishable from each other (#478) -- a caller
            checking ``count > 0`` cannot tell "nothing needed doing" from "the
            save failed and nothing was written". Callers must check
            ``failure_reason``, not just the count, to detect a failed backfill.
        """
        if not missing_entries:
            return 0, None

        self.logger.info(f"📝 Updating {len(missing_entries)} missing payment history entries")

        try:
            donation.reload()

            # Check which entries actually need to be added (idempotency check)
            entries_to_add = []
            for entry in missing_entries:
                # Check if this Payment Entry already exists in payment history
                already_exists = any(
                    p.payment_entry == entry["payment_entry"] for p in (donation.payments or [])
                )

                if already_exists:
                    self.logger.info(
                        f"⏭️ Payment history entry already exists for PE {entry['payment_entry']}, skipping"
                    )
                    continue

                # Parse date if needed (PEs have dates, fetch from PE if available)
                pe_doc = frappe.get_doc("Payment Entry", entry["payment_entry"])
                payment_date = pe_doc.posting_date if pe_doc else frappe.utils.getdate()

                entries_to_add.append(
                    {
                        "payment_entry": entry["payment_entry"],
                        "amount": -float(entry["amount"]),
                        "payment_date": payment_date,
                        "mollie_payment_id": entry["refund_id"],  # Store refund ID in this field
                        "payment_status": "Refunded",
                        "payment_method": "Mollie",
                    }
                )

            # Only save if we actually have entries to add
            if entries_to_add:
                # Sort entries by payment_date chronologically before adding
                entries_to_add.sort(key=lambda x: x["payment_date"])

                # Allow modifying submitted document
                donation.flags.ignore_validate_update_after_submit = True

                for entry_data in entries_to_add:
                    donation.append("payments", entry_data)

                donation.save()
                self.logger.info(
                    f"✅ Updated {len(entries_to_add)} payment history entries (sorted chronologically)"
                )
                return len(entries_to_add), None
            else:
                self.logger.info("⏭️ All payment history entries already exist, nothing to add")
                return 0, None
        # failed-write-ok: reported-elsewhere -- the validator reads any truthy
        # return as "claims success"; a 2-tuple is always truthy regardless of its
        # contents, so it cannot see that the SECOND element is the failure
        # signal (None on success, the reason on failure -- same contract as
        # _update_donation_status above, #464/#478). Both callers check that
        # element, not the count, to detect a failed backfill.
        except Exception as e:  # failed-write-ok: reported-elsewhere
            self.logger.error(f"❌ Failed to update missing payment history: {e}")
            frappe.log_error(
                title="Payment History Backfill Error",
                message=f"Payment history backfill failed for {donation.name}: {e}",
            )
            return 0, (str(e) or type(e).__name__)

    def process_payment_webhook(self, payment_id: str, webhook_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Process payment webhook with UNIFIED idempotency management.

        This is the main entry point that ensures consistent state checking
        across all webhook processing scenarios.

        Now supports both donation and membership dues payments via PaymentTypeRouter.
        """
        start_time = time.time()

        try:
            self.logger.info(f"🚀 UNIFIED webhook processing started for payment {payment_id}")

            # STEP 0: PAYMENT TYPE CLASSIFICATION & ROUTING
            # Try to classify the payment type first to route to appropriate processor
            from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

            from .payment_type_router import get_payment_router

            router = get_payment_router()

            # Fetch payment to classify it
            try:
                try:
                    payment = router.fetch_payment(payment_id)
                except Exception as fetch_error:
                    # Only the payment GET itself: a 404 from later classification or routing
                    # (a customer, a subscription) says nothing about the payment id (#1805).
                    if is_payment_not_found(fetch_error):
                        return self._ack_unknown_payment(payment_id, start_time)
                    raise

                # PAYMENT PLAN PAYMENTS: finalize the installment and return
                # BEFORE donation classification (whose "donation" keyword would
                # otherwise misroute these to the donation lookup -> 500 loop).
                _md = (
                    payment.get("metadata")
                    if isinstance(payment, dict)
                    else getattr(payment, "metadata", None)
                )
                if isinstance(_md, dict) and _md.get("reference_doctype") == "Payment Plan Payment":
                    from .payment_plan_payment_handler import handle_payment_plan_payment

                    result = handle_payment_plan_payment(payment_id, payment)
                    result["duration_seconds"] = time.time() - start_time
                    return result

                # SALES INVOICE PAYMENTS (#2244): attributed by the invoice named in the metadata,
                # not by a customer id. Before classification, whose "donation" description keyword
                # would otherwise misroute them to the donation lookup. Refunds are discovered as
                # for dues.
                if isinstance(_md, dict) and _md.get("reference_doctype") == "Sales Invoice":
                    from .sales_invoice_payment_handler import handle_sales_invoice_payment

                    result = handle_sales_invoice_payment(payment_id, payment)
                    result = self._book_dues_reversals(payment_id, payment, result)
                    result["duration_seconds"] = time.time() - start_time
                    return result

                # alert_staff: the webhook is the delivery path (#1497 (2)); Mollie redelivers it
                classification = router.classify_payment(payment, alert_staff=True)

                self.logger.info(
                    f"📊 Payment classification: type={classification['payment_type']}, "
                    f"confidence={classification['confidence']}, matched_by={classification['matched_by']}"
                )

                # Route based on payment type
                from ..domain.payment_classification import PaymentType

                payment_type = classification["payment_type"]

                # AMBIGUOUS: a Mollie id shared by several Members/Donors. Do NOT fall
                # through to the donation path below; report failure so Mollie
                # re-delivers once staff have fixed the duplicate (#1497).
                if payment_type == PaymentType.AMBIGUOUS:
                    duration = time.time() - start_time
                    record_operation_performance("unified_webhook_processing", duration, False)
                    return {
                        "status": "error",
                        "message": "More than one member/donor carries this payment's Mollie id; not booked",
                        "payment_id": payment_id,
                        "duration_seconds": duration,
                    }

                # ORDER payments: Create Bank Transactions for reconciliation
                if payment_type == PaymentType.ORDER:
                    self.logger.info(f"🛒 Routing {payment_id} to OrderPaymentProcessor")
                    result = router.route_payment(payment_id, payment)

                    # Add timing information
                    duration = time.time() - start_time
                    result["duration_seconds"] = duration
                    record_operation_performance(
                        "unified_webhook_processing",
                        duration,
                        result.get("status") not in ["error", "skipped"],
                    )

                    return result

                # DUES payments: Create Payment Entries for membership dues
                elif payment_type == PaymentType.DUES:
                    self.logger.info(f"🔀 Routing {payment_id} to DuesPaymentProcessor")
                    result = router.route_payment(payment_id, payment, alert_staff=True)
                    result = self._book_dues_reversals(payment_id, payment, result)

                    # Add timing information
                    duration = time.time() - start_time
                    result["duration_seconds"] = duration
                    record_operation_performance(
                        "unified_webhook_processing",
                        duration,
                        result.get("status") not in ["error", "skipped"],
                    )

                    return result

                # DONATION and UNKNOWN types: Continue with existing donation-focused logic
                # NOTE: Donation routing not yet implemented in PaymentTypeRouter
                # This maintains backward compatibility for donation and unclassified payments
                else:
                    self.logger.info(
                        f"📝 Continuing with existing donation processor for {payment_id} "
                        f"(type: {payment_type})"
                    )

            except NON_RESUMABLE_DB_ERRORS:
                # 1213/1205 from classification, routing or the unknown-id staff alert (#4472, #3002): the
                # server already rolled the transaction back, so the donation fallback below must not run
                # on it. The webhook answers 5xx and Mollie redelivers.
                raise
            except Exception as classification_error:
                # If classification fails, continue with existing donation logic as fallback
                self.logger.warning(
                    f"⚠️ Payment classification failed for {payment_id}: {classification_error}. "
                    f"Falling back to donation processor"
                )

            # A recurring donation charge has no Donation yet, and STEP 1 below
            # is keyed on Donation.payment_id -- it would ask about a record that
            # does not exist. Materialise it first, then FALL THROUGH: the charge
            # now carries its own payment_id, so everything below works on it
            # unchanged.
            #
            # Do not return from here. check_payment_processing_state is also the
            # only discovery of pending refunds and chargebacks on this webhook
            # (Mollie signals a refund by re-posting the same payment id), so an
            # early return would strand every refund of every recurring charge
            # while first payments kept theirs. Issue #345.
            from .recurring_donation_charge import (
                RecurringChargeOriginMissing,
                ensure_donation_for_recurring_charge,
            )

            # self._fetch_payment_from_mollie rather than the `payment` bound
            # inside the classification try: that name is unbound when
            # classification raised, and the branch must still run in that case.
            # The normalised dict is a shape read_payment_field handles.
            #
            # The cost is one extra Mollie GET on EVERY donation / unknown /
            # classification-failed webhook, not just on charges: the argument is
            # evaluated before the service can decline. That is the price of not
            # trusting a `payment` that may be unbound, and it is why the fetch is
            # guarded below rather than left to the outer handler.
            try:
                charge_payment = self._fetch_payment_from_mollie(payment_id)
            except MolliePaymentError as fetch_error:
                # Mollie is unreachable. STEP 1's include_mollie_api check hits the
                # same outage and returns 503 + Retry-After, which is the designed
                # degradation; do not pre-empt it with a generic 500. Not a
                # swallow: Mollie re-delivers either way, and the charge is booked
                # on the retry.
                self.logger.error(f"Charge fetch for {payment_id} failed, deferring to STEP 1: {fetch_error}")
                charge_payment = None

            if charge_payment is not None:
                try:
                    charge_donation = ensure_donation_for_recurring_charge(charge_payment)
                    if charge_donation:
                        self.logger.info(
                            f"💶 Recurring charge {payment_id} booked to donation {charge_donation}"
                        )
                except RecurringChargeOriginMissing as e:
                    # Money received and unattributable. Report failure so Mollie
                    # re-delivers rather than swallowing it into a 200.
                    duration = time.time() - start_time
                    record_operation_performance("unified_webhook_processing", duration, False)
                    return {
                        "status": "error",
                        "message": str(e),
                        "payment_id": payment_id,
                        "duration_seconds": duration,
                    }

            # STEP 1: UNIFIED IDEMPOTENCY CHECK - single source of truth
            self.logger.info(f"🔍 STEP 1: Unified idempotency check for {payment_id}")
            processing_state = self.idempotency_manager.check_payment_processing_state(
                payment_id, include_mollie_api=True
            )

            # DEBUG: Log detailed processing state (enable with mollie_debug_webhooks)
            if self._debug_mode:
                self.logger.info(f"🔬 IDEMPOTENCY STATE for {payment_id}:")
                self.logger.info(f"  - payment_entry_exists: {processing_state.payment_entry_exists}")
                self.logger.info(f"  - payment_entry_name: {processing_state.payment_entry_name}")
                self.logger.info(f"  - payment_history_updated: {processing_state.payment_history_updated}")
                self.logger.info(f"  - donation_status_updated: {processing_state.donation_status_updated}")
                self.logger.info(f"  - is_fully_processed(): {processing_state.is_fully_processed()}")
                self.logger.info(
                    f"  - needs_payment_processing(): {processing_state.needs_payment_processing()}"
                )
                self.logger.info(f"  - pending_refunds count: {len(processing_state.pending_refunds)}")
                self.logger.info(
                    f"  - payment_history_missing count: {len(processing_state.payment_history_missing)}"
                )
                self.logger.info(f"  - refunds_processed count: {len(processing_state.refunds_processed)}")

            # CRITICAL FIX: Check if refund/chargeback validation failed due to Mollie API errors
            if processing_state.refund_check_failed or processing_state.chargeback_check_failed:
                self.logger.error("❌ Cannot process webhook - Mollie API validation failed")
                duration = time.time() - start_time
                record_operation_performance("unified_webhook_processing", duration, False)

                # Set HTTP 503 status for service unavailability
                _respond_service_unavailable()

                response = {
                    "status": "service_unavailable",
                    "message": "Mollie API unavailable - cannot verify refund/chargeback state",
                    "payment_id": payment_id,
                    "duration_seconds": duration,
                }

                # Include debug info only in developer mode
                if frappe.conf.get("developer_mode"):
                    response["debug"] = {
                        "refund_check_failed": processing_state.refund_check_failed,
                        "chargeback_check_failed": processing_state.chargeback_check_failed,
                    }

                return response

            # A 404 (and nothing worse) from Mollie: answered like a known id (#1805).
            if processing_state.payment_not_found:
                return self._ack_unknown_payment(payment_id, start_time)

            # STEP 2: Handle based on unified state
            if processing_state.is_fully_processed():
                self.logger.info(f"🎯 ROUTING: {payment_id} → _handle_fully_processed_payment")
                return self._handle_fully_processed_payment(payment_id, processing_state, start_time)
            elif processing_state.needs_payment_processing():
                self.logger.info(f"🎯 ROUTING: {payment_id} → _handle_new_payment_processing")
                return self._handle_new_payment_processing(
                    payment_id, webhook_data, processing_state, start_time
                )
            else:
                # Partial processing - determine what needs to be completed
                self.logger.info(f"🎯 ROUTING: {payment_id} → _handle_partial_processing")
                return self._handle_partial_processing(payment_id, webhook_data, processing_state, start_time)

        except Exception as e:
            self.logger.error(f"❌ Unified webhook processing failed for {payment_id}: {e}")
            duration = time.time() - start_time
            record_operation_performance("unified_webhook_processing", duration, False)
            return {
                "status": "error",
                "message": f"Webhook processing failed: {str(e)}",
                "payment_id": payment_id,
                "duration_seconds": duration,
            }

    def _ack_unknown_payment(self, payment_id: str, start_time: float) -> Dict[str, Any]:
        """Answer a payment id Mollie 404s exactly as a known id (2xx, no Retry-After); alert staff."""
        from .unknown_payment_ack import acknowledge_unknown_payment

        duration = time.time() - start_time
        record_operation_performance("unified_webhook_processing", duration, True)
        result = acknowledge_unknown_payment(payment_id)
        result["duration_seconds"] = duration
        return result

    @staticmethod
    def _payment_reports_reversal(payment) -> bool:
        """Does Mollie say this payment has been refunded or charged back?

        Mollie re-posts the SAME ``tr_`` id for a retry and for a reversal of it, so the
        id cannot tell them apart; the payment object can -- ``amountRefunded`` /
        ``amountChargedBack`` are only non-zero once a reversal exists. Reading them
        costs nothing (the payment is already fetched) and keeps the Mollie list calls
        off every ordinary delivery.
        """
        from ..utils.common_helpers import read_payment_field

        for snake, camel in (
            ("amount_refunded", "amountRefunded"),
            ("amount_charged_back", "amountChargedBack"),
        ):
            value = read_payment_field(payment, snake, camel)
            if isinstance(value, dict):
                value = value.get("value")
            if flt(value) > 0:
                return True
        return False

    def _book_dues_reversals(
        self, payment_id: str, payment, forward_result: Dict[str, Any]
    ) -> Dict[str, Any]:
        """After the dues booking, book any refund/chargeback this delivery announces.

        The DUES branch used to return before refund discovery (STEP 1 below), so a
        refunded dues payment never reached ``process_reversal_webhook`` (#370). Each
        reversal goes there -- it already books dues reversals as a Journal Entry
        against the invoice and is idempotent per reversal id -- so a pure retry
        (nothing announced) and a re-delivery of an already-booked reversal both end
        with state unchanged.

        Forward first: a failed forward booking is returned as is (Mollie retries) and no
        reversal work is attempted on top of it. That guard is not separately tested: once
        the forward Payment Entry exists no real input fails the forward step, and
        ``process_reversal_webhook`` already refuses a payment that was never booked.
        A reversal that cannot be booked
        turns the response into an error for the same reason, instead of a 200 that
        would stop Mollie delivering it again.
        """
        if forward_result.get("status") == "error":
            return forward_result
        # A won dispute leaves amountChargedBack at 0, so the payment no longer "reports" the
        # chargeback that was booked earlier; its counter-entry is still owed (#638).
        if not (self._payment_reports_reversal(payment) or has_booked_chargeback(payment_id)):
            return forward_result

        state = self.idempotency_manager.check_payment_processing_state(payment_id, include_mollie_api=True)
        if state.payment_not_found and not (state.refund_check_failed or state.chargeback_check_failed):
            # Mollie knew the id a moment ago (the router fetched it to classify it) and now 404s:
            # the same permanent answer as in STEP 1 (#1805). The forward booking stands.
            self._ack_unknown_payment(payment_id, time.time())
            return forward_result
        if state.refund_check_failed or state.chargeback_check_failed:
            # Same designed degradation as STEP 1: say so and let Mollie retry. The
            # forward booking is idempotent, so the retry costs nothing.
            _respond_service_unavailable()
            return {
                "status": "service_unavailable",
                "message": "Mollie API unavailable - cannot verify refund/chargeback state",
                "payment_id": payment_id,
            }

        from ..utils.reversal_idempotency import find_booked_payment

        if forward_result.get("unbookable") and not find_booked_payment(payment_id):
            outcomes = self._hold_unbookable_invoice_reversals(payment_id, forward_result, state)
        else:
            outcomes = self.book_pending_reversals(payment_id, state)

        failed = [o for o in outcomes if o.get("status") == "error"]
        forward_result["reversals"] = [o.get("status") for o in outcomes]
        if failed:
            forward_result["status"] = "error"
            forward_result["message"] = (
                f"{len(failed)} of {len(outcomes)} reversal(s) of {payment_id} could not be booked: "
                f"{failed[0].get('message')}"
            )
        return forward_result

    def _hold_unbookable_invoice_reversals(self, payment_id: str, forward_result, state) -> list:
        """#3090: a refund/chargeback of a Sales Invoice payment that was refused (so never booked).

        There is no Payment Entry to reverse, and answering 5xx only feeds Mollie's retry loop. Same
        ruling as #2542 (hold, alert staff): acknowledge, book nothing, one ToDo per reversal key.
        """
        from ..utils.held_reversals import hold_unbookable_invoice_reversal

        reversals = [("refund", r["refund_id"], r["amount"]) for r in state.pending_refunds] + [
            ("chargeback", c["chargeback_id"], c["amount"]) for c in state.pending_chargebacks
        ]
        outcomes = []
        for reversal_type, reversal_id, amount in reversals:
            todo = hold_unbookable_invoice_reversal(
                payment_id, reversal_type, reversal_id, amount, forward_result.get("invoice_name")
            )
            message = (
                f"{reversal_type.capitalize()} {reversal_id} held: payment {payment_id} was never booked "
                f"(Sales Invoice payment refused); staff alerted (ToDo {todo or 'none, no Treasurer user'})"
            )
            self.logger.warning(message)
            outcomes.append({"status": "held", "message": message, "todo": todo})
        return outcomes

    def book_pending_reversals(self, payment_id: str, state) -> list:
        """Book every refund/chargeback ``state`` (an idempotency check) found pending.

        The one place a discovered reversal becomes a booking, shared by the payment
        webhook (``_book_dues_reversals``) and the scheduled rediscovery sweep (#2140),
        so both book through ``process_reversal_webhook``'s per-reversal-key
        idempotency and neither has a second booking path.
        """
        return [
            self.process_reversal_webhook(
                payment_id=payment_id,
                reversal_id=refund["refund_id"],
                amount=refund["amount"],
                reversal_type="refund",
                reversal_date=refund.get("refund_date"),
            )
            for refund in state.pending_refunds
        ] + self.book_pending_chargebacks(payment_id, state)

    def book_pending_chargebacks(self, payment_id: str, state) -> list:
        """Book every chargeback ``state`` found pending, through ``process_reversal_webhook``.

        Shared by the dues path (``book_pending_reversals``) and the donation path of the
        payment webhook (#638): ``process_reversal_webhook`` reads what the forward payment
        booked and reverses it in kind, and is idempotent per chargeback id.
        """
        return [
            self.process_reversal_webhook(
                payment_id=payment_id,
                reversal_id=chargeback["chargeback_id"],
                amount=chargeback["amount"],
                reversal_type="chargeback",
                reversal_date=chargeback.get("chargeback_date"),
                reason=chargeback.get("reason") or None,
            )
            for chargeback in state.pending_chargebacks
        ] + [
            self.process_chargeback_reversed(
                payment_id=payment_id,
                chargeback_id=chargeback["chargeback_id"],
                amount=chargeback["amount"],
                reversed_at=chargeback.get("reversed_at"),
            )
            for chargeback in state.pending_chargeback_reversals
        ]

    def process_chargeback_reversed(
        self, payment_id: str, chargeback_id: str, amount: float, reversed_at=None
    ) -> Dict[str, Any]:
        """Undo a booked chargeback that Mollie now reports as reversed (the dispute was won, #638).

        A counter-entry, not a cancel: ERPNext's own ``map_reverse_journal_entry`` mirrors the
        chargeback's reversal Journal Entry (donation: Dr clearing / Cr income; dues: credit the
        receivable against the invoice again, restoring what the chargeback re-opened), and
        the original stays submitted. Keyed ``{payment}_chargeback_{id}_reversed``, so a
        redelivery finds it and books nothing. A donation also records it: a positive "Chargeback Reversed" row.

        Only a Journal Entry booking is countered. No Bank Transaction is written for the
        returned money: the chargeback's own bank line stays and the money's return arrives
        with Mollie's settlement.
        """
        from ..utils.reversal_idempotency import build_reversal_key, find_booked_reversal

        start_time = time.time()
        result = {"payment_id": payment_id, "chargeback_id": chargeback_id}
        try:
            original = find_booked_reversal(
                build_reversal_key(payment_id, "chargeback", chargeback_id), amount
            )
            if not original:
                return {**result, "status": "success", "message": "Reversed chargeback was never booked"}
            if original[0] != "Journal Entry":
                message = (
                    f"Chargeback {chargeback_id} of {payment_id} was booked as {original[0]} {original[1]}; "
                    f"countering a reversed chargeback is only implemented for Journal Entries"
                )
                frappe.log_error(title="Mollie Reversed Chargeback Not Countered", message=message)
                return {**result, "status": "not_implemented", "message": message}

            counter_key = build_reversal_key(payment_id, "chargeback", f"{chargeback_id}_reversed")
            posting_date = self._reversal_date_or_today(reversed_at, "chargeback", chargeback_id)
            counter = find_booked_reversal(counter_key, amount)
            if counter is None:
                counter = ("Journal Entry", self._book_counter_entry(original[1], counter_key, posting_date))

            repaired, failure = self._repair_reversal_history(
                payment_id=payment_id,
                reversal_ref=counter,
                amount=-flt(amount),  # the history row stores reversals negative; a counter is positive
                reversal_date=reversed_at,
                reversal_id=f"{chargeback_id}_reversed",
                reversal_type="chargeback_reversed",
            )
            if not repaired:
                return {
                    **result,
                    "status": "error",
                    "message": f"Counter-entry {counter[1]} booked, but its history row failed ({failure})",
                }
            return {
                **result,
                "status": "success",
                "message": f"Chargeback {chargeback_id} reversed: counter Journal Entry {counter[1]}",
                "counter_journal_entry": counter[1],
                "duration_seconds": time.time() - start_time,
            }
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as err:
            reraise_if_connection_lost(err)
            # "error" becomes HTTP 500, so Mollie delivers again; the daily sweep tries it as well
            frappe.log_error(
                title="Mollie Reversed Chargeback Counter-Entry Failed",
                message=f"{payment_id} {chargeback_id}: {err}",
            )
            return {
                **result,
                "status": "error",
                "message": f"Counter-entry for chargeback {chargeback_id} failed: {err}",
            }

    @staticmethod
    def _book_counter_entry(original_journal_entry: str, counter_key: str, posting_date) -> str:
        """ERPNext's standard reverse-journal-entry mapping, keyed and submitted."""
        from erpnext.accounts.doctype.journal_entry.journal_entry import map_reverse_journal_entry

        # Security: system booking driven by a Mollie webhook the gateway already authenticated; no session user to check
        counter = map_reverse_journal_entry(original_journal_entry, ignore_permissions=True)
        counter.cheque_no = counter_key
        counter.cheque_date = posting_date
        counter.posting_date = posting_date
        counter.user_remark = (
            f"Counter-entry: {counter_key} reverses {original_journal_entry} (chargeback reversed by Mollie)"
        )
        # Security: same system booking as above, same as every other Mollie reversal entry
        counter.flags.ignore_permissions = True
        # One unit: an entry left behind without ledger rows claims the key, and a redelivery then
        # reports the reversed chargeback as booked (#5022)
        insert_and_submit_atomically(counter)
        return counter.name

    def _handle_fully_processed_payment(
        self, payment_id: str, processing_state, start_time: float
    ) -> Dict[str, Any]:
        """Handle payments that are already fully processed."""
        self.logger.info(f"✅ Payment {payment_id} already fully processed")

        # DEBUG: Log detailed state information (enable with mollie_debug_webhooks)
        if self._debug_mode:
            self.logger.info(f"🔬 FULLY PROCESSED HANDLER for {payment_id}:")
            self.logger.info(f"  - Payment Entry: {processing_state.payment_entry_name}")
            self.logger.info(f"  - Payment History Updated: {processing_state.payment_history_updated}")
            self.logger.info(f"  - Donation Status Updated: {processing_state.donation_status_updated}")
            self.logger.info(f"  - Pending Refunds: {len(processing_state.pending_refunds)}")

        # Find donation for potential refund/history processing
        donation = find_donation_for_payment_by_id(payment_id)

        # Handle any pending refunds/chargebacks identified by unified check
        refund_results = []
        if processing_state.has_pending_refunds():
            if not donation:
                self.logger.error(f"No donation found for payment {payment_id}, cannot process refunds")
                refund_results = [
                    {"status": "error", "message": f"No donation found for payment {payment_id}"}
                ]
            else:
                # Use extracted method to process refunds
                refund_results = self._process_pending_refunds(
                    donation, payment_id, processing_state.pending_refunds
                )

        # Handle refunds with missing payment history. The return value used to
        # be discarded entirely -- a failed backfill answered Mollie 200 and the
        # refund history row stayed missing forever (#478). Reported the same
        # way as the batch-save failure above (status="error", refund_id=None,
        # failure_kind="payment_history") so `failed_refunds` below picks it up
        # and the webhook fails, triggering a re-delivery.
        if donation and processing_state.payment_history_missing:
            _, backfill_failure = self._update_missing_payment_history(
                donation, payment_id, processing_state.payment_history_missing
            )
            if backfill_failure:
                refund_results.append(
                    {
                        "status": "error",
                        "refund_id": None,
                        "failure_kind": "payment_history",
                        "message": (
                            f"Missing payment history backfill failed for {payment_id}: "
                            f"{backfill_failure}"
                        ),
                    }
                )

        # NOTE: subscription activation is deliberately NOT retried here.
        # This branch cannot be reached for a donation today -- is_fully_processed()
        # keys off a submitted Payment Entry that the Bank Transaction + Journal
        # Entry architecture never creates (issue #344) -- so every re-delivery
        # lands on the new-payment path, where activation IS retried. Wiring it in
        # here would cost an unconditional _fetch_payment_from_mollie() on a path
        # that needs no payment data and whose refund/chargeback handling would
        # then break on any Mollie fetch failure, in exchange for a benefit that
        # only materialises once #344 is fixed. #344 carries the note to wire
        # activation in at that point.

        # Handle any pending chargebacks
        chargeback_results = []
        if processing_state.has_pending_chargebacks():
            self.logger.info(f"Processing {len(processing_state.pending_chargebacks)} pending chargebacks")
            chargeback_results = self.book_pending_chargebacks(payment_id, processing_state)

        # CRITICAL FIX: Determine overall success based on refund processing results
        # A chargeback that could not be booked is a failure like a failed refund: an error
        # answer makes Mollie re-deliver (#638).
        failed_refunds = [r for r in refund_results + chargeback_results if r.get("status") == "error"]
        succeeded_refunds = [r for r in refund_results if r.get("status") == "success"]

        overall_success = len(failed_refunds) == 0
        duration = time.time() - start_time
        record_operation_performance(
            "unified_webhook_processing", duration, overall_success, {"idempotent": True}
        )

        if failed_refunds:
            # CRITICAL: Return error status if ANY refunds failed - this triggers Mollie retry
            #
            # A failed BOOKING and a failed history SAVE are different facts and must
            # not be narrated as each other (same split as _handle_new_payment_processing
            # below): the payment-history backfill entry appended above carries
            # failure_kind="payment_history", so counting it as a "refund failed" would
            # claim a booking failed when only its history row could not be written.
            booking_failures = [r for r in failed_refunds if r.get("failure_kind") != "payment_history"]
            history_failure_count = len(failed_refunds) - len(booking_failures)
            self.logger.error(
                f"❌ {len(failed_refunds)} refund operation(s) failed for {payment_id} "
                f"({len(booking_failures)} booking, {history_failure_count} history)"
            )
            return {
                "status": "error",
                "message": (
                    f"Payment processed but {len(booking_failures)} refund booking(s) and "
                    f"{history_failure_count} payment history update(s) failed - requires retry"
                ),
                "payment_id": payment_id,
                "idempotent": True,
                "unified_state": {
                    "payment_entry_exists": processing_state.payment_entry_exists,
                    "payment_history_updated": processing_state.payment_history_updated,
                    "donation_status_updated": processing_state.donation_status_updated,
                    "refunds_processed": len(processing_state.refunds_processed),
                    "pending_operations_handled": len(succeeded_refunds),
                },
                "refund_processing": refund_results,
                "failed_refunds": failed_refunds,
                "succeeded_refunds": succeeded_refunds,
                "duration_seconds": duration,
            }
        else:
            # All refunds succeeded or no refunds to process
            return {
                "status": "success",
                # Count the refunds, not the batch-save failure entry appended alongside
                # them -- that entry is a report about the save, not an operation handled.
                "message": (
                    f"Payment already processed, handled "
                    f"{len([r for r in refund_results if r.get('failure_kind') != 'payment_history'])} "
                    f"pending operations"
                ),
                "payment_id": payment_id,
                "idempotent": True,
                "unified_state": {
                    "payment_entry_exists": processing_state.payment_entry_exists,
                    "payment_history_updated": processing_state.payment_history_updated,
                    "donation_status_updated": processing_state.donation_status_updated,
                    "refunds_processed": len(processing_state.refunds_processed),
                    "pending_operations_handled": len(refund_results) + len(chargeback_results),
                },
                "refund_processing": refund_results,
                "duration_seconds": duration,
            }

    def _handle_new_payment_processing(
        self, payment_id: str, webhook_data: Dict[str, Any], processing_state, start_time: float
    ) -> Dict[str, Any]:
        """Handle payments that need initial processing."""
        self.logger.info(
            f"🔄 Payment {payment_id} needs processing: "
            f"PE={processing_state.payment_entry_exists}, "
            f"PH={processing_state.payment_history_updated}, "
            f"DS={processing_state.donation_status_updated}"
        )

        try:
            # Fetch payment data directly from Mollie API (unified approach)
            payment_data = self._fetch_payment_from_mollie(payment_id)

            # Validate payment status
            if payment_data.get("status") != "paid":
                self.logger.info(f"Payment {payment_id} not in paid status: {payment_data.get('status')}")
                return {
                    "status": "skipped",
                    "message": f"Payment status '{payment_data.get('status')}' not processable",
                    "payment_id": payment_id,
                }

            # Find the donation for this payment
            donation = find_donation_for_payment_by_id(payment_id)
            if not donation:
                self.logger.error(f"❌ No donation found for payment {payment_id}")
                return {
                    "status": "error",
                    "message": f"No donation found for payment {payment_id}",
                    "payment_id": payment_id,
                }

            # =========================================================================
            # NEW ARCHITECTURE: Bank Transaction → Journal Entry → Record Updates
            # =========================================================================

            # Step 1-2: Create Bank Transaction and Journal Entry
            financial_result = self._create_donation_financial_entries(donation, payment_data)
            if not financial_result:
                return {
                    "status": "error",
                    "message": "Failed to create financial entries (Bank Transaction / Journal Entry)",
                    "payment_id": payment_id,
                }

            # A partial result is TRUTHY: the Bank Transaction landed and the
            # Journal Entry did not. Letting it through returns 200, Mollie never
            # re-delivers, and the donor is debited against half a booking.
            # Reported as an error so the delivery is retried -- both creators are
            # idempotent per payment id, so a retry completes the missing half
            # rather than duplicating the finished one.
            if financial_result.get("partial_success"):
                return {
                    "status": "error",
                    "message": (
                        f"Payment {payment_id} recorded a Bank Transaction "
                        f"({financial_result.get('bank_transaction_name')}) but no Journal Entry"
                    ),
                    "payment_id": payment_id,
                    "bank_transaction": financial_result.get("bank_transaction_name"),
                }

            journal_entry_name = financial_result.get("journal_entry_name")
            bank_transaction_name = financial_result.get("bank_transaction_name")

            # Step 3: Create the Mollie subscription this first payment set up.
            # Runs BEFORE the status update so _update_donation_status sees the
            # subscription id and can mark the donation Recurring.
            activation = self._activate_donation_subscription(donation, payment_data)

            # Step 4: Update donation status and metadata.
            #
            # Collected here rather than appended further down: `history_failures`
            # is consumed by an early return below, so an append placed after that
            # return would be dead code -- the mistake this file has already made
            # once. The list is opened here so this step and the three history
            # writes share one exit.
            #
            # Treated as retryable, like the history writes: this catches both a
            # transient save failure and a permanent one, and nothing at this point
            # can tell them apart. A permanent failure costs a full 26-hour Mollie
            # retry ladder that cannot succeed, which is the cheaper of the two
            # wrong answers -- the other one is a donor charged monthly against a
            # donation nothing ever marks paid.
            history_failures = []

            status_failure = self._update_donation_status(donation, payment_data)
            if status_failure:
                history_failures.append(f"donation status ({status_failure})")

            # Steps 5-7: the three financial-history tables. As of #713, the third
            # (`_update_member_payment_history`) is a permanent no-op that always
            # returns True -- see its docstring -- so only the first two can ever
            # contribute to `history_failures` below.
            #
            # Their results are collected rather than discarded. Each of these
            # returns False -- it does not raise -- for a builder that returns None
            # or raises, a TimestampMismatchError surviving five attempts, an
            # `update_child_table` that fails three retries, and anything caught by
            # the manager's outer `except Exception`. Discarding that answered 200
            # to Mollie, so the delivery was never retried (#449).
            #
            # How much is lost depends on the table, and is smaller than it looks
            # for one of them. `donor_history` has THREE writers: Donation's
            # `after_insert` and `on_update` doc events both call
            # DonationHistoryManager, and `on_update` fires from the `donation.save()`
            # in _update_donation_status just above -- so on the measured
            # first-payment path the row is already present and already correct, and
            # this write adds only Mollie's paid_at date. It is NOT the sole writer,
            # and an earlier version of this comment wrongly said the entry was lost
            # permanently. Where it IS the only writer is the case where that save
            # itself failed -- which used to be swallowed silently and is now
            # reported by _update_donation_status above (#464), so that case ends in
            # a re-delivery rather than in a 200.
            #
            # Asking Mollie to re-deliver is safe here: the money-side steps are
            # each individually idempotent on the payment id
            # (`bank_transaction_creator._find_matching_bank_transaction`, the
            # create-time gate since #823, and the
            # donation Journal Entry creator's own idempotency check), so a retry
            # cannot double-book even though the top-level `is_fully_processed()`
            # gate is broken for donations (#344) and every re-delivery therefore
            # lands back on this path.
            #
            # All three answer True when there is nothing to do -- no donor, no
            # member, an entry already present -- so False here means a real failure.
            if not self._update_donation_payment_history_atomic(donation, payment_data, journal_entry_name):
                history_failures.append("donation payment history")

            if not self._update_donor_record(donation, payment_data):
                history_failures.append("donor_history")

            # #713: a permanent no-op (see its docstring). Still called, rather than
            # deleted along with this line, because
            # test_mollie_gap_unified_webhook_handlers.py:144/155 monkeypatches it and
            # asserts it ran as part of this handler's sequence.
            if not self._update_member_payment_history(donation, payment_data):
                history_failures.append("member payment history")

            # Check for pending refunds even during new payment processing
            # Refunds may exist if payment was processed then immediately refunded
            refund_results = self._process_pending_refunds(
                donation, payment_id, processing_state.pending_refunds
            )

            # Same defect as the history writes above, and it has to be detected HERE
            # rather than where the result dict is decorated below -- that block runs
            # after the early return and an append there would be dead code.
            #
            # A failed refund booking answered 200, so Mollie never re-delivered and
            # the GL permanently overstated income. The CORRECT handling already
            # existed verbatim in _handle_fully_processed_payment -- but
            # is_fully_processed() is permanently false for donations (#344), so that
            # handler is dead code and this was the only reachable path. Mollie
            # signals a refund by re-posting the same payment id, which is how every
            # donation refund arrives.
            failed_refunds = [r for r in (refund_results or []) if r.get("status") == "error"]
            if failed_refunds:
                # A failed BOOKING and a failed history SAVE are different facts and
                # must not be narrated as each other: the batch-save entry appended by
                # _process_pending_refunds carries failure_kind="payment_history", and
                # rendering it as "1 refund booking(s)" claimed the booking failed when
                # it had in fact succeeded.
                booking_failures = [r for r in failed_refunds if r.get("failure_kind") != "payment_history"]
                self.logger.error(
                    f"{len(failed_refunds)} refund operation(s) failed for {payment_id} "
                    f"({len(booking_failures)} booking, {len(failed_refunds) - len(booking_failures)} history)"
                )
                if booking_failures:
                    history_failures.append(f"{len(booking_failures)} refund booking(s)")
                if len(booking_failures) != len(failed_refunds):
                    history_failures.append("refund payment history")

            # Chargebacks: Mollie re-posts the same payment id for them, exactly as for refunds,
            # so they are discovered here and booked through process_reversal_webhook (#638).
            chargeback_results = self.book_pending_chargebacks(payment_id, processing_state)
            failed_chargebacks = [r for r in chargeback_results if r.get("status") == "error"]
            if failed_chargebacks:
                self.logger.error(f"{len(failed_chargebacks)} chargeback booking(s) failed for {payment_id}")
                history_failures.append(f"{len(failed_chargebacks)} chargeback booking(s)")

            # A history write that failed must not be reported as success: the
            # financial entries are already booked and idempotent, so a non-2xx buys
            # a re-delivery that cannot double-book (measured: one JE, one Bank
            # Transaction, and a GL debit of the charge amount rather than twice it).
            #
            # Deliberately NOT claiming the re-delivery "completes what is missing".
            # Measured counter-example: if the Journal Entry stayed at docstatus 0,
            # the re-delivery adopts the draft (the creator's idempotency filter is
            # `docstatus != 2`) and then reconciles the Bank Transaction against it,
            # producing a bank line marked Reconciled against an unposted JE with no
            # GL entries -- and reporting success, which ends the retry ladder. That
            # is #383's mechanism reached through the JE creator; pre-existing, but a
            # re-delivery can make a visibly broken state a silently broken one.
            if history_failures:
                return {
                    "status": "error",
                    "message": (
                        f"Payment {payment_id} booked, but "
                        f"{', '.join(history_failures)} could not be written"
                    ),
                    "payment_id": payment_id,
                    "bank_transaction": bank_transaction_name,
                    "journal_entry": journal_entry_name,
                    "donation_id": donation.name,
                    "history_failures": history_failures,
                    "refund_failures": failed_refunds,
                    "chargeback_failures": failed_chargebacks,
                    "duration_seconds": time.time() - start_time,
                }

            # Return success result
            result = {
                "status": "success",
                "message": f"Payment {payment_id} processed successfully",
                "payment_id": payment_id,
                "bank_transaction": bank_transaction_name,
                "journal_entry": journal_entry_name,
                "donation_id": donation.name,
                "amount": payment_data.get("amount", {}).get("value"),
            }

            # Include refund processing results if any
            if refund_results:
                result["refunds_processed"] = refund_results
                # Failures are detected and reported above, before the early return;
                # reaching here means there were none.

            if chargeback_results:
                result["chargebacks_processed"] = chargeback_results

            if activation:
                result["subscription_activation"] = activation
                # A recurring donor whose subscription was not created is the
                # whole of issue #343, and there is no sweep that would find them
                # later. Report failure so Mollie re-delivers on its own retry
                # schedule -- safe because the Bank Transaction and Journal Entry
                # creators are idempotent per payment id, and activation itself
                # is guarded against creating a second subscription. Permanent
                # refusals (a bad interval, missing metadata) are excluded: a
                # retry would produce the identical refusal.
                if activation.get("status") == "error" and not activation.get("permanent"):
                    result["status"] = "error"
                    result["message"] = (
                        f"Payment {payment_id} recorded, but creating the Mollie subscription "
                        f"failed: {activation.get('message')}"
                    )

            duration = time.time() - start_time
            record_operation_performance(
                "unified_webhook_processing", duration, result.get("status") == "success"
            )

            # Add unified state information to result
            if isinstance(result, dict):
                result["unified_processing"] = True
                result["duration_seconds"] = duration

                # Add processing state to response only in debug mode
                if self._debug_mode:
                    result["debug_processing_state"] = {
                        "payment_entry_exists": processing_state.payment_entry_exists,
                        "payment_entry_name": processing_state.payment_entry_name,
                        "payment_history_updated": processing_state.payment_history_updated,
                        "donation_status_updated": processing_state.donation_status_updated,
                        "is_fully_processed": processing_state.is_fully_processed(),
                        "needs_payment_processing": processing_state.needs_payment_processing(),
                        "pending_refunds_count": len(processing_state.pending_refunds),
                    }

            return result

        except Exception as e:
            self.logger.error(f"❌ Payment processing failed for {payment_id}: {e}")
            duration = time.time() - start_time
            record_operation_performance("unified_webhook_processing", duration, False)
            return {
                "status": "error",
                "message": f"Payment processing failed: {str(e)}",
                "payment_id": payment_id,
                "duration_seconds": duration,
            }

    def _handle_partial_processing(
        self, payment_id: str, webhook_data: Dict[str, Any], processing_state, start_time: float
    ) -> Dict[str, Any]:
        """Handle payments that are partially processed."""
        self.logger.info(f"🔄 Payment {payment_id} partially processed, completing missing components")

        # Determine what components need completion
        # NOTE: payment_entry_exists now refers to financial entries (BT + JE)
        missing_components = []
        if not processing_state.payment_entry_exists:
            missing_components.append("financial_entries")  # BT + JE
        if not processing_state.payment_history_updated:
            missing_components.append("payment_history")
        if not processing_state.donation_status_updated:
            missing_components.append("donation_status")

        self.logger.info(f"Missing components for {payment_id}: {missing_components}")

        try:
            # Fetch payment data directly from Mollie API (unified approach)
            payment_data = self._fetch_payment_from_mollie(payment_id)

            # Find the donation for this payment
            donation = find_donation_for_payment_by_id(payment_id)
            if not donation:
                self.logger.error(f"❌ No donation found for payment {payment_id}")
                return {
                    "status": "error",
                    "message": f"No donation found for payment {payment_id}",
                    "payment_id": payment_id,
                }

            # Process missing components based on unified state
            results = []
            journal_entry_name = None
            # A Bank Transaction with no Journal Entry is half a booking, not a
            # completed component -- the same defect as in
            # _handle_new_payment_processing. Tracked separately from `results`
            # because "Journal Entry creation failed (partial)" being a non-empty
            # string does not make `results` falsy, so it could not fail the
            # overall status on its own.
            financial_entries_incomplete = False
            # Components that RAN AND FAILED, tracked for exactly the reason the
            # comment above gives: appending a failure string leaves `results`
            # truthy, so a failure recorded there cannot fail the overall status on
            # its own. Both entries below had that shape -- the payment-history one
            # already did, and the donation-status one arrived with #464's fix. A
            # handler that records a failure and still answers success is the whole
            # of #464 reproduced in the sibling handler.
            component_failures = []

            if "financial_entries" in missing_components:
                # Create Bank Transaction + Journal Entry using new architecture
                financial_result = self._create_donation_financial_entries(donation, payment_data)
                if financial_result:
                    results.append(
                        f"Bank Transaction created: {financial_result.get('bank_transaction_name')}"
                    )
                    if financial_result.get("journal_entry_name"):
                        results.append(f"Journal Entry created: {financial_result.get('journal_entry_name')}")
                        journal_entry_name = financial_result.get("journal_entry_name")
                    else:
                        results.append("Journal Entry creation failed (partial)")
                        financial_entries_incomplete = True
                else:
                    results.append("Financial entries creation failed")
                    financial_entries_incomplete = True

            # NOTE: subscription activation is deliberately NOT called here.
            # This branch is currently unreachable -- needs_payment_processing()
            # is `not is_fully_processed()`, so process_payment_webhook's else
            # can never be taken -- and if it is ever revived, activation would
            # need the same ordering guarantee it has in the new-payment path
            # (it must precede _update_donation_status, which only runs here when
            # "donation_status" is among the missing components).

            if "donation_status" in missing_components:
                status_failure = self._update_donation_status(donation, payment_data)
                if status_failure:
                    results.append(f"Donation status update failed: {status_failure}")
                    component_failures.append("donation status")
                else:
                    results.append("Donation status updated")

            if "payment_history" in missing_components:
                # Try to get existing journal entry name from database if not created above.
                # Journal Entry has no `reference_no` column (that is a Payment Entry field);
                # the donation Journal Entry creator stores the Mollie payment id in
                # `cheque_no`, so we must match on that. Querying `reference_no` here raised
                # "Unknown column 'reference_no'" and aborted the whole partial-processing
                # backfill whenever the JE had to be looked up from the DB.
                if not journal_entry_name:
                    journal_entry_name = resolve_journal_entry_by_reference(
                        payment_id, mollie_amount_or_none(payment_data)
                    )
                if self._update_donation_payment_history_atomic(donation, payment_data, journal_entry_name):
                    results.append("Donation payment history updated")
                else:
                    results.append("Donation payment history update failed")
                    component_failures.append("donation payment history")

                # Also update the Donor record. Returns False (it does not raise)
                # for a real failure, and was recorded on success only -- so a
                # failure here left `component_failures` empty and the handler
                # reported success. Same class as the sibling write above and as the
                # forward path's #449; recorded the same way at :862.
                # (The Member-side write below this block is #713's permanent
                # no-op and cannot fail, so it is no longer part of this class.)
                if self._update_donor_record(donation, payment_data):
                    results.append("Donor record updated")
                else:
                    results.append("Donor record update failed")
                    component_failures.append("donor_history")
                # #713: a permanent no-op (see its docstring) that always returns
                # True, so no result string is appended here -- "Member payment
                # history updated" would misreport that a row was written.
                self._update_member_payment_history(donation, payment_data)

            # CRITICAL FIX: Also handle refund payment history backfill during partial processing
            # This ensures that when main payment history is missing, we also check for missing refund history
            #
            # `refund_history_count > 0` used to be the only signal read here, so a
            # failed save (which also returns a count of 0) was silently read as
            # "nothing to backfill" -- component_failures stayed empty and the
            # handler answered success (#478). The failure reason is now checked
            # first and fed into component_failures like the other writers above,
            # so a failed backfill fails the status instead of reading as a no-op.
            if donation and processing_state.payment_history_missing:
                refund_history_count, refund_history_failure = self._update_missing_payment_history(
                    donation, payment_id, processing_state.payment_history_missing
                )
                if refund_history_failure:
                    results.append(f"Refund payment history backfill failed: {refund_history_failure}")
                    component_failures.append("refund payment history")
                elif refund_history_count > 0:
                    results.append(f"Backfilled {refund_history_count} refund payment history entries")

            result = {
                "status": (
                    "success"
                    if results and not financial_entries_incomplete and not component_failures
                    else "error"
                ),
                "message": f"Partial processing completed: {', '.join(results)}",
                "component_failures": component_failures,
                "payment_id": payment_id,
                "components_processed": results,
            }

            duration = time.time() - start_time
            record_operation_performance(
                "unified_webhook_processing", duration, result.get("status") == "success"
            )

            # Add partial processing information
            if isinstance(result, dict):
                result["partial_processing"] = True
                result["completed_components"] = missing_components
                result["duration_seconds"] = duration

            return result

        except Exception as e:
            self.logger.error(f"❌ Partial processing completion failed for {payment_id}: {e}")
            duration = time.time() - start_time
            record_operation_performance("unified_webhook_processing", duration, False)
            return {
                "status": "error",
                "message": f"Partial processing completion failed: {str(e)}",
                "payment_id": payment_id,
                "missing_components": missing_components,
                "duration_seconds": duration,
            }

    def _donation_over_reversal_note(
        self, payment_id: str, amount: float, forward_doctype: str, forward_name: str
    ) -> Optional[str]:
        """Describe this donation reversal if it takes the reversed total above the payment, else None.

        Read BEFORE booking (the total then excludes this reversal); flagged after it booked. The
        reversal is booked as Mollie reports it: Mollie documents that ``amountRefunded`` may exceed
        the payment amount, and a refusal would leave a real bank outflow unbooked (#3419 ruling).
        """
        from ..utils.reversal_idempotency import forward_payment_amount, total_reversed

        paid = forward_payment_amount(forward_doctype, forward_name)
        already = total_reversed(payment_id)
        if flt(already + flt(amount), 2) <= paid:
            return None
        return (
            f"Reversal of {flt(amount, 2)} on payment {payment_id} takes the reversed total above the "
            f"payment: forward {forward_doctype} {forward_name} amount {paid}, already reversed {already}, "
            f"this reversal {flt(amount, 2)}"
        )

    def _flag_donation_over_reversal(self, note: Optional[str], donation_name: str) -> None:
        if note:
            self.logger.error(f"⚠️ {note}")
            frappe.log_error(
                title="Mollie Reversal Over Payment",
                message=note,
                reference_doctype="Donation",
                reference_name=donation_name,
            )

    def _book_donation_reversal(
        self,
        donation_doc,
        payment_id: str,
        reversal_type: str,
        reversal_id: str,
        amount: float,
        reversal_date: Optional[str],
        description: str,
        forward_doctype: str,
        forward_name: Optional[str],
    ) -> Optional[Tuple[str, str]]:
        """Book a donation reversal mirroring the artefact the forward payment created.

        Returns ``(doctype, name)`` of the reversal booking, or None on failure.

        The two forward artefacts do not post the same thing, so one reversal
        shape cannot serve both:

        ==========================  =====================================
        forward booking             GL posting
        ==========================  =====================================
        Journal Entry               Dr Mollie Clearing / Cr Donation Income
        Payment Entry ("Receive")   Dr Mollie Bank / Cr Receivable
        ==========================  =====================================

        Only the Journal Entry recognises income. Reversing a Payment-Entry-booked
        donation with a Journal Entry would debit income this payment never
        recognised and leave the receivable it *did* clear still cleared.
        Donations booked as Payment Entries are not hypothetical -- that was the
        older donation flow (#370).

        Note this reversing Payment Entry carries no invoice ``references``, so the
        "cannot allocate against a settled invoice" limit that rules a reversing
        Payment Entry out for *dues* does not apply here.
        """
        if forward_doctype == "Payment Entry":
            return self._book_donation_reversal_as_payment_entry(
                donation_doc=donation_doc,
                payment_id=payment_id,
                reversal_type=reversal_type,
                reversal_id=reversal_id,
                amount=amount,
                reversal_date=reversal_date,
                description=description,
                forward_payment_entry=forward_name,
            )
        return self._book_donation_reversal_as_journal_entry(
            donation_doc=donation_doc,
            payment_id=payment_id,
            reversal_type=reversal_type,
            reversal_id=reversal_id,
            amount=amount,
            reversal_date=reversal_date,
            description=description,
        )

    @staticmethod
    def _book_donation_reversal_as_payment_entry(
        donation_doc,
        payment_id: str,
        reversal_type: str,
        reversal_id: str,
        amount: float,
        reversal_date: Optional[str],
        description: str,
        forward_payment_entry: str,
    ) -> Optional[Tuple[str, str]]:
        """Reverse a Payment-Entry-booked donation in kind: Dr Receivable / Cr Bank.

        That is the mirror of the forward "Receive" posting (Dr Bank / Cr
        Receivable), which is what this docstring used to state -- it named the
        posting being reversed rather than the one this method makes. The code was
        right: ``payment_type="Pay"`` puts the bank in ``paid_from`` (credited) and
        the donation receivable in ``paid_to`` (debited), so the money leaves and
        the receivable is restored.
        """
        from ..utils.unified_payment_entry_creator import create_unified_payment_entry

        pe = create_unified_payment_entry(
            donation_doc=donation_doc,
            mollie_payment_id=payment_id,
            amount=amount,
            payment_type="Pay",
            reference_suffix=f"_{reversal_type}_{reversal_id}",
            refund_date=reversal_date,
            description=description,
            forward_payment_entry=forward_payment_entry,
        )
        return ("Payment Entry", pe.name) if pe else None

    def _book_donation_reversal_as_journal_entry(
        self,
        donation_doc,
        payment_id: str,
        reversal_type: str,
        reversal_id: str,
        amount: float,
        reversal_date: Optional[str],
        description: str,
    ) -> Optional[Tuple[str, str]]:
        """Reverse a Journal-Entry-booked donation the way it was booked: BT + JE.

        The two writes are one operation. A Journal Entry failure after the Bank
        Transaction is written leaves a phantom withdrawal on the clearing account
        -- an unreconciled bank line for money that was never booked out, which
        then has to be found and removed by hand.

        Compensated explicitly rather than with a savepoint. A savepoint cannot
        cover this: ``reconcile_bank_transaction_with_journal_entry`` calls
        ``frappe.db.commit()``, and a commit destroys every open savepoint, so
        releasing it afterwards
        raises ``(1305, 'SAVEPOINT ... does not exist')`` -- which then *replaces*
        the real error. Measured here, not assumed; it is the same trap CLAUDE.md
        records for deadlocks. Code that commits internally cannot be wrapped in a
        savepoint, so the rollback has to be a real compensating write.
        """
        from verenigingen.verenigingen_payments.services import journal_entry_booking_support
        from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
            get_bank_transaction_creator,
        )

        from ..utils.reversal_idempotency import build_reversal_key

        reference = build_reversal_key(payment_id, reversal_type, reversal_id)
        bt_creator = get_bank_transaction_creator()
        config = bt_creator.get_mollie_bank_account_config()
        if config.get("error"):
            message = (
                f"Cannot book {reversal_type} {reversal_id} for payment {payment_id}: "
                f"Mollie configuration error: {config['error']}"
            )
            self.logger.error(f"❌ {message}")
            frappe.log_error(title="Mollie Reversal Booking Failed", message=message)
            return None

        # The refund Journal Entry resolves its company this way; refuse HERE, before the
        # Bank Transaction is written, so a refusal cannot strand a bank line (#3901).
        journal_entry_booking_support.resolve_donation_company(donation_doc)

        party_type = party = bank_party_name = None
        if donation_doc.donor:
            donor = frappe.db.get_value("Donor", donation_doc.donor, ["donor_name", "customer"], as_dict=True)
            if donor:
                bank_party_name = donor.get("donor_name")
                if donor.get("customer"):
                    party_type, party = "Customer", donor.get("customer")

        parsed_date = self._parse_reversal_date(reversal_date)

        currency = self._resolve_bank_currency(config)

        from verenigingen.verenigingen_payments.services.donation_refund_journal_entry_creator import (
            get_donation_refund_journal_entry_creator,
        )

        def book_journal_entry(bank_transaction_name: str) -> Optional[str]:
            return get_donation_refund_journal_entry_creator().create_refund_journal_entry(
                refund_id=reversal_id,
                refund_amount=amount,
                refund_date=reversal_date,
                donation_doc=donation_doc,
                original_payment_id=payment_id,
                bank_transaction_name=bank_transaction_name,
                reversal_type=reversal_type,
                description=description,
            )

        return self._create_reversal_bank_transaction_and_journal_entry(
            bt_creator=bt_creator,
            config=config,
            subject_name=donation_doc.name,
            book_journal_entry=book_journal_entry,
            payment_id=payment_id,
            reversal_type=reversal_type,
            reversal_id=reversal_id,
            amount=amount,
            reference=reference,
            parsed_date=parsed_date,
            currency=currency,
            party_type=party_type,
            party=party,
            bank_party_name=bank_party_name,
        )

    def _book_dues_reversal(
        self,
        forward_payment_entry: str,
        payment_id: str,
        reversal_type: str,
        reversal_id: str,
        amount: float,
        reversal_date: Optional[str],
        description: str,
    ) -> Tuple[Optional[Tuple[str, str]], Optional[str]]:
        """Reverse a dues payment against the Sales Invoice it settled: BT + JE.

        Not a reversing Payment Entry, and not a cancel of the forward one --
        ``DuesReversalJournalEntryCreator``'s module docstring carries the
        measurements for both. Booked as Bank Transaction + Journal Entry because
        that is what the forward dues booking was too (Bank Transaction + Payment
        Entry, reconciled), so the clearing account keeps a bank line for every
        movement on it.

        Returns ``((doctype, name), None)`` on success and ``(None, reason)`` on
        failure. The reason travels back to the webhook response rather than only
        to the Error Log: every refusal here is permanent for that reversal -- a
        redelivery takes the same branch -- so an operator who sees only a generic
        "failed to book" has a silently unrecoverable refund, which is the class
        #635 exists to close.
        """
        from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
            get_bank_transaction_creator,
        )
        from verenigingen.verenigingen_payments.services.dues_reversal_journal_entry_creator import (
            get_dues_reversal_journal_entry_creator,
        )

        from ..utils.reversal_idempotency import build_reversal_key

        creator = get_dues_reversal_journal_entry_creator()

        # Validated BEFORE the Bank Transaction is written: a refusal after it
        # would leave a phantom withdrawal to compensate away.
        legs = creator.build_legs(forward_payment_entry, amount)
        if legs.get("error"):
            message = f"Cannot book {reversal_type} {reversal_id} for payment {payment_id}: {legs['error']}"
            self.logger.error(f"❌ {message}")
            frappe.log_error("Mollie Dues Reversal Not Bookable", message)
            return None, message

        bt_creator = get_bank_transaction_creator()
        config = bt_creator.get_mollie_bank_account_config()
        if config.get("error"):
            message = (
                f"Cannot book {reversal_type} {reversal_id} for payment {payment_id}: "
                f"Mollie configuration error: {config['error']}"
            )
            self.logger.error(f"❌ {message}")
            frappe.log_error("Mollie Reversal Booking Failed", message)
            return None, message

        # The bank line and the Journal Entry must be about the SAME account, or
        # reconciling them posts a withdrawal on one account against a credit on
        # another. The credit account is the forward entry's own ``paid_to`` --
        # where the money actually landed -- and the dues route has fallbacks that
        # can put that somewhere other than the configured Mollie clearing account
        # (a company-specific "Mollie" account, or the company default bank). Refuse
        # rather than credit an account this payment never entered.
        bank_gl_account = config["clearing_account"]
        if bank_gl_account != legs["credit_account"]:
            message = (
                f"Cannot book {reversal_type} {reversal_id} for payment {payment_id}: the forward "
                f"Payment Entry {forward_payment_entry} received into {legs['credit_account']}, but "
                f"the Mollie Bank Account {config['bank_account']} posts to {bank_gl_account}. "
                f"Reversing would credit an account the payment never entered."
            )
            self.logger.error(f"❌ {message}")
            frappe.log_error("Mollie Dues Reversal Account Mismatch", message)
            return None, message

        bank_party_name = None
        if legs["party_type"] == "Customer" and legs["party"]:
            bank_party_name = frappe.db.get_value("Customer", legs["party"], "customer_name")

        parsed_date = self._parse_reversal_date(reversal_date)

        def book_journal_entry(bank_transaction_name: str) -> Optional[str]:
            return creator.create_reversal_journal_entry(
                legs=legs,
                reversal_id=reversal_id,
                amount=amount,
                posting_date=parsed_date,
                forward_payment_entry=forward_payment_entry,
                original_payment_id=payment_id,
                bank_transaction_name=bank_transaction_name,
                reversal_type=reversal_type,
                description=description,
            )

        booking = self._create_reversal_bank_transaction_and_journal_entry(
            bt_creator=bt_creator,
            config=config,
            subject_name=forward_payment_entry,
            book_journal_entry=book_journal_entry,
            payment_id=payment_id,
            reversal_type=reversal_type,
            reversal_id=reversal_id,
            amount=amount,
            reference=build_reversal_key(payment_id, reversal_type, reversal_id),
            parsed_date=parsed_date,
            currency=self._resolve_bank_currency(config),
            party_type=legs["party_type"],
            party=legs["party"],
            bank_party_name=bank_party_name,
        )
        return booking, None if booking else "the Bank Transaction or Journal Entry could not be written"

    def _create_reversal_bank_transaction_and_journal_entry(
        self,
        bt_creator,
        config,
        subject_name: str,
        book_journal_entry,
        payment_id: str,
        reversal_type: str,
        reversal_id: str,
        amount: float,
        reference: str,
        parsed_date,
        currency: Optional[str],
        party_type: Optional[str],
        party: Optional[str],
        bank_party_name: Optional[str],
    ) -> Optional[Tuple[str, str]]:
        """The two writes that must land together, or not at all.

        ``book_journal_entry`` takes the Bank Transaction's name and returns the
        Journal Entry's, or None. Donations and dues post different entries -- one
        debits income, the other a receivable against its invoice -- but the
        compensating write is the same operation either way, and it is the part
        that is easy to get wrong, so there is one copy of it rather than two.
        ``subject_name`` is what the bank line is about (the Donation, or the
        Payment Entry being reversed).
        """
        bank_transaction_name = bt_creator.create_from_dict(
            transaction_data={
                "date": parsed_date,
                "amount": -float(amount),  # withdrawal: money leaves the clearing account
                "currency": currency,
                "reference_number": reference,
                "description": f"Mollie {reversal_type.capitalize()}: {subject_name} | {reversal_id}",
                "party_type": party_type,
                "party": party,
                "bank_party_name": bank_party_name,
                # The reference is build_reversal_key(): this webhook's own idempotency key, so
                # the database must refuse a concurrent duplicate delivery (#1349, #1267).
                SYSTEM_ISSUED_FIELDNAME: 1,
            },
            bank_account=config["bank_account"],
            company=config["company"],
            source_type=f"Mollie {reversal_type.capitalize()}",
        )
        if not bank_transaction_name:
            message = (
                f"Cannot book {reversal_type} {reversal_id} for payment {payment_id}: "
                f"Bank Transaction creation failed"
            )
            self.logger.error(f"❌ {message}")
            frappe.log_error(title="Mollie Reversal Booking Failed", message=message)
            return None

        journal_entry_name = book_journal_entry(bank_transaction_name)
        if not journal_entry_name:
            if self._keep_bank_transaction_for_live_journal_entry(
                bank_transaction_name, reference, reversal_type, reversal_id, payment_id
            ):
                return None
            message = (
                f"Cannot book {reversal_type} {reversal_id} for payment {payment_id}: "
                f"Journal Entry creation failed after Bank Transaction {bank_transaction_name}; "
                f"withdrawing the Bank Transaction"
            )
            self.logger.error(f"❌ {message}")
            frappe.log_error(title="Mollie Reversal Booking Failed", message=message)
            self._withdraw_bank_transaction(bank_transaction_name)
            return None

        return ("Journal Entry", journal_entry_name)

    def _keep_bank_transaction_for_live_journal_entry(
        self,
        bank_transaction_name: str,
        reference: str,
        reversal_type: str,
        reversal_id: str,
        payment_id: str,
    ) -> bool:
        """True when a LIVE Journal Entry still books this reversal, so its bank line must stay (#2754).

        The creators return None for every failed booking, a cleanly cancelled entry
        and one whose discard was blocked alike (a failed ``cancel()`` is only known
        to have worked by re-reading, #926). In the blocked case the entry is at
        ``docstatus=1``: withdrawing the Bank Transaction then leaves a posted
        reversal with no bank line. Asked of the database, not inferred from the
        creator's return value, so it also covers a creator that raised after its
        submit landed. A draft is not live (``resolve_journal_entry_by_reference``
        finishes it on redelivery), so it is not handled here.

        Nothing is reconciled automatically: the entry's submit failed, so its
        ledger rows are not known to be complete.
        """
        live_journal_entry = frappe.db.get_value(
            "Journal Entry", {"cheque_no": reference, "docstatus": 1}, "name"
        )
        if not live_journal_entry:
            return False
        message = (
            f"Cannot book {reversal_type} {reversal_id} for payment {payment_id}: its Journal Entry "
            f"{live_journal_entry} failed to post but could not be cancelled and is still live, so "
            f"Bank Transaction {bank_transaction_name} was KEPT rather than withdrawn. Check "
            f"{live_journal_entry}'s ledger rows, then reconcile the two by hand."
        )
        self.logger.error(f"❌ {message}")
        frappe.log_error(title="Mollie Reversal Needs Manual Reconciliation", message=message)
        return True

    def _withdraw_bank_transaction(self, bank_transaction_name: str) -> None:
        """Undo a Bank Transaction whose Journal Entry never arrived.

        Cancelled, not deleted, for the same reasons as
        :func:`journal_entry_booking_support.discard_unposted_journal_entry`:
        ``frappe.model.delete_doc`` runs ``check_permission_and_not_submitted``
        *before* its ``if not force:`` guard, so ``force=True`` cannot remove a
        submitted document anyway, and a cancelled row is auditable.

        A leftover here is not harmless. A Bank Transaction that is still submitted
        (the cancel failed) is returned by ``BankTransactionCreator``'s existence
        check on the next delivery, and the Journal Entry is then reconciled against
        an unwanted withdrawal. (A *cancelled* row is ignored by that check and frees
        its reference key, #2626.) So the outcome is re-read and reported rather than
        assumed.
        """
        try:
            bt = frappe.get_doc("Bank Transaction", bank_transaction_name)
            if bt.docstatus == 1:
                bt.cancel()
        except Exception as cleanup_error:  # failed-write-ok: reported-elsewhere
            self.logger.error(f"Could not cancel Bank Transaction {bank_transaction_name}: {cleanup_error}")

        docstatus = frappe.db.get_value("Bank Transaction", bank_transaction_name, "docstatus")
        if docstatus != 2:
            message = (
                f"Bank Transaction {bank_transaction_name} is at docstatus={docstatus} after its "
                f"Journal Entry failed. It is an unreconciled withdrawal for money that was never "
                f"booked out, and because it is still active the creator's existence check will "
                f"adopt it on the next delivery of this reversal. Cancel it by hand."
            )
            self.logger.error(f"❌ {message}")
            frappe.log_error(title="Mollie Reversal Cleanup Failed", message=message)

    @staticmethod
    def _resolve_bank_currency(config: dict) -> Optional[str]:
        """Currency of the account we are booking against -- never a hardcoded literal.

        ERPNext rejects a Bank Transaction whose currency differs from its
        account's, and a hardcoded "EUR" is invisible until it meets a company
        that is not in that currency.

        Resolved the way ERPNext itself does it: Bank Account -> Account.
        ``account_currency`` (``bank_transaction.py:69``). ``Bank Account`` has NO
        ``account_currency`` field of its own, so reading one off it raises
        OperationalError 1054 rather than returning a falsy value -- no ``or``
        fallback beside it can rescue that.
        """
        currency = None
        gl_account = frappe.db.get_value("Bank Account", config["bank_account"], "account")
        if gl_account:
            currency = frappe.db.get_value("Account", gl_account, "account_currency")
        return currency or frappe.db.get_value("Company", config["company"], "default_currency")

    def _reversal_date_or_today(self, reversal_date, reversal_type, reversal_id):
        """The reversal's own date, or today when no active Fiscal Year covers it (#1806).

        Booking on Mollie's own date (rather than today) means a reversal of an old
        payment can land outside every Fiscal Year, and the Journal/Payment Entry is
        then refused for good while Mollie retries and gives up. Booking on today
        is what happened before the date was carried, so it is the no-worse fallback.
        The Fiscal Year is looked up without a company: the company is not known
        this early, and a company-specific year is the rarer setup.
        """
        if not reversal_date:
            return reversal_date
        from erpnext.accounts.utils import get_fiscal_year

        parsed = self._parse_reversal_date(reversal_date)
        if get_fiscal_year(parsed, verbose=0, raise_on_missing=False):
            return parsed
        today = frappe.utils.getdate()
        frappe.log_error(
            title="Mollie Reversal Date Outside Fiscal Year",
            message=(
                f"{reversal_type} {reversal_id} is dated {parsed}, which is in no active Fiscal Year; "
                f"booking it on {today} instead."
            ),
        )
        return today

    @staticmethod
    def _parse_reversal_date(reversal_date):
        """Mollie sends ISO strings; downstream wants a date.

        A timestamp becomes the SITE-local day (#2162): dateutil's ``.date()`` kept the UTC
        wall-clock day, so a 23:30 UTC reversal booked a day early east of UTC.
        """
        if isinstance(reversal_date, str):
            from ...utils.timezone_utils import mollie_timestamp_to_local_date

            return mollie_timestamp_to_local_date(reversal_date) or frappe.utils.getdate()
        return reversal_date or frappe.utils.getdate()

    def _repair_reversal_history(
        self,
        payment_id: str,
        reversal_ref: Tuple[str, str],
        amount: float,
        reversal_date: Optional[str],
        reversal_id: str,
        reversal_type: str,
    ) -> Tuple[bool, Optional[str]]:
        """Write the payment-history row for an ALREADY-booked reversal, if missing.

        The sibling route says it best, and has said it for longer: "Skipping the
        booking must not skip the repair" (``_process_pending_refunds``). Without
        this, a history write that failed on delivery 1 is permanent -- delivery 2
        matches ``find_booked_reversal``, returns early, and the row never appears.
        ``_update_missing_payment_history`` cannot substitute: it is built from a
        Payment-Entry-only query, so a JE-booked reversal is never in it.

        Returns ``(ok, error)``: ``(True, None)`` when the repair succeeded or there
        was nothing to do, ``(False, reason)`` when it failed -- so the caller can
        refuse to report success. An earlier version returned the error string alone
        and None for success, which reads backwards (truthy meaning failure) and is
        the shape ``failed_write_validator`` flags, correctly: it cannot tell that
        convention from a write whose failure is discarded.
        """
        from ..utils.webhook_utilities import get_donation_by_payment_id

        doctype, name = reversal_ref
        try:
            donation_doc = get_donation_by_payment_id(payment_id)
            if not donation_doc:
                return True, None

            link_field = "journal_entry" if doctype == "Journal Entry" else "payment_entry"
            if any(getattr(p, link_field, None) == name for p in (donation_doc.payments or [])):
                return True, None

            donation_doc.flags.ignore_validate_update_after_submit = True
            donation_doc.append(
                "payments",
                _reversal_history_row(
                    doctype,
                    name,
                    amount,
                    self._parse_reversal_date(reversal_date),
                    reversal_id,
                    reversal_type,
                ),
            )
            donation_doc.save()
            self.logger.info(f"✅ Repaired missing {reversal_type} history row for {doctype} {name}")
            return True, None
        except Exception as err:
            self.logger.error(f"❌ Could not repair {reversal_type} history row: {err}")
            frappe.log_error(
                title="Reversal History Repair Failed",
                message=f"Reversal history repair failed for {payment_id} {reversal_id}: {err}",
            )
            return False, str(err)

    def _hold_if_payment_unmatched(self, payment_id, reversal_type, reversal_id, amount):
        """#2542: a reversal of a payment that matched no invoice is HELD, not retried.

        Only when the payment IS recorded (a Bank Transaction exists); a payment this site has
        never seen stays an error, since its forward delivery may simply not have arrived.
        Returns the ``held`` result, or None when this is not that case.
        """
        from ..utils.held_reversals import hold_unmatched_reversal, unmatched_payment_bank_transaction

        bank_transaction = unmatched_payment_bank_transaction(payment_id)
        if not bank_transaction:
            return None
        todo = hold_unmatched_reversal(payment_id, reversal_type, reversal_id, amount, bank_transaction)
        message = (
            f"{reversal_type.capitalize()} {reversal_id} held: payment {payment_id} was never matched "
            f"to an invoice (Bank Transaction {bank_transaction}); staff alerted (ToDo {todo or 'none, no Treasurer user'})"
        )
        self.logger.warning(message)
        return {
            "status": "held",
            "message": message,
            "payment_id": payment_id,
            f"{reversal_type}_id": reversal_id,
            "bank_transaction": bank_transaction,
            "todo": todo,
        }

    def process_reversal_webhook(
        self,
        payment_id: str,
        reversal_id: str,
        amount: float,
        reversal_type: str,
        reversal_date: Optional[str] = None,
        reason: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """
        Generic reversal processor - handles refunds, chargebacks, and other payment reversals.

        Args:
            payment_id: Mollie payment ID
            reversal_id: ID of the reversal (refund_id or chargeback_id)
            amount: Reversal amount
            reversal_type: Type of reversal ("refund" or "chargeback")
            reversal_date: Date of the reversal (optional)
            reason: Reason dict for chargebacks (optional, contains code and description)

        Returns:
            Dict with processing results
        """
        start_time = time.time()

        try:
            # Input validation
            ALLOWED_REVERSAL_TYPES = {"refund", "chargeback"}
            if reversal_type not in ALLOWED_REVERSAL_TYPES:
                error_msg = f"Invalid reversal_type: {reversal_type}. Must be one of {ALLOWED_REVERSAL_TYPES}"
                self.logger.error(error_msg)
                return {
                    "status": "error",
                    "message": error_msg,
                    "payment_id": payment_id,
                    "reversal_id": reversal_id,
                }

            # Validate amount is positive
            if amount <= 0:
                error_msg = f"Invalid amount: {amount}. Amount must be greater than 0"
                self.logger.error(error_msg)
                return {
                    "status": "error",
                    "message": error_msg,
                    "payment_id": payment_id,
                    "reversal_id": reversal_id,
                    f"{reversal_type}_id": reversal_id,
                }

            self.logger.info(
                f"🔄 Processing {reversal_type} webhook for {reversal_id} (payment: {payment_id})"
            )
            reversal_date = self._reversal_date_or_today(reversal_date, reversal_type, reversal_id)

            # What did the forward payment actually book? Do NOT re-classify the
            # Mollie payment: the forward path mutates the classifier's own inputs
            # (Donor.mollie_subscription_id / mollie_customer_id are overwritten on
            # every webhook), and chargeback windows run months, so a reversal could
            # classify differently from the booking it is meant to reverse. What was
            # booked is a recorded fact -- read it (#370).
            from ..utils.reversal_idempotency import (
                AMBIGUOUS,
                build_reversal_key,
                find_booked_payment,
                find_booked_reversal,
            )

            booked = find_booked_payment(payment_id)

            if not booked:
                held = self._hold_if_payment_unmatched(payment_id, reversal_type, reversal_id, amount)
                if held:
                    return held
                return {
                    "status": "error",
                    "message": f"Cannot process {reversal_type} - original payment {payment_id} not booked",
                    "payment_id": payment_id,
                    f"{reversal_type}_id": reversal_id,
                }

            booked_type, booked_doctype, booked_name = booked

            if booked_type == AMBIGUOUS:
                # Both a Journal Entry and a Payment Entry claim this payment. Refuse
                # rather than guess: silently preferring one artefact is what produced
                # this class of bug. Loud, and 2xx so Mollie stops redelivering.
                message = (
                    f"Cannot process {reversal_type} - payment {payment_id} is booked as more than "
                    f"one artefact; refusing to guess which to reverse"
                )
                self.logger.error(message)
                frappe.log_error(title="Mollie Reversal Ambiguous Booking", message=message)
                return {
                    "status": "ignored",
                    "message": message,
                    "payment_id": payment_id,
                    f"{reversal_type}_id": reversal_id,
                }

            # Has this reversal already been booked -- as ANY artefact? The routes
            # book different doctypes under one key, so a Payment-Entry-only check
            # could not see a Journal Entry the sweep had already written.
            reference_pattern = build_reversal_key(payment_id, reversal_type, reversal_id)
            existing = find_booked_reversal(reference_pattern, flt(amount))
            existing_reversal = existing[1] if existing else None

            if existing_reversal:
                self.logger.info(
                    f"✅ {reversal_type.capitalize()} {reversal_id} already processed: {existing_reversal}"
                )
                # Skipping the booking must not skip the repair. A history write that
                # failed on an earlier delivery is only fixable HERE -- every later
                # delivery lands on this branch.
                repaired, repair_failure = (
                    self._repair_reversal_history(
                        payment_id=payment_id,
                        reversal_ref=existing,
                        amount=amount,
                        reversal_date=reversal_date,
                        reversal_id=reversal_id,
                        reversal_type=reversal_type,
                    )
                    if booked_type == "donation"
                    else (True, None)
                )
                result = {
                    "status": "success" if repaired else "error",
                    "message": (
                        f"{reversal_type.capitalize()} {reversal_id} already processed"
                        if repaired
                        else (
                            f"{reversal_type.capitalize()} {reversal_id} already booked as "
                            f"{existing[0]} {existing[1]}, but its payment history row could not "
                            f"be written ({repair_failure})"
                        )
                    ),
                    "payment_id": payment_id,
                    f"{reversal_type}_id": reversal_id,
                    "existing_reference": existing_reversal,
                    "idempotent": True,
                }
                if not repaired:
                    result["history_failure"] = repair_failure
                return result

            from ..utils.webhook_utilities import get_donation_by_payment_id, standardized_webhook_response

            # Build description based on reversal type
            if reversal_type == "chargeback" and reason:
                reason_text = f"{reason.get('code', 'unknown')}: {reason.get('description', '')}"
                description = f"Chargeback {reversal_id} - Reason: {reason_text}"
            else:
                description = f"{reversal_type.capitalize()} {reversal_id} of €{amount:.2f}"

            donation_doc = None
            reversal_ref_doctype = None
            reversal_ref_name = None
            booking_failure = None
            over_note = None

            if booked_type == "donation":
                donation_doc = get_donation_by_payment_id(payment_id)
                if not donation_doc:
                    # The forward Journal Entry exists but its Donation does not --
                    # inconsistent state, not a routine miss. Say so.
                    message = (
                        f"Payment {payment_id} is booked as {booked_doctype} {booked_name} but its "
                        f"Donation could not be found"
                    )
                    self.logger.error(message)
                    frappe.log_error(title="Mollie Reversal Orphaned Booking", message=message)
                    return standardized_webhook_response("ignored", message, payment_id=payment_id)

                over_note = self._donation_over_reversal_note(payment_id, amount, booked_doctype, booked_name)
                booking = self._book_donation_reversal(
                    donation_doc=donation_doc,
                    payment_id=payment_id,
                    reversal_type=reversal_type,
                    reversal_id=reversal_id,
                    amount=amount,
                    reversal_date=reversal_date,
                    description=description,
                    forward_doctype=booked_doctype,
                    forward_name=booked_name,
                )
                if booking:
                    reversal_ref_doctype, reversal_ref_name = booking
            elif booked_type == "dues":
                # Dues reverse against a Sales Invoice, which needs a Journal Entry
                # referencing that invoice so its outstanding amount is restored -- a
                # reversing Payment Entry cannot be allocated to a settled invoice
                # (#635).
                booking, booking_failure = self._book_dues_reversal(
                    forward_payment_entry=booked_name,
                    payment_id=payment_id,
                    reversal_type=reversal_type,
                    reversal_id=reversal_id,
                    amount=amount,
                    reversal_date=reversal_date,
                    description=description,
                )
                if booking:
                    reversal_ref_doctype, reversal_ref_name = booking
            else:
                # No third type exists today; say so rather than book something
                # against a payment nobody has decided the shape of.
                message = (
                    f"Reversal of a {booked_type} payment is not implemented "
                    f"(payment {payment_id} booked as {booked_doctype} {booked_name})"
                )
                self.logger.error(message)
                frappe.log_error(title="Mollie Reversal Not Implemented", message=message)
                return {
                    "status": "not_implemented",
                    "message": message,
                    "payment_id": payment_id,
                    f"{reversal_type}_id": reversal_id,
                }

            # Update donation payment history for reversals. Keyed on the name the
            # booker returned -- re-fetching the whole document to ask whether it
            # exists is a wasted read, and it turned "the booker succeeded" into
            # "frappe.get_doc raised" for anything the DB cannot hand back.
            #
            # `donation_doc` is part of the condition, not an assumption: a dues
            # reversal books with no Donation behind it, and this block would then
            # dereference None, catch its own AttributeError, and report a reversal
            # that DID post to the ledger as a failure.
            history_failure = None
            if reversal_ref_name and donation_doc:
                try:
                    # Parse reversal date to proper format (site-local day, #2162)
                    parsed_date = self._parse_reversal_date(reversal_date)

                    # Append payment history entry for reversal
                    donation_doc.reload()

                    # Allow modifying submitted document
                    donation_doc.flags.ignore_validate_update_after_submit = True

                    history_row = {
                        "amount": -float(amount),  # Negative for reversals
                        "payment_date": parsed_date,
                        "mollie_payment_id": reversal_id,  # Store reversal ID
                        "payment_status": "Refunded" if reversal_type == "refund" else "Chargeback",
                        "payment_method": "Mollie",
                    }
                    # Donation Payment carries BOTH a payment_entry and a journal_entry
                    # link. Record the artefact actually booked: putting a Journal Entry
                    # name into payment_entry (a Link to Payment Entry) is a broken link.
                    if reversal_ref_doctype == "Journal Entry":
                        history_row["journal_entry"] = reversal_ref_name
                    else:
                        history_row["payment_entry"] = reversal_ref_name
                    donation_doc.append("payments", history_row)
                    donation_doc.save()
                    self.logger.info(f"✅ Updated payment history with {reversal_type} entry")
                except Exception as hist_err:
                    # Recorded, NOT swallowed. This used to log and fall through to
                    # `if reversal_ref_name:` -> success, so a booked reversal whose
                    # history row does not exist answered 200 and Mollie never
                    # re-delivered. develop fixed exactly this class on the forward
                    # path (#449, `history_failures`); this is the same defect in the
                    # same file. Nothing self-heals it either --
                    # _update_missing_payment_history is built from a
                    # Payment-Entry-only query, so a JE-booked reversal is never in it.
                    history_failure = str(hist_err)
                    self.logger.error(f"❌ Failed to update payment history for {reversal_type}: {hist_err}")
                    frappe.log_error(
                        title="Reversal Payment History Update Error",
                        message=f"Payment history update failed for {donation_doc.name} {reversal_type}: {hist_err}",
                    )

            # After the history write: a failing log_error must not strand a booked reversal without its
            # Donation row, which redelivery (answered "already processed") would never repair (#3419).
            if reversal_ref_name:
                self._flag_donation_over_reversal(over_note, donation_doc.name if donation_doc else None)

            # Create standardized result
            if reversal_ref_name and not history_failure:
                result = standardized_webhook_response(
                    "success",
                    f"{reversal_type.capitalize()} {reversal_ref_doctype} created: {reversal_ref_name}",
                    payment_entry_id=reversal_ref_name,
                    reversal_doctype=reversal_ref_doctype,
                    payment_id=payment_id,
                )
                result[f"{reversal_type}_id"] = reversal_id
            elif reversal_ref_name:
                # Booked, but incompletely. The money side IS posted, so the artefact
                # is named: this is a repair instruction, not a "nothing happened".
                # Deliberately NOT claiming the re-delivery completes what is missing
                # -- it re-enters through find_booked_reversal, which returns early.
                # What a non-2xx buys is that the failure is visible at all.
                result = standardized_webhook_response(
                    "error",
                    f"{reversal_type.capitalize()} {reversal_ref_doctype} {reversal_ref_name} booked, "
                    f"but its payment history row could not be written ({history_failure})",
                    payment_entry_id=reversal_ref_name,
                    reversal_doctype=reversal_ref_doctype,
                    payment_id=payment_id,
                    history_failure=history_failure,
                )
                result[f"{reversal_type}_id"] = reversal_id
            else:
                result = standardized_webhook_response(
                    "error",
                    booking_failure or f"Failed to book {reversal_type} for payment {payment_id}",
                    payment_id=payment_id,
                )
                result[f"{reversal_type}_id"] = reversal_id

            # Mark as processed if successful
            if result.get("status") == "success":
                if reversal_type == "refund":
                    self.idempotency_manager.mark_refund_processed(
                        payment_id, reversal_id, result.get("payment_entry_id")
                    )
                elif reversal_type == "chargeback":
                    self.idempotency_manager.mark_chargeback_processed(
                        payment_id, reversal_id, result.get("payment_entry_id")
                    )

            duration = time.time() - start_time
            result["duration_seconds"] = duration

            return result

        except Exception as e:
            self.logger.error(f"❌ {reversal_type.capitalize()} webhook processing failed: {e}")
            duration = time.time() - start_time
            return {
                "status": "error",
                "message": f"{reversal_type.capitalize()} processing failed: {str(e)}",
                "payment_id": payment_id,
                f"{reversal_type}_id": reversal_id,
                "duration_seconds": duration,
            }

    def _fetch_payment_from_mollie(self, payment_id: str) -> Dict[str, Any]:
        """Fetch payment data from Mollie API."""
        try:
            mollie_settings = frappe.get_single("Mollie Settings")
            mollie = mollie_settings.get_mollie_client()
            payment = mollie.payments.get(payment_id)

            # Handle both dict and object formats from Mollie client
            if isinstance(payment, dict):
                # Handle dictionary format
                return {
                    "id": payment.get("id"),
                    "status": payment.get("status"),
                    "amount": payment.get("amount", {}),
                    "description": payment.get("description"),
                    "metadata": payment.get("metadata") or {},
                    "created_at": payment.get("createdAt") or payment.get("created_at"),
                    "paid_at": payment.get("paidAt") or payment.get("paid_at"),
                    "method": payment.get("method"),
                    # Mollie names these camelCase; every reader downstream asks
                    # for snake_case. Omitting them made three readers dead:
                    # the donation Recurring/One-time stamp, Donor.
                    # mollie_subscription_id, and the donor history entry type
                    # all silently saw None on every payment. See issue #343.
                    "sequence_type": payment.get("sequenceType") or payment.get("sequence_type"),
                    "customer_id": payment.get("customerId") or payment.get("customer_id"),
                    "subscription_id": payment.get("subscriptionId") or payment.get("subscription_id"),
                    # Same omission, same shape of bug: a recurring charge's
                    # Donation records mollie_mandate_id, and this dict is what
                    # the webhook hands the booking path, so without it every
                    # charge booked from a webhook stored None for the mandate.
                    "mandate_id": payment.get("mandateId") or payment.get("mandate_id"),
                }
            else:
                # Handle object format
                amount_obj = getattr(payment, "amount", None)
                if hasattr(amount_obj, "value"):
                    amount = {"value": amount_obj.value, "currency": amount_obj.currency}
                elif isinstance(amount_obj, dict):
                    amount = {"value": amount_obj.get("value"), "currency": amount_obj.get("currency")}
                else:
                    amount = {"value": "0", "currency": "EUR"}

                return {
                    "id": getattr(payment, "id", None),
                    "status": getattr(payment, "status", None),
                    "amount": amount,
                    "description": getattr(payment, "description", None),
                    "metadata": getattr(payment, "metadata", None) or {},
                    "created_at": getattr(payment, "created_at", None),
                    "paid_at": getattr(payment, "paid_at", None),
                    "method": getattr(payment, "method", None),
                    # See the dict branch above (issue #343).
                    "sequence_type": getattr(payment, "sequence_type", None),
                    "customer_id": getattr(payment, "customer_id", None),
                    "subscription_id": getattr(payment, "subscription_id", None),
                    "mandate_id": getattr(payment, "mandate_id", None),
                }
        except Exception as e:
            self.logger.error(f"Failed to fetch payment {payment_id} from Mollie: {e}")
            raise MolliePaymentError(
                f"Cannot fetch payment data: {str(e)}",
                payment_id=payment_id,
                original_error=e,
            ) from e

    def _activate_donation_subscription(self, donation, payment_data):
        """Create the Mollie subscription that this first payment set up.

        Mollie does not create subscriptions on its own: a ``sequenceType:
        "first"`` payment only establishes the mandate, and the merchant must
        then call the subscriptions API (Mollie's recurring guide). The donation
        flow defers that call to webhook time, stamping the payment with
        ``subscription_setup``/``subscription_interval``/``subscription_amount``
        -- so this is the step that turns a recurring donor's first charge into
        an actual recurring donation.

        It has to live on THIS webhook because this is the one Mollie can reach.
        The member-dues webhook that used to own the call
        (``payment_gateways.mollie_subscription_webhook``) is not guest-
        accessible, only accepts a ``sub_`` id where Mollie posts ``id=tr_...``,
        and gates on a Customer->Member lookup plus an unpaid Sales Invoice that
        a donor -- who need not be a member at all -- can never satisfy. Issue #343.

        Returns None when this is not a recurring first payment at all, and
        otherwise one of ``success`` / ``skipped`` / ``error`` so the caller can
        tell "nothing to do" from "tried and failed".

        Mollie charges the first subscription payment one interval after the
        start date, not on it -- measured against the API, with a future
        startDate as the control -- so leaving startDate unset for monthly
        intervals does NOT double-charge the donor on signup day.
        """
        # Bound before the try so the failure log below can name a subscription
        # Mollie has already created -- without it, a local write that fails
        # after a successful create leaves a donor being charged on a
        # subscription no log and no record identifies.
        created_subscription_id = None
        try:
            if payment_data.get("sequence_type") != "first":
                return None

            metadata = payment_data.get("metadata") or {}
            if metadata.get("subscription_setup") != "true":
                return None

            # Guarded here rather than at the call site so no future caller can
            # subscribe a donor off a failed/expired/canceled payment.
            if payment_data.get("status") != "paid":
                return None

            # Cheap short-circuit for the common retry. It is NOT the real
            # duplicate guard: this read cannot close the window where Mollie
            # created the subscription but the response was lost, because nothing
            # local was written in that case. The actual protection is in
            # payment_gateways._get_or_create_subscription: it asks Mollie what
            # already carries this payment's fingerprint (metadata.payment_id)
            # and adopts it. That listing runs FIRST and unconditionally; the
            # deterministic Idempotency-Key is the backstop BEHIND it, not a fast
            # path in front of it, and it could not do the job alone because
            # Mollie evicts keys after an hour against a retry ladder that runs
            # twenty-six.
            #
            # Residual, stated because it is on exactly this path:
            # _find_subscription_for_payment returns None both when nothing
            # matched and when the listing itself raised, and the caller cannot
            # tell those apart. So if the listing is failing AND the key has
            # expired -- attempts 8-10, at T+2h/4h/26h -- the guard degrades to
            # nothing and a retry can create a second live subscription. That
            # tradeoff is deliberate (a listing outage must not block a
            # first-time donor) and is recorded at _find_subscription_for_payment.
            #
            # That remote check is also why
            # no row lock is taken here: holding a transaction open across a
            # gateway round-trip would extend the tabSeries lock this request
            # already holds, for no correctness gain.
            existing = frappe.db.get_value("Donation", donation.name, "mollie_subscription_id")
            if existing:
                # Re-publish for the steps that run after this one: without it
                # _update_donation_status sees no subscription and stamps the
                # donation back to "One-time" on every retry, undoing the first
                # delivery's work.
                payment_data["subscription_id"] = existing
                self.logger.info(
                    f"Donation {donation.name} already has Mollie subscription {existing}, "
                    "skipping activation"
                )
                return {"status": "skipped", "reason": "already_subscribed", "subscription_id": existing}

            # Reuse the existing builder rather than growing a second grammar for
            # the same Mollie call. It reads only .metadata/.id/.customer_id off
            # the payment and reaches the SDK through gateway.client, so the
            # normalised dict is adapted to that shape here.
            from verenigingen.verenigingen_payments.utils.payment_gateways import (
                _activate_direct_subscription_after_first_payment,
            )

            mollie_client = frappe.get_single("Mollie Settings").get_mollie_client()
            result = _activate_direct_subscription_after_first_payment(
                SimpleNamespace(client=mollie_client),
                SimpleNamespace(
                    metadata=metadata,
                    id=payment_data.get("id"),
                    # Same fallback as _update_donor_record: the producer writes
                    # the customer id into metadata too, so a regression in the
                    # camelCase plumbing does not silently turn every recurring
                    # donation into a "missing_customer_id" refusal.
                    customer_id=payment_data.get("customer_id") or metadata.get("customer_id"),
                ),
            )

            if result and result.get("status") == "success":
                subscription_id = created_subscription_id = result["subscription_id"]

                # The builder links the subscription onto the Donation via the
                # metadata's donation_id. Link it here too, from the donation we
                # already resolved: without this a payment whose metadata lacks
                # donation_id would create a subscription that is never recorded,
                # and the idempotency guard above -- which reads exactly this
                # field -- would let a webhook retry create a second one.
                # The builder's own write is wrapped in a bare `except: pass`, so
                # this is the only reliable link. Commit it immediately: the id is
                # otherwise only persisted by a later, unrelated step, and if that
                # step fails Mollie is charging a donor on a subscription no record
                # names (CLAUDE.md transaction pattern 1).
                frappe.db.set_value("Donation", donation.name, "mollie_subscription_id", subscription_id)
                frappe.db.commit()

                # The steps after this read the subscription off payment_data
                # (donation Recurring/One-time stamp, Donor.mollie_subscription_id,
                # donor history entry type). Mollie only sets subscriptionId on
                # payments a subscription generated, which a first payment by
                # definition is not, so it is set here instead -- this donation
                # is recurring from now on.
                payment_data["subscription_id"] = subscription_id
                self.logger.info(
                    f"Created Mollie subscription {subscription_id} for donation {donation.name}"
                )
                return result

            # The builder's own "skipped" is not a failure -- it means the payment
            # never asked for a subscription. Switch on its status explicitly
            # rather than treating everything that is not "success" as an error,
            # which would turn a skip into a permanent 500 retry loop.
            if (result or {}).get("status") == "skipped":
                return {"status": "skipped", "reason": (result or {}).get("reason")}

            # create_error_response only builds a dict -- nothing raises and
            # nothing stores this result, so without logging here a failed
            # activation would be completely silent.
            frappe.log_error(
                title="Mollie Donation Subscription Activation",
                message=f"Subscription activation did not succeed for donation {donation.name} "
                f"(payment {payment_data.get('id')}): {result}",
            )
            # Only refusals we can NAME are permanent; anything else is retried.
            #
            # The builder collapses every internal failure -- including a dropped
            # connection -- into a generic error dict, so the exception type is
            # not visible here and unclassifiable failures have to be guessed.
            # Guessing "retry" is the right guess now that the create adopts any
            # subscription already carrying this payment's fingerprint, with the
            # deterministic Idempotency-Key as a backstop behind that adopt: a
            # re-delivery re-attempts rather than duplicating. At its real
            # strength, which is not unconditional -- if Mollie's own subscription
            # listing is failing too, the adopt returns the same None it returns
            # for "nothing matched", falls through to the key, and past the key's
            # one hour has nothing left. See the fuller note above.
            # Retrying is still the one case that recovers the worst failure
            # mode there is -- Mollie created the subscription but the response
            # was lost, so nothing local recorded it. Without a retry that donor
            # holds a subscription this system cannot see. The cost of guessing
            # wrong is a bounded number of re-deliveries that refuse identically.
            #
            # The two *_bad_request / *_key_conflict names come from
            # payment_gateways._permanent_refusal_reason: Mollie answered 400, so
            # the request as sent is unacceptable and every redelivery sends the
            # identical request. Retrying one runs the full 10-attempt / 26-hour
            # ladder against a refusal that cannot change.
            reason = (result or {}).get("reason")
            return {
                "status": "error",
                "permanent": is_permanent_subscription_refusal(reason),
                "reason": reason,
                "message": (result or {}).get("message") or f"activation failed: {result}",
            }

        except Exception as e:
            # A failed subscription must not roll back a payment the donor has
            # already made -- the money is banked either way. Retryable for the
            # same reason as above, and with the same limit: what makes a
            # re-delivery safe is the adopt-by-fingerprint in
            # _get_or_create_subscription, backed by the Idempotency-Key -- not
            # the key on its own, which Mollie evicts after an hour. That is also
            # what recovers a create that succeeded at Mollie while the response
            # was lost. Either way the donation stays queryable as an
            # unfulfilled recurring intent -- see _update_donation_status.
            frappe.log_error(
                title="Mollie Donation Subscription Activation",
                message=f"Error activating donation subscription for {donation.name} "
                f"(payment {payment_data.get('id')}, "
                f"subscription created at Mollie: {created_subscription_id}): {e}\n"
                f"{frappe.get_traceback()}",
            )
            return {
                "status": "error",
                "permanent": False,
                "subscription_id": created_subscription_id,
                "message": str(e),
            }

    @staticmethod
    def _active_subscription_charge(donation, payment_data):
        """(amount, interval) charged by the subscription on this donation, or None."""
        metadata = payment_data.get("metadata") or {}
        if not (
            donation.mollie_subscription_id
            or payment_data.get("subscription_id")
            or metadata.get("subscription_id")
        ):
            return None
        return (
            flt(metadata.get("subscription_amount")) or flt(donation.amount),
            metadata.get("subscription_interval") or "period",
        )

    def _update_donation_status(self, donation, payment_data):
        """Update donation status based on payment data.

        Returns None when the donation was saved, and the failure reason when it
        was not. The exception is still caught -- a webhook delivery that got this
        far has already booked the money, so the remaining steps must run -- but
        the failure is now ANSWERED rather than discarded: the caller reports a
        non-2xx so Mollie re-delivers (#464). Swallowed into None, a failing save
        left the donation `paid = 0` and `status = One-time` while the Mollie
        subscription went on charging the donor every month, and told Mollie
        everything was fine.

        Returning the REASON rather than a bare False is the difference from the
        three history writers alongside it, which answer True/False and sit in
        `scripts/validation/error_swallow_baseline.txt` as grandfathered
        log-and-swallow sites. A bool tells the caller only that something broke;
        the cause dies in the log, where on CI it dies with the database. Carrying
        it out means it reaches the webhook response and Mollie's own delivery log.
        """
        try:
            # Reload first: _create_donation_financial_entries -> the Journal
            # Entry creator writes Donation.journal_entry via frappe.db.set_value
            # (DB only, the in-memory object is untouched). Without this reload
            # the donation.save() below writes back the stale in-memory
            # journal_entry (None), clobbering the just-created JE link.
            donation.reload()

            # The money was booked at the amount Mollie received. Only a payment that matches the
            # donation settles it: otherwise the donation stays unpaid (no receipt, no retry for the
            # full amount on top) and staff get a ToDo.
            # An amount that cannot be read raises here and reaches the caller as a status failure
            # (the delivery is retried), never as a paid donation.
            received_amount = get_payment_data_extractor().extract_amount(payment_data, allow_zero=True)
            cents_apart = abs(round(flt(received_amount) * 100) - round(flt(donation.amount) * 100))
            if cents_apart <= 1:  # one cent is no difference
                donation.paid = 1
                if hasattr(donation, "payment_status"):
                    donation.payment_status = "Completed"
            else:
                self.logger.error(
                    f"Payment {payment_data.get('id')} of {received_amount} differs from donation "
                    f"{donation.name} of {donation.amount}; not marking it paid"
                )
                from ..utils.held_reversals import alert_donation_paid_amount_differs

                alert_donation_paid_amount_differs(
                    donation.name,
                    donation.amount,
                    received_amount,
                    payment_data.get("id"),
                    self._active_subscription_charge(donation, payment_data),
                )

            # Determine if this is recurring (simple check for now)
            metadata = payment_data.get("metadata") or {}
            subscription_id = payment_data.get("subscription_id") or metadata.get("subscription_id")
            # A donor who asked for a recurring donation stays recorded as one even
            # if creating the subscription failed. Otherwise the failure is
            # invisible: "Recurring with no subscription id" is the only query that
            # can find donors owed a subscription, and stamping them One-time makes
            # that query return nothing -- which is exactly the invisibility of #343.
            intended_recurring = metadata.get("subscription_setup") == "true"
            if subscription_id or intended_recurring:
                donation.status = "Recurring"
                self.logger.info(f"✅ Set donation {donation.name} status to Recurring")
            else:
                donation.status = "One-time"
                self.logger.info(f"✅ Set donation {donation.name} status to One-time")

            # Save donation
            donation.save()
            self.logger.info(f"✅ Updated donation {donation.name} status")
            return None

        # failed-write-ok: reported-elsewhere -- the validator reads a truthy return
        # as "claims success", but here truthy IS the failure signal: this returns the
        # REASON on failure and None on success, and both callers branch on it
        # (`if status_failure:`) to fail the webhook so Mollie re-delivers (#464).
        except Exception as e:  # failed-write-ok: reported-elsewhere
            self.logger.error("Error updating donation status", error=e)
            return str(e) or type(e).__name__

    def _update_donation_payment_history(self, donation, payment_data, payment_entry_name):
        """Update donation payment history with payment details."""
        try:
            # Check if payment history already exists for this payment
            payment_id = payment_data.get("id")
            existing_entry = None
            for payment_hist in donation.payments or []:
                if getattr(payment_hist, "mollie_payment_id", None) == payment_id:
                    existing_entry = payment_hist
                    break

            if existing_entry:
                self.logger.info(f"Payment history already exists for {payment_id}")
                return True

            # Add new payment history entry using centralized extractor
            extractor = get_payment_data_extractor()
            payment_amount = extractor.extract_amount(
                payment_data, allow_zero=True
            )  # payment_data is dict format
            # The site-local day of the UTC timestamp, not the UTC day (#2378)
            from ...utils.timezone_utils import mollie_timestamp_to_local_date

            paid_date = (
                mollie_timestamp_to_local_date(payment_data.get("paid_at") or payment_data.get("created_at"))
                or frappe.utils.getdate()
            )

            donation.append(
                "payments",
                {
                    "mollie_payment_id": payment_id,
                    "payment_entry": payment_entry_name,
                    "amount": payment_amount,
                    "payment_date": paid_date,
                    "payment_method": "Mollie",  # Use standard Mode of Payment, not Mollie's method
                    "payment_status": "Paid",
                },
            )

            # Save donation with updated payment history
            donation.save()
            self.logger.info(f"✅ Added payment history for donation {donation.name}")
            return True

        except Exception as e:
            self.logger.error("Error updating payment history", error=e)
            return False

    # =========================================================================
    # NEW ARCHITECTURE: Bank Transaction → Journal Entry → Record Updates
    # =========================================================================

    def _create_donation_financial_entries(self, donation, payment_data):
        """
        Create financial entries for donation using correct architecture.

        Flow:
            1. Bank Transaction (represents bank statement line)
            2. Journal Entry (Debit: Mollie Clearing, Credit: Donation Income)

        This replaces the incorrect Payment Entry approach.

        Args:
            donation: Donation document
            payment_data: Mollie payment data dict

        Returns:
            dict with bank_transaction_name and journal_entry_name, or None on failure
        """
        payment_id = payment_data.get("id")
        self.logger.info(f"📋 Creating financial entries for donation {donation.name} (payment {payment_id})")

        try:
            # Step 1: Create Bank Transaction
            self.logger.info("  Step 1: Getting bank transaction creator...")
            bt_creator = get_bank_transaction_creator()

            # Get Mollie bank account configuration
            self.logger.info("  Step 1a: Getting Mollie bank account config...")
            config = bt_creator.get_mollie_bank_account_config()
            if config.get("error"):
                self.logger.error(f"❌ Mollie config error: {config['error']}")
                # Log to Mollie Audit Log for visibility
                self._log_webhook_event(
                    payment_id,
                    "financial_entry_error",
                    f"Mollie bank account config error: {config['error']}",
                    {"donation": donation.name, "config_error": config.get("error")},
                )
                return None

            self.logger.info(
                f"  Step 1b: Config OK - bank_account={config.get('bank_account')}, company={config.get('company')}"
            )

            # Fetch full payment object from Mollie for Bank Transaction creation
            self.logger.info("  Step 1c: Fetching payment object from Mollie API...")
            try:
                mollie_settings = frappe.get_single("Mollie Settings")
                from mollie.api.client import Client as MollieClient

                mollie_client = MollieClient()
                # Use get_api_key() which handles test_mode correctly
                api_key = mollie_settings.get_api_key()
                if not api_key:
                    raise ValueError("Mollie API key not configured in Mollie Settings")
                mollie_client.set_api_key(api_key)
                payment_obj = mollie_client.payments.get(payment_id)
                self.logger.info(
                    f"  Step 1c: Got payment object, status={getattr(payment_obj, 'status', 'unknown')}"
                )
            except Exception as mollie_err:
                self.logger.error("❌ Failed to fetch payment from Mollie API", error=mollie_err)
                self._log_webhook_event(
                    payment_id,
                    "financial_entry_error",
                    f"Mollie API error: {type(mollie_err).__name__}: {str(mollie_err)}",
                    {"donation": donation.name},
                )
                return None

            # Create Bank Transaction
            self.logger.info("  Step 1d: Creating Bank Transaction...")
            try:
                # Get party info for Bank Transaction (Customer linked to Donor)
                party_type = None
                party = None
                bank_party_name = None
                if donation.donor:
                    # Get donor name for bank_party_name
                    donor_doc = frappe.db.get_value(
                        "Donor", donation.donor, ["donor_name", "customer"], as_dict=True
                    )
                    if donor_doc:
                        bank_party_name = donor_doc.get("donor_name")
                        if donor_doc.get("customer"):
                            party_type = "Customer"
                            party = donor_doc.get("customer")

                bank_transaction_name = bt_creator.create_from_mollie_payment(
                    payment=payment_obj,
                    bank_account=config["bank_account"],
                    company=config["company"],
                    additional_description=f"Donation: {donation.name}",
                    party_type=party_type,
                    party=party,
                    bank_party_name=bank_party_name,
                )
            except Exception as bt_err:
                self.logger.error("❌ Exception creating Bank Transaction", error=bt_err)
                self._log_webhook_event(
                    payment_id,
                    "financial_entry_error",
                    f"Bank Transaction creation exception: {type(bt_err).__name__}: {str(bt_err)}",
                    {"donation": donation.name},
                )
                return None

            if not bank_transaction_name:
                self.logger.error(
                    f"❌ Failed to create Bank Transaction for payment {payment_id} (returned None)"
                )
                self._log_webhook_event(
                    payment_id,
                    "financial_entry_error",
                    "Bank Transaction creation returned None (check Error Log for details)",
                    {"donation": donation.name},
                )
                return None

            self.logger.info(f"✅ Created Bank Transaction: {bank_transaction_name}")

            # Step 2: Create Journal Entry
            self.logger.info("  Step 2: Creating Journal Entry...")
            try:
                je_creator = get_donation_journal_entry_creator()
                journal_entry_name = je_creator.create_from_mollie_payment(
                    payment_data=payment_data,
                    donation_doc=donation,
                    bank_transaction_name=bank_transaction_name,
                )
            except Exception as je_err:
                self.logger.error("❌ Exception creating Journal Entry", error=je_err)
                self._log_webhook_event(
                    payment_id,
                    "financial_entry_error",
                    f"Journal Entry creation exception: {type(je_err).__name__}: {str(je_err)}",
                    {"donation": donation.name, "bank_transaction": bank_transaction_name},
                )
                return {
                    "bank_transaction_name": bank_transaction_name,
                    "journal_entry_name": None,
                    "partial_success": True,
                }

            if not journal_entry_name:
                self.logger.error(
                    f"❌ Failed to create Journal Entry for donation {donation.name} (returned None)"
                )
                self._log_webhook_event(
                    payment_id,
                    "financial_entry_error",
                    "Journal Entry creation returned None (check Error Log for details)",
                    {"donation": donation.name, "bank_transaction": bank_transaction_name},
                )
                # Bank Transaction was created, but Journal Entry failed
                # Return partial success so we can retry Journal Entry later
                return {
                    "bank_transaction_name": bank_transaction_name,
                    "journal_entry_name": None,
                    "partial_success": True,
                }

            self.logger.info(f"✅ Created Journal Entry: {journal_entry_name}")
            # #4699: while the Donation has no payment row for this entry, this audit row is best effort, also for a
            # 1213/1205, unlike the other rows this class writes. The booking has normally been committed by now
            # (reconcile_bank_transaction_with_journal_entry) and the recurring-charge sweep counts a charge with
            # a Journal Entry as booked, so failing here would lose the payment row for good. What is pending
            # (Donation.journal_entry) is committed first, so a deadlock can discard only the audit row. On a
            # redelivery of a complete booking failing loses nothing, and Mollie delivers again.
            steps_left = not frappe.db.exists(
                "Donation Payment",
                {
                    "parent": donation.name,
                    "mollie_payment_id": payment_id,
                    "journal_entry": journal_entry_name,
                },
            )
            if steps_left:
                frappe.db.commit()
            try:
                self._log_webhook_event(
                    payment_id,
                    "financial_entries_created",
                    f"Created Bank Transaction {bank_transaction_name} and Journal Entry {journal_entry_name}",
                    {
                        "donation": donation.name,
                        "bank_transaction": bank_transaction_name,
                        "journal_entry": journal_entry_name,
                    },
                )
            except NON_RESUMABLE_DB_ERRORS as audit_error:
                if not steps_left:
                    raise
                from .bulk_payment_booking import only_an_audit_row_was_lost

                only_an_audit_row_was_lost()
                frappe.log_error(
                    title="Mollie Audit Row Lost",
                    message=f"Payment {payment_id} was booked as Bank Transaction {bank_transaction_name} and "
                    f"Journal Entry {journal_entry_name} for donation {donation.name}, but its "
                    f"financial_entries_created audit row was not written: {audit_error}",
                )

            return {
                "bank_transaction_name": bank_transaction_name,
                "journal_entry_name": journal_entry_name,
                "partial_success": False,
            }

        except NON_RESUMABLE_DB_ERRORS:
            # #4699: a 1213/1205 is not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            import traceback

            tb = traceback.format_exc()
            self.logger.error(
                f"Error creating financial entries for donation {donation.name}",
                error=e,
            )
            self._log_webhook_event(
                payment_id,
                "financial_entry_error",
                f"Unexpected exception: {type(e).__name__}: {str(e)}",
                {"donation": donation.name, "traceback": tb[:2000]},
            )
            frappe.log_error(
                title="Donation Financial Entry Error",
                message=f"Financial entry creation failed for donation {donation.name}\n\n{tb}",
            )
            return None

    def _update_donor_record(self, donation, payment_data):
        """
        Update Donor record with payment information and subscription details.

        Updates:
            - mollie_customer_id, mollie_subscription_id (if subscription payment)
            - donor_history child table (via MemberFinancialHistoryManager for atomic update)

        Args:
            donation: Donation document
            payment_data: Mollie payment data dict

        Returns:
            bool: Success status
        """
        if not donation.donor:
            self.logger.info(f"No donor linked to donation {donation.name}, skipping donor update")
            return True

        try:
            donor = frappe.get_doc("Donor", donation.donor)
            _payment_id = payment_data.get("id")  # noqa: F841
            metadata = payment_data.get("metadata", {}) or {}

            # Check for subscription details
            subscription_id = payment_data.get("subscription_id") or metadata.get("subscription_id")
            customer_id = payment_data.get("customer_id") or metadata.get("customer_id")

            fields_updated = []

            # Update Mollie IDs if present (requires full save)
            mollie_fields_changed = False
            # The field may hold a comma-separated list (#2675): an id already listed is present,
            # and an unlisted one is appended, because overwriting would drop the others.
            listed_ids = split_mollie_customer_ids(donor.mollie_customer_id)
            if customer_id and customer_id not in listed_ids:
                donor.mollie_customer_id = ", ".join(listed_ids + [customer_id])
                fields_updated.append("mollie_customer_id")
                mollie_fields_changed = True

            if subscription_id and donor.mollie_subscription_id != subscription_id:
                donor.mollie_subscription_id = subscription_id
                fields_updated.append("mollie_subscription_id")
                mollie_fields_changed = True

            # Save Mollie ID changes if any
            if mollie_fields_changed:
                donor.save()
                self.logger.info(f"✅ Updated Donor {donor.name} Mollie IDs: {', '.join(fields_updated)}")

            # Add to donor_history using MemberFinancialHistoryManager for atomic updates
            if hasattr(donor, "donor_history"):
                from verenigingen.utils.member_financial_history_manager import get_donor_history_manager

                # Self-healing: Fix any existing broken entries missing mandatory donation_date
                # This handles legacy entries created with wrong field names
                broken_entries_fixed = 0
                for entry in donor.donor_history or []:
                    if not entry.donation_date:
                        # Try to get date from linked donation, fall back to today
                        if entry.donation_reference:
                            linked_date = frappe.db.get_value(
                                "Donation", entry.donation_reference, "donation_date"
                            )
                            entry.donation_date = linked_date or frappe.utils.nowdate()
                        else:
                            entry.donation_date = frappe.utils.nowdate()
                        broken_entries_fixed += 1

                if broken_entries_fixed > 0:
                    self.logger.info(
                        f"🔧 Fixed {broken_entries_fixed} broken donor_history entries for {donor.name}"
                    )
                    # Save the fixes before proceeding
                    donor.flags.ignore_validate_update_after_submit = True
                    donor.save()

                # Use centralized history manager for atomic child table updates
                history_manager = get_donor_history_manager(donor)

                # Extract payment details using centralized extractor
                extractor = get_payment_data_extractor()

                def build_donor_history_entry():
                    amount = extractor.extract_amount(payment_data, allow_zero=True)
                    paid_date = extractor.extract_payment_date(payment_data)
                    # Field names must match Donation History child table schema
                    return {
                        "donation_reference": donation.name,
                        "donation_date": paid_date or donation.donation_date or frappe.utils.nowdate(),
                        "donation_amount": amount,
                        "donation_status": (
                            "One-time" if not payment_data.get("subscription_id") else "Recurring"
                        ),
                        "payment_method": "Mollie",
                        # follows the donation: a payment that differs leaves it unpaid
                        "paid": cint(frappe.db.get_value("Donation", donation.name, "paid")),
                    }

                success = history_manager.add_or_update_entry(
                    entry_id=donation.name,
                    entry_builder=build_donor_history_entry,
                    id_field_name="donation_reference",
                )

                if success:
                    fields_updated.append("donor_history")
                    self.logger.info(f"✅ Updated Donor {donor.name} history for donation {donation.name}")
                else:
                    # `.error`, not `.warning`: a bare frappe logger defaults to level
                    # ERROR under `bench run-tests`, so a warning here is discarded
                    # entirely and the failure would be invisible to the suite too.
                    self.logger.error(
                        f"donor_history update returned False for Donor {donor.name}, "
                        f"donation {donation.name}"
                    )
                    return False

            return True

        except NON_RESUMABLE_DB_ERRORS:
            # 1213/1205: returning False let the caller go on booking refunds and chargebacks
            # against a discarded transaction (#4313). Delivery is unchanged: a raise and an
            # error dict both end as HTTP 500, and every money step is idempotent per payment id.
            raise
        except Exception as e:
            self.logger.error("Error updating Donor record", error=e)
            return False

    def _update_member_payment_history(self, donation, payment_data):
        """
        Deliberately a no-op as of #713 -- `Member Payment History` does not get a
        donation row, ever.

        Used to build one via `MemberFinancialHistoryManager`. #465 made that row
        well-formed; #713 is the modelling question #465 deferred: should a donation
        be there at all.

        `Member Payment History` is documented, by its own writers, as an
        invoice-derived cache: `_step_rebuild_payment_history`
        (`member_history_update_service.py`) rebuilds it "matching the invoice-only
        model the other writers already enforce", and
        `clear_stale_membership_payment_history_links.py` calls it a "derived cache"
        outright -- and `PaymentHistoryEntryBuilder.build_from_query_row`
        (`payment_history_builder.py`) only ever emits Sales-Invoice-shaped rows.

        A donation-shaped row placed here is not reliably cleaned up, which is a
        WORSE property than "guaranteed to be swept" -- it is accidental and
        inconsistent, verified per path rather than assumed:
          * `load_payment_history_batched` wipes and rebuilds `payment_history`
            wholesale (no per-row check at all) -- but only when `member.customer`
            is set; it returns early otherwise, so a customerless member's row
            would never be touched by this path.
          * `PaymentHistoryService._cleanup_broken_history_entries` (the "Refresh
            Financial History" button and scheduled tasks) DOES check
            `frappe.db.exists("Sales Invoice", entry.invoice)` per row, correctly
            flagging a donation row as broken -- but only mutates the in-memory
            document; `refresh_financial_history` never saves it, so the removal
            is reported and never persisted. Measured on a live site: one
            donation-shaped row, "removed_entries": 1 in the result, one row still
            in the database afterwards.
          * `HistoryIntegrityManager._cleanup_payment_history_custom` would
            actually remove and persist a stale row, but through a different
            branch than "missing Sales Invoice": the old builder never set
            `posting_date`, so it is caught by "Invoice-based entry missing
            posting_date or amount" before the invoice-existence check runs, and
            it is only reachable via `refresh_fee_change_history`'s
            `cleanup_member_history` call, itself gated on `fee_history` having
            changes to save.
        None of that is a mechanism worth relying on OR worth fixing to make
        reliable -- see "why no repair patch" below.

        Nothing is lost by not writing here. A donation only reaches this method
        through `donation.donor` (`Donation.donor` is `reqd` unless anonymous, and
        the member lookup used to live below ran only through `Donor.member` --
        `Donation` has no `member` field of its own, so the `hasattr(donation,
        "member")` branch that used to sit here was dead code). That same
        donation is recorded, unconditionally of any member link, on
        `Donor.donor_history` (Donation's own `after_insert`/`on_update` hooks)
        and on `Donation.payments` (`_update_donation_payment_history_atomic`,
        same webhook call, same values -- including the Mollie payment id and
        Journal Entry this method never carried in the first place). The webhook
        idempotency manager (`unified_idempotency_manager.py`,
        `handlers/donation_lookup.py`) reads `Donation.payments`, never this
        table, so removing this write cannot affect webhook re-delivery.

        Why no repair patch for rows a pre-#713 build already wrote: NOT because
        they self-heal -- the paths above are not a reliable sweep -- and NOT
        because such a row is known not to exist. Whether one exists is UNKNOWN:
        there is no production database reachable from this bench.

        From code: the precondition is a Donor carrying a link to a Member, and
        that link is optional, so the schema alone rules it neither in nor out.
        On veg11 -- a test instance carrying a production data COPY, whose row
        counts quantify nobody -- there are 431 `Member Payment History` rows,
        all `invoice_doctype = "Sales Invoice"`, and zero Donors with a linked
        Member. That illustrates the shape is uncommon in real-looking data; it
        does not establish that it never occurs. Shipping no patch is therefore
        a deliberate choice, not a measurement.

        Kept as a method, rather than deleted along with its two call sites,
        because `test_mollie_gap_unified_webhook_handlers.py` (:144, :155)
        monkeypatches it and asserts it was called as part of the handler
        sequence -- deleting the call sites would break that assertion, not
        just move it.

        Args:
            donation: Donation document
            payment_data: Mollie payment data dict

        Returns:
            bool: always True -- there is nothing to fail.
        """
        return True

    def _update_donation_payment_history_atomic(self, donation, payment_data, journal_entry_name):
        """
        Update donation payment history using atomic child table update.

        This version uses update_child_table() to avoid full document validation.

        Args:
            donation: Donation document
            payment_data: Mollie payment data dict
            journal_entry_name: Journal Entry name to link

        Returns:
            bool: Success status
        """
        try:
            payment_id = payment_data.get("id")

            # Check if payment history already exists for this payment
            existing_entry = None
            for payment_hist in donation.payments or []:
                if getattr(payment_hist, "mollie_payment_id", None) == payment_id:
                    existing_entry = payment_hist
                    break

            if existing_entry:
                self.logger.info(f"Payment history already exists for {payment_id}")
                return True

            # Extract payment details using centralized extractor
            extractor = get_payment_data_extractor()

            # Append payment history entry
            donation.append(
                "payments",
                {
                    "mollie_payment_id": payment_id,
                    "journal_entry": journal_entry_name,
                    "amount": extractor.extract_amount(payment_data, allow_zero=True),
                    "payment_date": extractor.extract_payment_date(payment_data),
                    "payment_method": "Mollie",
                    "payment_status": "Paid",
                },
            )

            # Use atomic child table update
            donation.flags.ignore_version = True
            donation.update_child_table("payments")
            frappe.db.commit()

            self.logger.info(f"✅ Added payment history for donation {donation.name} (atomic)")
            return True

        except Exception as e:
            self.logger.error("Error updating donation payment history (atomic)", error=e)
            return False

    def _log_webhook_event(
        self,
        payment_id: str,
        event_type: str,
        description: str,
        details: Optional[Dict[str, Any]] = None,
        severity: str = "info",
    ):
        """
        Log webhook processing event to Mollie Audit Log for visibility.

        Args:
            payment_id: Mollie payment ID
            event_type: Type of event (e.g., 'financial_entry_error', 'financial_entries_created')
            description: Human-readable description
            details: Additional details dict
            severity: Log severity ('info', 'warning', 'error', 'critical')
        """
        try:
            from ..utils.audit import MollieAuditLogger

            audit_logger = MollieAuditLogger()
            audit_logger._create_audit_log(
                event_type=event_type,
                event_category="webhook_processing",
                description=f"[{payment_id}] {description}",
                data={
                    "payment_id": payment_id,
                    **(details or {}),
                },
                severity=severity if event_type.endswith("_error") else "info",
            )
        except NON_RESUMABLE_DB_ERRORS:
            # #4699: a 1213/1205 is not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            # Don't let audit logging failure break webhook processing
            self.logger.warning(f"Failed to create audit log entry: {e}")


# Utility functions needed for unified processing
def find_donation_for_payment_by_id(payment_id: str) -> Any:
    """
    Find donation record by payment_id (unified implementation).

    This replaces the old function from payment_webhook.py to maintain
    unified architecture without external dependencies.
    """
    donation_name = frappe.db.get_value("Donation", {"payment_id": payment_id}, "name")
    if donation_name:
        return frappe.get_doc("Donation", donation_name)
    return None


# Global instance for backwards compatibility
_unified_webhook_service = None


def get_unified_webhook_service() -> UnifiedWebhookWrapperService:
    """Get the global unified webhook service instance."""
    global _unified_webhook_service
    if _unified_webhook_service is None:
        _unified_webhook_service = UnifiedWebhookWrapperService()
    return _unified_webhook_service
