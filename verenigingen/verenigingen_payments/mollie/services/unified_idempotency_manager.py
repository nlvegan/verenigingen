"""
Unified Idempotency Manager

True consolidation of all payment idempotency checks into a single authoritative system.
Eliminates the fragmented approach where different code paths performed independent
idempotency checks, causing duplicate payment entries.

This replaces the previous PaymentIdempotencyService's wrapper pattern with a
unified architecture that serves as the single source of truth for all payment
processing state across the entire Mollie integration.
"""

from typing import Any, Dict, List, Optional, Tuple

import frappe

from verenigingen.utils.sql_like import escape_sql_like_wildcards
from verenigingen.verenigingen_payments.utils.exact_mollie_id_lookup import (
    find_by_exact_mollie_id,
    get_name_by_exact_mollie_id,
)

from ..exceptions import is_payment_not_found
from ..utils.amount_helpers import required_amount_float
from ..utils.common_helpers import read_payment_field
from ..utils.logging import MollieLogger
from ..utils.reversal_idempotency import build_reversal_key, find_booked_reversal


class PaymentIdempotencyCheckResult:
    """Structured result from unified idempotency check."""

    def __init__(self, payment_id: str):
        self.payment_id = payment_id
        self.payment_entry_exists = False
        self.payment_entry_name = None
        self.payment_history_updated = False
        self.donation_status_updated = False
        self.donation_name = None
        self.all_processing_complete = False

        # Refund-specific state (ID-based validation against Mollie SSOT)
        self.refunds_processed = []  # List of refund_ids that have BOTH PE and payment history
        self.pending_refunds = []  # List of refund_ids from Mollie that need PE creation
        self.payment_history_missing = []  # List of refund_ids that have PE but missing payment history
        self.refund_check_failed = False  # True if Mollie API call failed

        # Chargeback-specific state
        self.chargebacks_processed = []
        self.pending_chargebacks = []
        # Chargebacks Mollie reports as REVERSED (the dispute was won, #638) that were booked
        # earlier and have no counter-entry yet.
        self.pending_chargeback_reversals = []
        self.chargeback_check_failed = False  # True if Mollie API call failed
        # Refunds/chargebacks refused for a missing or unusable amount (#4224): never booked, and
        # reported so the rediscovery sweep counts them in its error summary.
        self.refused_reversals = []

        # True when Mollie answered 404 for the payment id (#1805). NOT a failed check: a 404 is
        # permanent, so the webhook acks it instead of asking Mollie to retry.
        self.payment_not_found = False

    def record_refused_reversal(self, kind: str, reversal_id, error: str):
        """Note a refund/chargeback refused for its amount; once per id however often it is seen."""
        if any(r["reversal_id"] == reversal_id and r["kind"] == kind for r in self.refused_reversals):
            return
        self.refused_reversals.append({"kind": kind, "reversal_id": reversal_id, "error": error})

    def is_fully_processed(self) -> bool:
        """Check if payment is completely processed (all components updated)."""
        return self.payment_entry_exists and self.payment_history_updated and self.donation_status_updated

    def needs_payment_processing(self) -> bool:
        """Check if main payment processing is needed."""
        return not self.is_fully_processed()

    def has_pending_refunds(self) -> bool:
        """Check if there are unprocessed refunds."""
        return len(self.pending_refunds) > 0

    def has_pending_chargebacks(self) -> bool:
        """Check if there are unprocessed chargebacks."""
        return len(self.pending_chargebacks) > 0


class UnifiedIdempotencyManager:
    """
    Single authoritative source for all payment processing state.

    Eliminates fragmented idempotency checks by providing one unified system
    that tracks the complete state of payment processing across all components:
    - Payment Entry creation
    - Payment history updates
    - Donation status changes
    - Refund processing
    - Chargeback processing

    This prevents duplicate processing by giving all code paths a consistent
    view of what has been processed and what still needs to be done.
    """

    def __init__(self, target_doctype: str = "Donation"):
        self.logger = MollieLogger("unified_idempotency")
        self.target_doctype = target_doctype
        # Enable verbose debug logging via site_config.mollie_debug_webhooks = True
        self._debug_mode = frappe.conf.get("mollie_debug_webhooks", False)

    def check_payment_processing_state(
        self, payment_id: str, include_mollie_api: bool = False
    ) -> PaymentIdempotencyCheckResult:
        """
        Comprehensive check of payment processing state across all components.

        This is the ONLY method that should be used to check idempotency.
        All other idempotency checks throughout the codebase should delegate here.

        Args:
            payment_id: Mollie payment ID
            include_mollie_api: If True, fetch current refund/chargeback state from Mollie

        Returns:
            Complete processing state with specific recommendations for next actions
        """
        self.logger.info(f"🔍 Unified idempotency check for payment {payment_id}")

        result = PaymentIdempotencyCheckResult(payment_id)

        # 1. Check Payment Entry existence and status
        self._check_payment_entry_state(payment_id, result)

        # 2. Check donation and payment history state
        self._check_donation_state(payment_id, result)

        # 3. Check refund processing state
        self._check_refund_processing_state(payment_id, result, include_mollie_api)

        # 4. Check chargeback processing state
        self._check_chargeback_processing_state(payment_id, result, include_mollie_api)

        # 5. Determine overall completion status
        result.all_processing_complete = (
            result.is_fully_processed()
            and not result.has_pending_refunds()
            and not result.has_pending_chargebacks()
        )

        self.logger.info(
            f"📊 Payment {payment_id} state: "
            f"PE={result.payment_entry_exists}, "
            f"PH={result.payment_history_updated}, "
            f"DS={result.donation_status_updated}, "
            f"Refunds={len(result.refunds_processed)}/{len(result.pending_refunds)}, "
            f"Complete={result.all_processing_complete}"
        )

        return result

    def _check_payment_entry_state(self, payment_id: str, result: PaymentIdempotencyCheckResult):
        """Check Payment Entry creation and submission status."""
        # Check for main payment (Receive type)
        payment_entry = find_by_exact_mollie_id(
            "Payment Entry",
            "reference_no",
            payment_id,
            {"payment_type": "Receive", "docstatus": 1},
            fields=["paid_amount", "party_type", "party"],
        )

        if payment_entry:
            result.payment_entry_exists = True
            result.payment_entry_name = payment_entry.name
            self.logger.info(f"✅ Payment Entry found: {payment_entry.name}")
        else:
            # Check for draft or cancelled entries
            draft_entry = find_by_exact_mollie_id(
                "Payment Entry",
                "reference_no",
                payment_id,
                {"payment_type": "Receive"},
                fields=["docstatus"],
            )
            if draft_entry:
                self.logger.warning(
                    f"⚠️ Payment Entry {draft_entry.name} exists but not submitted (status: {draft_entry.docstatus})"
                )

    def _check_donation_state(self, payment_id: str, result: PaymentIdempotencyCheckResult):
        """Check donation existence and payment history."""
        # Find donation by payment_id
        donation = frappe.db.get_value(
            self.target_doctype, {"payment_id": payment_id}, ["name"], as_dict=True
        )

        if donation:
            result.donation_name = donation.name
            # FIXED: Check if payment entry exists and is submitted instead of non-existent status field
            # Donation.status contains donation TYPE (One-time/Promised/Recurring), not payment status
            result.donation_status_updated = result.payment_entry_exists

            # Check payment history for this payment_id
            donation_doc = frappe.get_doc(self.target_doctype, donation.name)

            # DEBUG: Log child table details (enable with mollie_debug_webhooks)
            if self._debug_mode:
                self.logger.info(f"🔬 PAYMENT HISTORY DEBUG for {payment_id}:")
                self.logger.info(f"  - Donation doc loaded: {donation_doc.name}")
                self.logger.info(f"  - Payments attribute exists: {hasattr(donation_doc, 'payments')}")
                if hasattr(donation_doc, "payments"):
                    payments_list = donation_doc.payments or []
                    self.logger.info(f"  - Payment records count: {len(payments_list)}")
                    for i, ph in enumerate(payments_list):
                        mollie_id = getattr(ph, "mollie_payment_id", "N/A")
                        amount = getattr(ph, "amount", "N/A")
                        date = getattr(ph, "payment_date", "N/A")
                        self.logger.info(
                            f"    Payment {i + 1}: mollie_id={mollie_id}, amount={amount}, date={date}"
                        )
                else:
                    self.logger.error(f"❌ Donation {donation_doc.name} has no payments attribute!")

            payment_history_entry = next(
                (
                    ph
                    for ph in (donation_doc.payments or [])
                    if getattr(ph, "mollie_payment_id", None) == payment_id
                ),
                None,
            )
            result.payment_history_updated = payment_history_entry is not None

            self.logger.info(
                f"🔍 IDEMPOTENCY RESULT: payment_history_updated = {result.payment_history_updated}"
            )

            self.logger.info(
                f"✅ Donation {donation.name}: status={donation.status}, "
                f"history_updated={result.payment_history_updated}"
            )
        else:
            # Try finding via Payment Entry reference in payment history
            if result.payment_entry_name:
                # Search for donations that reference this payment entry in their payments table
                donations_with_payment = frappe.db.sql(
                    """
                    SELECT d.name
                    FROM `tabDonation` d
                    INNER JOIN `tabDonation Payment` dp ON dp.parent = d.name
                    WHERE dp.payment_entry = %s
                    LIMIT 1
                """,
                    (result.payment_entry_name,),
                    as_dict=True,
                )

                if donations_with_payment:
                    donation = donations_with_payment[0]
                    result.donation_name = donation.name
                    # FIXED: Use payment entry existence instead of non-existent status
                    result.donation_status_updated = result.payment_entry_exists

    @staticmethod
    def _get_payment(mollie_client, payment_id: str, result: PaymentIdempotencyCheckResult):
        """``payments.get``; None (and ``result.payment_not_found``) when Mollie 404s it.

        Only this call proves the payment id unknown (#1805). A 404 from a later refunds or
        chargebacks list is NOT that: it propagates and stays a failed, retryable check.
        """
        try:
            return mollie_client.payments.get(payment_id)
        except Exception as e:
            if is_payment_not_found(e):
                result.payment_not_found = True
                return None
            raise

    def _check_refund_processing_state(
        self, payment_id: str, result: PaymentIdempotencyCheckResult, include_mollie_api: bool
    ):
        """
        Check refund processing completeness using Mollie as SSOT.

        Validates each refund ID from Mollie against:
        1. A booking under the refund's reversal key (Journal Entry or Payment Entry)
        2. Payment history child table entry (with matching mollie_payment_id)

        Returns granular state:
        - refunds_processed: Refund IDs with both PE and payment history
        - pending_refunds: Refund IDs needing PE creation
        - payment_history_missing: Refund IDs with PE but no payment history
        """
        if not include_mollie_api:
            # Without Mollie API, we can't determine SSOT - skip refund validation
            self.logger.warning("⚠️ Skipping refund validation - Mollie API access required for SSOT")
            return

        # STEP 1: Get refunds from Mollie (SSOT)
        mollie_refunds = []
        try:
            from ..core.client import MollieClient

            client = MollieClient()
            mollie_client = client._get_mollie_client()
            payment = self._get_payment(mollie_client, payment_id, result)
            if payment is None:
                return
            refunds_response = payment.refunds.list()

            mollie_refunds = refunds_response.get("_embedded", {}).get("refunds", [])
            self.logger.info(f"📋 Mollie SSOT: {len(mollie_refunds)} refunds for payment {payment_id}")
        except Exception as e:
            self.logger.error(f"❌ [unified_idempotency] Failed to fetch Mollie refunds for {payment_id}: {e}")
            # CRITICAL FIX: Mark check as failed instead of silent return
            result.refund_check_failed = True
            return

        if not mollie_refunds:
            # No refunds in Mollie - nothing to validate
            return

        # STEP 3: Check payment history child table using optimized SQL query
        payment_history_map = {}
        if result.donation_name:
            # PERFORMANCE FIX: Use direct SQL query instead of loading full donation doc
            payment_history_rows = frappe.db.sql(
                """
                SELECT mollie_payment_id
                FROM `tabDonation Payment`
                WHERE parent = %s
                AND mollie_payment_id IS NOT NULL
            """,
                (result.donation_name,),
                as_dict=True,
            )

            # Map both refund IDs and main payment ID
            for row in payment_history_rows:
                mollie_id = row.mollie_payment_id
                if mollie_id:
                    payment_history_map[mollie_id] = True

        # STEP 4: Validate each Mollie refund against Frappe state
        for mollie_refund in mollie_refunds:
            refund_id = mollie_refund.get("id")
            if not self._refund_is_paid_out(mollie_refund):
                # #1806: list() also returns refunds that never paid out (failed,
                # canceled) and ones still on their way (queued, pending,
                # processing). Booking those books money that did not leave. Skip
                # them; the delivery Mollie sends when the status changes finds the
                # refund again once it is "refunded".
                self.logger.info(
                    f"Skipping refund {refund_id} of {payment_id}: status "
                    f"{mollie_refund.get('status')!r} is not paid out"
                )
                continue
            try:
                refund_amount = required_amount_float(mollie_refund, f"Refund {refund_id}")
            except ValueError as e:
                # #4224: an amount-less refund must not be booked as 0.00. It stays unbooked
                # and unreported as pending; the Error Log row is the trace.
                frappe.log_error(
                    title="Mollie refund refused: unusable amount",
                    message=f"Refund {refund_id} of {payment_id}: {e}",
                )
                result.record_refused_reversal("refund", refund_id, str(e))
                continue

            # #2355: ask the booker's own arbiter, not a Payment-Entry-only query. A
            # reversal is booked as a Journal Entry (donation/dues sweep) OR a Payment
            # Entry (refund webhook), always under build_reversal_key.
            booked = find_booked_reversal(build_reversal_key(payment_id, "refund", refund_id), refund_amount)
            has_payment_history = refund_id in payment_history_map

            if booked and booked[0] == "Payment Entry":
                if has_payment_history:
                    result.refunds_processed.append(refund_id)
                else:
                    result.payment_history_missing.append(
                        {"refund_id": refund_id, "payment_entry": booked[1], "amount": refund_amount}
                    )
            elif booked and (has_payment_history or not result.donation_name):
                # Journal Entry booking. A payment with no Donation keeps no history rows,
                # so there is nothing to be missing.
                result.refunds_processed.append(refund_id)
            else:
                # Not booked -- or booked as a Journal Entry whose Donation Payment row is
                # missing. The latter stays pending on purpose: payment_history_missing
                # carries a Payment Entry name (_update_missing_payment_history reads it as
                # one), while _process_pending_refunds' already-booked branch writes the
                # row for a Journal Entry and books nothing twice.
                created_at = mollie_refund.get("createdAt") or mollie_refund.get("created_at")
                result.pending_refunds.append(
                    {
                        "refund_id": refund_id,
                        "amount": refund_amount,
                        "refund_date": created_at,
                    }
                )

        self.logger.info(
            f"✅ Refund validation complete: "
            f"{len(result.refunds_processed)} fully processed, "
            f"{len(result.pending_refunds)} need PE, "
            f"{len(result.payment_history_missing)} need payment history"
        )

    @staticmethod
    def _refund_is_paid_out(mollie_refund) -> bool:
        """Only Mollie's terminal success status counts; a missing status is not presumed paid."""
        return mollie_refund.get("status") == "refunded"

    def _check_chargeback_processing_state(
        self, payment_id: str, result: PaymentIdempotencyCheckResult, include_mollie_api: bool
    ):
        """Check chargeback processing completeness.

        Needs Mollie (the chargeback ids come from it): without it nothing is classified.
        """
        if include_mollie_api:
            # Fetch current chargebacks from Mollie to find unprocessed ones
            try:
                from ..core.client import MollieClient

                client = MollieClient()
                mollie_client = client._get_mollie_client()
                payment = self._get_payment(mollie_client, payment_id, result)
                if payment is None:
                    return
                mollie_chargebacks = payment.chargebacks.list()

                def safe_extract_chargeback_data(chargeback):
                    """Safely extract chargeback data from either dict or object format."""
                    if isinstance(chargeback, dict):
                        # Handle dictionary format
                        chargeback_id = chargeback.get("id")
                        amount = required_amount_float(chargeback, f"Chargeback {chargeback_id}")
                        reason = chargeback.get("reason", {})
                        created_at = chargeback.get("createdAt")
                    else:
                        # Handle object format
                        chargeback_id = getattr(chargeback, "id", None)
                        amount = required_amount_float(chargeback, f"Chargeback {chargeback_id}")
                        reason = getattr(chargeback, "reason", {})
                        created_at = getattr(chargeback, "createdAt", None) or getattr(
                            chargeback, "created_at", None
                        )

                    return chargeback_id, amount, reason, created_at

                result.pending_chargebacks = []
                for chargeback in mollie_chargebacks:
                    try:
                        chargeback_id, amount, reason, created_at = safe_extract_chargeback_data(chargeback)
                        if not chargeback_id:
                            continue
                        # Both shapes and both spellings, like every other Mollie field read here.
                        reversed_at = read_payment_field(chargeback, "reversed_at", "reversedAt")
                        if reversed_at:
                            self._classify_reversed_chargeback(
                                result, payment_id, chargeback_id, amount, reversed_at
                            )
                            continue
                        # #2355: the booker's own arbiter (Journal Entry or Payment Entry
                        # under build_reversal_key), not a Payment-Entry 'chb_%' query.
                        booked = find_booked_reversal(
                            build_reversal_key(payment_id, "chargeback", chargeback_id), amount
                        )
                        if booked:
                            result.chargebacks_processed.append(
                                {
                                    "chargeback_id": chargeback_id,
                                    "payment_entry": booked[1],
                                    "reversal_doctype": booked[0],
                                    "amount": amount,
                                }
                            )
                        else:
                            result.pending_chargebacks.append(
                                {
                                    "chargeback_id": chargeback_id,
                                    "amount": amount,
                                    "reason": reason,
                                    # #1806: the booking date; without it the booking fell back to today.
                                    "chargeback_date": created_at,
                                }
                            )
                    except ValueError as e:
                        # #4224: an amount-less (or non-numeric) chargeback must not be booked as 0.00.
                        refused_id = read_payment_field(chargeback, "id")
                        frappe.log_error(
                            title="Mollie chargeback refused: unusable amount",
                            message=f"Chargeback {refused_id} of {payment_id}: {e}",
                        )
                        result.record_refused_reversal("chargeback", refused_id, str(e))
                    except Exception as e:
                        self.logger.error(f"Failed to process chargeback data: {e}, chargeback: {chargeback}")

            except Exception as e:
                self.logger.error(f"Failed to fetch Mollie chargebacks for {payment_id}: {e}")
                # CRITICAL FIX: Mark check as failed instead of silent return
                result.chargeback_check_failed = True

    def _classify_reversed_chargeback(
        self, result, payment_id: str, chargeback_id: str, amount: float, reversed_at
    ) -> None:
        """A chargeback Mollie reports as reversed must not be booked (#638).

        Not booked earlier: nothing to do and nothing is recorded. Booked earlier: the
        booking has to be undone by a counter-entry, unless that already exists.
        """
        key = build_reversal_key(payment_id, "chargeback", chargeback_id)
        booked = find_booked_reversal(key, amount)
        if not booked:
            self.logger.info(f"Chargeback {chargeback_id} of {payment_id} is reversed and was never booked")
            return
        if find_booked_reversal(
            build_reversal_key(payment_id, "chargeback", f"{chargeback_id}_reversed"), amount
        ):
            result.chargebacks_processed.append(
                {
                    "chargeback_id": chargeback_id,
                    "payment_entry": booked[1],
                    "reversal_doctype": booked[0],
                    "amount": amount,
                }
            )
            return
        result.pending_chargeback_reversals.append(
            {"chargeback_id": chargeback_id, "amount": amount, "reversed_at": reversed_at}
        )

    def mark_refund_processed(self, payment_id: str, refund_id: str, payment_entry_name: str):
        """Mark a specific refund as processed in the unified state tracking."""
        self.logger.info(
            f"✅ Marked refund {refund_id} as processed for payment {payment_id} "
            f"(Payment Entry: {payment_entry_name})"
        )
        # This could be extended to maintain in-memory caching if needed

    def mark_chargeback_processed(self, payment_id: str, chargeback_id: str, payment_entry_name: str):
        """Mark a specific chargeback as processed in the unified state tracking."""
        self.logger.info(
            f"✅ Marked chargeback {chargeback_id} as processed for payment {payment_id} "
            f"(Payment Entry: {payment_entry_name})"
        )
        # This could be extended to maintain in-memory caching if needed

    def check_refund_idempotency(self, refund_id: str) -> Optional[str]:
        """
        Check if a specific refund has already been processed.

        This is the ONLY method for refund idempotency checks - consolidates all
        refund processing status verification into the unified system.
        """
        # Check for existing Payment Entry with this refund ID
        existing_pe = get_name_by_exact_mollie_id(
            "Payment Entry", "reference_no", refund_id, {"payment_type": "Pay", "docstatus": 1}
        )
        if existing_pe:
            self.logger.info(f"Refund {refund_id} already processed as Payment Entry {existing_pe}")
            return existing_pe

        # Also check for credit notes with this refund ID in remarks
        existing_credit_note = frappe.db.exists(
            "Sales Invoice",
            {
                "return_against": ["!=", ""],
                # #1277: refund_id is Mollie-supplied ("re_..."); same wildcard hazard.
                "remarks": ["like", f"%{escape_sql_like_wildcards(refund_id)}%"],
            },
        )
        if existing_credit_note:
            self.logger.info(f"Refund {refund_id} already processed as Credit Note {existing_credit_note}")
            return existing_credit_note

        return None

    def payment_entry_exists(self, payment_id: str, payment_type: str = "Receive") -> Optional[str]:
        """
        Simple check if a Payment Entry exists for a given payment ID.

        This is the canonical method for quick existence checks. All code paths
        should use this instead of direct frappe.db.exists() calls to ensure
        consistent filtering criteria.

        Args:
            payment_id: Mollie payment ID (stored in reference_no)
            payment_type: "Receive" for payments, "Pay" for refunds

        Returns:
            Payment Entry name if exists and submitted, None otherwise
        """
        return get_name_by_exact_mollie_id(
            "Payment Entry",
            "reference_no",
            payment_id,
            {"payment_type": payment_type, "docstatus": 1},
        )


# Global singleton instance - ensures consistent state across all webhook processing
_unified_idempotency_manager = None


def get_unified_idempotency_manager(target_doctype: str = "Donation") -> UnifiedIdempotencyManager:
    """Get the global unified idempotency manager instance."""
    global _unified_idempotency_manager
    if _unified_idempotency_manager is None:
        _unified_idempotency_manager = UnifiedIdempotencyManager(target_doctype)
    return _unified_idempotency_manager
