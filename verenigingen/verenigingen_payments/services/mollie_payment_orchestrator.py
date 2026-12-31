# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

"""
Mollie Payment Orchestrator - Unified orchestration for Mollie payment processing.

Consolidates the three overlapping code paths:
1. /mollie_payment_processing page → MollieDebugService methods
2. complete_partial_payments → payment_processing_recovery.py
3. DuesPaymentProcessor.process_dues_payment() → Core processing

Provides a single canonical flow for processing Mollie payments regardless of entry point.
"""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Union

import frappe
from frappe.utils import getdate, strip_html

from verenigingen.services.billing.invoice_matcher import InvoiceMatchResult, find_matching_invoice
from verenigingen.services.customer_group_resolver import resolve_non_group_customer_group
from verenigingen.utils.member_scalar_reads import get_member_values
from verenigingen.utils.settings_utils import resolve_company
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    insert_and_submit_atomically,
    reraise_if_connection_lost,
)
from verenigingen.verenigingen_payments.services.payment.booking_preflight import (
    customer_of_payer,
    refuse_unless_payer_invoice,
    refuse_unless_user_may_book,
    refuse_unless_user_may_read_new_invoice,
)
from verenigingen.verenigingen_payments.utils.invoice_candidates import (
    log_ambiguous_refusal,
    unambiguous_invoice,
)
from verenigingen.verenigingen_payments.utils.mollie_idempotency_key import (
    refuse_staff_cancelled_forward_payment,
)


def is_payment_successful(payment) -> bool:
    """
    Check if a Mollie payment is in a successful state.

    Centralizes payment status checking to ensure consistent handling
    across all processing methods.

    Args:
        payment: Mollie payment object

    Returns:
        True if payment status is 'paid', False otherwise
    """
    return getattr(payment, "status", None) == "paid"


@dataclass
class ProcessingStatus:
    """
    Status of a Mollie payment's processing in ERPNext.

    Attributes:
        payment_id: Mollie payment ID
        has_bank_transaction: Whether BT exists
        bank_transaction: BT name if exists
        has_payment_entry: Whether PE exists
        payment_entry: PE name if exists
        has_sales_invoice: Whether matching SINV exists
        sales_invoice: SINV name if exists
        bt_pe_linked: Whether BT is linked to PE
        member: Member name if identified
        status: 'complete', 'partial', or 'unprocessed'
        missing_documents: List of missing document types
    """

    payment_id: str
    has_bank_transaction: bool = False
    bank_transaction: Optional[str] = None
    has_payment_entry: bool = False
    payment_entry: Optional[str] = None
    has_sales_invoice: bool = False
    sales_invoice: Optional[str] = None
    bt_pe_linked: bool = False
    member: Optional[str] = None
    status: str = "unprocessed"
    missing_documents: List[str] = field(default_factory=list)

    @property
    def is_complete(self) -> bool:
        """Whether all required documents exist and are linked."""
        return self.status == "complete"

    @property
    def is_partial(self) -> bool:
        """Whether processing started but not complete."""
        return self.status == "partial"

    def to_dict(self) -> dict:
        """Convert to dictionary for API responses."""
        return {
            "payment_id": self.payment_id,
            "has_bank_transaction": self.has_bank_transaction,
            "bank_transaction": self.bank_transaction,
            "has_payment_entry": self.has_payment_entry,
            "payment_entry": self.payment_entry,
            "has_sales_invoice": self.has_sales_invoice,
            "sales_invoice": self.sales_invoice,
            "bt_pe_linked": self.bt_pe_linked,
            "member": self.member,
            "status": self.status,
            "missing_documents": self.missing_documents,
            "is_complete": self.is_complete,
        }


@dataclass
class PaymentProcessingResult:
    """
    Result of processing a single Mollie payment.

    Attributes:
        payment_id: Mollie payment ID
        status: 'success', 'skipped', 'error', 'already_processed', 'needs_review'
        bank_transaction: Created/existing BT name
        payment_entry: Created/existing PE name
        sales_invoice: Matched/created SINV name
        member: Member name
        actions_taken: List of actions performed
        error: Error message if failed
        skipped_reason: Reason if skipped
        failed_step: Which processing step failed (for diagnostics)
        exception_type: Type of exception that caused failure
        link_error: Specific error if BT-PE linking failed
        invoice_error: Why a missing invoice could not be created (recovery mode)
    """

    payment_id: str
    status: str = "pending"
    bank_transaction: Optional[str] = None
    payment_entry: Optional[str] = None
    sales_invoice: Optional[str] = None
    member: Optional[str] = None
    actions_taken: List[str] = field(default_factory=list)
    error: Optional[str] = None
    skipped_reason: Optional[str] = None
    reconciled: bool = False
    failed_step: Optional[str] = None
    exception_type: Optional[str] = None
    link_error: Optional[str] = None
    invoice_error: Optional[str] = None

    def to_dict(self) -> dict:
        """Convert to dictionary for API responses."""
        return {
            "payment_id": self.payment_id,
            "status": self.status,
            "bank_transaction": self.bank_transaction,
            "payment_entry": self.payment_entry,
            "sales_invoice": self.sales_invoice,
            "member": self.member,
            "actions_taken": self.actions_taken,
            "error": self.error,
            "skipped_reason": self.skipped_reason,
            "reconciled": self.reconciled,
            "failed_step": self.failed_step,
            "exception_type": self.exception_type,
            "link_error": self.link_error,
            "invoice_error": self.invoice_error,
        }


class MolliePaymentOrchestrator:
    """
    Unified orchestration layer for Mollie payment processing.

    Provides consistent flow regardless of entry point:
    - /mollie_payment_processing page (discovery mode)
    - complete_partial_payments (recovery mode)
    - Direct API calls

    Uses:
    - InvoiceMatcher for invoice lookup
    - BankTransactionCreator for BT creation with idempotency
    - DuesPaymentProcessor for PE creation and member finding
    """

    def __init__(self):
        """Initialize with required services."""
        from verenigingen.verenigingen_payments.mollie.core.client import MollieClient
        from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import (
            DuesPaymentProcessor,
        )
        from verenigingen.verenigingen_payments.services.bank_transaction_creator import (
            get_bank_transaction_creator,
        )

        self.mollie_client = MollieClient()
        self.dues_processor = DuesPaymentProcessor()
        self.bt_creator = get_bank_transaction_creator()
        self._bank_config_cache = None

    def _get_bank_account_config(self):
        """Get Mollie bank account config with per-instance caching (avoids 4x repeated validation)."""
        if self._bank_config_cache is None:
            self._bank_config_cache = self.bt_creator.get_mollie_bank_account_config()
        return self._bank_config_cache

    def _live_mollie_bank_transaction(self, payment_id: str):
        """Live Bank Transaction for this payment on the Mollie bank account, or None (#2620).

        Uses the cached config so a misconfigured account is validated (and logged) once.
        """
        return self.bt_creator.find_mollie_bank_transaction(
            payment_id, fields=["name", "docstatus", "party", "date"], config=self._get_bank_account_config()
        )

    def _bank_transaction_is_submitted(self, payment_id: str, bt_name: str) -> bool:
        """False only while ``bt_name`` is still a DRAFT after a scoped resubmit attempt (#822).

        A draft Bank Transaction is an unfinished import (an earlier caller lacked submit
        permission, #383), not a processed payment. Resolve it through the creator, scoped to the
        Mollie bank account and company like the lookup, so the draft is submitted by a caller who
        may, and reported honestly by one who may not.
        """
        if frappe.db.get_value("Bank Transaction", bt_name, "docstatus") != 0:
            return True
        config = self._get_bank_account_config()
        self.bt_creator._resolve_existing_bank_transaction(
            payment_id, config["bank_account"], config["company"]
        )
        return frappe.db.get_value("Bank Transaction", bt_name, "docstatus") != 0

    def _stop_at_draft_bank_transaction(self, result: "PaymentProcessingResult") -> "PaymentProcessingResult":
        """Stop BEFORE any Payment Entry exists while the Bank Transaction is still a draft (#822).

        A Payment Entry linked to a draft makes get_processing_status() read the pair as complete,
        so a later retry by a caller who may submit would answer already_processed and the draft
        would stay a draft for good. Stopping here leaves nothing to hide it.
        """
        result.status = "error"
        result.error = (
            f"Bank Transaction {result.bank_transaction} is still a draft (submit refused or failed)"
        )
        return result

    def _draft_bank_transaction_blocks(self, payment_id: str, status, result) -> bool:
        """True (result set to error) when this payment's Bank Transaction is still a draft (#822)."""
        if not status.has_bank_transaction:
            return False
        result.bank_transaction = status.bank_transaction
        if self._bank_transaction_is_submitted(payment_id, status.bank_transaction):
            return False
        self._stop_at_draft_bank_transaction(result)
        return True

    def clear_bank_config_cache(self) -> None:
        """Reset the cached Mollie bank-account configuration (#867).

        `_get_bank_account_config` populates `self._bank_config_cache` from
        `bt_creator.get_mollie_bank_account_config()` exactly once and reuses it
        forever after, because `get_payment_orchestrator()` returns a module-level
        singleton that survives for the life of the worker process. Unlike the
        sibling caches in this app (`sepa_config_manager`, `sepa_xml_adapter`),
        this one previously had no reset method at all -- see
        `reset_payment_orchestrator` below, wired via `hooks/doc_events.py`.
        """
        self._bank_config_cache = None

    def get_processing_status(self, payment_id: str) -> ProcessingStatus:
        """
        Check what documents exist for a Mollie payment.

        Comprehensive status check that identifies:
        - Existing Bank Transaction
        - Existing Payment Entry
        - Matching Sales Invoice
        - Whether BT and PE are linked
        - Associated member

        Args:
            payment_id: Mollie payment ID (e.g., 'tr_abc123')

        Returns:
            ProcessingStatus with complete document state
        """
        status = ProcessingStatus(payment_id=payment_id)

        # Check for Bank Transaction
        # Scoped to the Mollie bank account, live rows only: reference_number is unique
        # per bank account (#1267), so another account's row or a cancelled one is not
        # this payment's booking (#2620).
        bt = self._live_mollie_bank_transaction(payment_id)

        if bt:
            status.has_bank_transaction = True
            status.bank_transaction = bt.name

            # Try to get member from party (Customer)
            if bt.party:
                member = frappe.db.get_value("Member", {"customer": bt.party}, "name")
                if member:
                    status.member = member

        # Check for Payment Entry (must be submitted, docstatus=1)
        pe = None
        if bt:
            # Check if PE is linked to BT
            pe_link = frappe.db.get_value(
                "Bank Transaction Payments",
                {"parent": bt.name, "payment_document": "Payment Entry"},
                "payment_entry",
            )
            if pe_link:
                # Verify the linked PE is submitted (not cancelled)
                pe_docstatus = frappe.db.get_value("Payment Entry", pe_link, "docstatus")
                if pe_docstatus == 1:
                    pe = pe_link
                    status.bt_pe_linked = True

        # Also check for PE with matching reference (must be submitted, not cancelled)
        if not pe:
            pe = frappe.db.get_value("Payment Entry", {"reference_no": payment_id, "docstatus": 1}, "name")

        if pe:
            status.has_payment_entry = True
            status.payment_entry = pe

            # Get member from PE if we don't have it yet
            if not status.member:
                pe_party = frappe.db.get_value("Payment Entry", pe, "party")
                if pe_party:
                    member = frappe.db.get_value("Member", {"customer": pe_party}, "name")
                    if member:
                        status.member = member

            # Check for linked Sales Invoice in PE references
            sinv_ref = frappe.db.get_value(
                "Payment Entry Reference",
                {"parent": pe, "reference_doctype": "Sales Invoice"},
                "reference_name",
            )
            if sinv_ref:
                status.has_sales_invoice = True
                status.sales_invoice = sinv_ref

        # If no linked SINV but we have member and BT date, look for matching invoice
        if not status.sales_invoice and status.member and bt:
            from verenigingen.services.billing.coverage_calculator import calculate_coverage_for_payment_date

            coverage_start, coverage_end = calculate_coverage_for_payment_date(status.member, bt.date)

            member_doc = frappe.get_doc("Member", status.member)
            if member_doc.customer:
                # This status is NOT read-only: `_resolve_invoice` hands
                # `status.sales_invoice` straight to `_create_payment_entry_for_dues`,
                # so whatever is named here is what the money lands on. It used to be
                # `frappe.db.get_value` with no `order_by` -- `creation DESC` -- and
                # `(customer, coverage_start, coverage_end)` is not unique, which is
                # why `coverage_overlap_detector` exists (#578).
                choice = unambiguous_invoice(
                    filters={
                        "customer": member_doc.customer,
                        "custom_coverage_start_date": coverage_start,
                        "custom_coverage_end_date": coverage_end,
                        "docstatus": 1,
                        "outstanding_amount": [">", 0],
                    },
                    # `amount=None`: at a coverage-keyed site the amount is not
                    # evidence, and a duplicate on this window usually exists BECAUSE
                    # the price changed -- so the invoice matching an unchanged standing
                    # order is the stale one. One candidate still wins; several are
                    # refused. Same reasoning as
                    # `invoice_matcher._find_invoice_by_calculated_coverage`.
                    amount=None,
                    fields=["name"],
                )
                if choice.invoice:
                    status.sales_invoice = choice.invoice["name"]
                    status.has_sales_invoice = True
                elif choice.is_ambiguous:
                    log_ambiguous_refusal(
                        title="Mollie Payment Status Invoice Ambiguous",
                        refused=choice,
                        detail=(
                            f"Mollie payment {payment_id} for customer "
                            f"{member_doc.customer} could be for any of "
                            f"{choice.candidates} invoices covering "
                            f"{coverage_start} to {coverage_end}; refusing to choose "
                            f"one, so this payment is reported as missing its invoice. "
                            f"Link it manually to the intended invoice."
                        ),
                    )

        # Determine overall status
        if status.has_bank_transaction and status.has_payment_entry and status.has_sales_invoice:
            if status.bt_pe_linked:
                status.status = "complete"
            else:
                status.status = "partial"
                status.missing_documents.append("Bank Transaction → Payment Entry Link")
        elif status.has_bank_transaction or status.has_payment_entry or status.has_sales_invoice:
            status.status = "partial"
            if not status.has_bank_transaction:
                status.missing_documents.append("Bank Transaction")
            if not status.has_payment_entry:
                status.missing_documents.append("Payment Entry")
            if not status.has_sales_invoice:
                status.missing_documents.append("Sales Invoice")
            if not status.bt_pe_linked and status.has_bank_transaction and status.has_payment_entry:
                status.missing_documents.append("Bank Transaction → Payment Entry Link")
        else:
            status.status = "unprocessed"
            status.missing_documents = ["Bank Transaction", "Payment Entry", "Sales Invoice"]

        # A DRAFT Bank Transaction is not a booking (#3379, as #822). Without this a pair the
        # pre-#822 flow left (draft BT + linked submitted PE) reads "complete", and process_payment
        # answers already_processed before its draft guard can resubmit the row.
        if bt and bt.docstatus == 0:
            status.status = "partial"
            status.missing_documents.append("Bank Transaction (still a draft)")

        return status

    def find_matching_invoice(
        self,
        member_name: str,
        payment_date: Union[date, datetime],
        amount: Union[float, Decimal],
    ) -> InvoiceMatchResult:
        """
        Find best matching unpaid invoice for a payment.

        Delegates to centralized InvoiceMatcher service.

        Args:
            member_name: Member record name
            payment_date: Payment date
            amount: Payment amount in EUR

        Returns:
            InvoiceMatchResult with match details
        """
        return find_matching_invoice(
            member_name=member_name,
            payment_date=payment_date,
            payment_amount=amount,
            check_overlap=True,
        )

    def process_payment(
        self,
        payment_id: str,
        payment: Optional[Any] = None,
        member_name: Optional[str] = None,
        invoice_name: Optional[str] = None,
        create_missing_invoice: bool = False,
    ) -> PaymentProcessingResult:
        """
        Process a single Mollie payment through the canonical flow.

        This is the primary entry point for payment processing. It handles:
        1. Idempotency (skip if already processed)
        2. Member identification
        3. Invoice matching or creation
        4. Bank Transaction creation
        5. Payment Entry creation (with invoice reference)
        6. BT ↔ PE reconciliation

        Args:
            payment_id: Mollie payment ID
            payment: Optional pre-fetched Mollie payment object
            member_name: Optional pre-resolved member name
            invoice_name: Optional pre-matched invoice name
            create_missing_invoice: If True, creates invoice if not found (recovery mode)
                                   If False, skips invoice creation (discovery mode)

        Returns:
            PaymentProcessingResult with processing outcome
        """
        result = PaymentProcessingResult(payment_id=payment_id)

        try:
            # Validate preconditions (idempotency, status, type, member)
            status, payment, member_name = self._validate_payment_preconditions(
                payment_id, payment, member_name, result
            )
            if status is None:
                return result

            result.member = member_name

            # Everything that can refuse the Payment Entry is asked before the first write: a refusal
            # after the Bank Transaction would leave the payment half booked.
            if not status.has_payment_entry:
                customer = customer_of_payer(member_name)
                if invoice_name:
                    refuse_unless_payer_invoice(invoice_name, customer)
                refuse_unless_user_may_book(invoice_name)
                if create_missing_invoice and not invoice_name:
                    refuse_unless_user_may_read_new_invoice(member_name, customer, resolve_company())

            # A draft Bank Transaction stops the run BEFORE anything is written (#822): an invoice
            # created first would be created again on every refused retry.
            if self._draft_bank_transaction_blocks(payment_id, status, result):
                return result

            # Extract payment data
            from verenigingen.verenigingen_payments.utils.payment_data_extractor import (
                get_payment_data_extractor,
            )

            extractor = get_payment_data_extractor()
            payment_amount = extractor.extract_amount(payment)
            payment_date = extractor.extract_date(payment, field_name="paid_at")

            # Step 1: Find or create invoice
            invoice_name = invoice_name or self._resolve_invoice(
                status, member_name, payment_date, payment_amount, create_missing_invoice, result
            )
            result.sales_invoice = invoice_name
            if invoice_name and not status.has_payment_entry:
                # The invoice that was matched here is known only now
                refuse_unless_payer_invoice(invoice_name, customer)
                refuse_unless_user_may_book(invoice_name)

            # Extract and save consumer bank data (IBAN, etc.)
            self.dues_processor._extract_and_save_consumer_bank_data(member_name, payment)

            # Step 2: Create Bank Transaction (if not exists)
            if not status.has_bank_transaction:
                bt_name = self._create_bank_transaction(payment, member_name)
                if bt_name:
                    result.bank_transaction = bt_name
                    result.actions_taken.append(f"Created Bank Transaction: {bt_name}")
                    status.has_bank_transaction = True
                    status.bank_transaction = bt_name
            else:
                result.bank_transaction = status.bank_transaction
                result.actions_taken.append(f"Bank Transaction exists: {status.bank_transaction}")

            # Step 3: Create Payment Entry (if not exists and we have invoice)
            if not status.has_payment_entry:
                pe_name = self.dues_processor._create_payment_entry_for_dues(
                    member_name,
                    payment,
                    invoice_name=invoice_name,
                    # Step 1 already matched or created: None is its answer, not a reason to try again
                    allow_invoice_creation=False,
                    # In recovery mode, require invoice - don't create orphaned PEs
                    require_invoice=create_missing_invoice,
                )
                if pe_name:
                    result.payment_entry = pe_name
                    result.actions_taken.append(f"Created Payment Entry: {pe_name}")
                    status.has_payment_entry = True
                    status.payment_entry = pe_name
                elif create_missing_invoice and not invoice_name:
                    # Recovery mode but no invoice - this is a failure, not a success
                    result.actions_taken.append(
                        f"FAILED: Cannot create Payment Entry - no valid invoice for payment {payment_id}. "
                        + (
                            f"Reason: {result.invoice_error}"
                            if result.invoice_error
                            else "The steps above say why no invoice was used."
                        )
                    )
                    result.failed_step = "create_payment_entry"
            else:
                result.payment_entry = status.payment_entry
                result.actions_taken.append(f"Payment Entry exists: {status.payment_entry}")

            # Step 4: Link BT ↔ PE (if both exist but not linked)
            if status.has_bank_transaction and status.has_payment_entry and not status.bt_pe_linked:
                linked = self._link_bt_to_pe(
                    bt_name=result.bank_transaction,
                    pe_name=result.payment_entry,
                )
                if linked:
                    result.reconciled = True
                    result.actions_taken.append(
                        f"Linked BT {result.bank_transaction} to PE {result.payment_entry}"
                    )
                else:
                    # Log linking failure for troubleshooting - this indicates a reconciliation issue
                    link_error_msg = (
                        f"Failed to link BT {result.bank_transaction} to PE {result.payment_entry}"
                    )
                    frappe.log_error(
                        title="Mollie BT-PE Link Failure",
                        message=f"{link_error_msg} for payment {payment_id}",
                    )
                    result.link_error = link_error_msg
                    result.actions_taken.append(f"Warning: {link_error_msg}")

            self._determine_final_status(result)

        except NON_RESUMABLE_DB_ERRORS:
            # #3013: a 1213/1205 has already discarded (1213) or half-applied (1205) the unit of work;
            # reporting it as a normal result lets the caller carry on and count work that is gone.
            raise
        except Exception as e:
            reraise_if_connection_lost(e)
            result.status = "error"
            result.error = str(e)
            result.exception_type = type(e).__name__
            self._determine_failed_step(result)
            # Log error with short title (Error Log title field has 140 char limit)
            frappe.log_error(
                title="Mollie Payment Orchestrator Error",
                message=f"Error processing payment {payment_id} at step '{result.failed_step}': {e}",
            )

        return result

    def _validate_payment_preconditions(
        self,
        payment_id: str,
        payment: Optional[Any],
        member_name: Optional[str],
        result: PaymentProcessingResult,
    ) -> tuple:
        """Validate preconditions for payment processing.

        Checks idempotency, fetches payment if needed, validates status/type,
        and resolves member identity.

        Returns:
            (status, payment, member_name) if valid.
            (None, None, None) if result was populated with an early-exit status.
        """
        status = self.get_processing_status(payment_id)

        if status.is_complete:
            result.status = "already_processed"
            result.bank_transaction = status.bank_transaction
            result.payment_entry = status.payment_entry
            result.sales_invoice = status.sales_invoice
            result.member = status.member
            result.skipped_reason = "Already fully processed"
            return None, None, None

        if not payment:
            payment = self.mollie_client.sdk_client.payments.get(payment_id)

        if not is_payment_successful(payment):
            result.status = "skipped"
            result.skipped_reason = f"Payment status is '{payment.status}', not 'paid'"
            return None, None, None

        payment_type = self.dues_processor.identify_payment_type(payment)
        if payment_type != "dues":
            result.status = "skipped"
            result.skipped_reason = f"Payment type is '{payment_type}', not membership dues"
            return None, None, None

        if not member_name:
            member_name = status.member or self.dues_processor.find_member_for_payment(payment)

        if not member_name:
            result.status = "error"
            result.error = "Cannot determine member for payment"
            return None, None, None

        return status, payment, member_name

    def _determine_final_status(self, result: PaymentProcessingResult) -> None:
        """Set result.status based on which documents were successfully created."""
        if result.failed_step:
            result.status = "partial"
            result.error = f"Processing incomplete: failed at step '{result.failed_step}'"
            if result.invoice_error:
                result.error += f": {result.invoice_error}"
        elif result.bank_transaction and result.payment_entry:
            result.status = "success"
        elif result.bank_transaction or result.payment_entry:
            result.status = "partial"
            missing = []
            if not result.bank_transaction:
                missing.append("Bank Transaction")
            if not result.payment_entry:
                missing.append("Payment Entry")
            result.error = f"Partial processing: missing {', '.join(missing)}"
        else:
            result.status = "error"
            result.error = "No documents created"

    def _determine_failed_step(self, result: PaymentProcessingResult) -> None:
        """Determine which processing step failed based on partial result state."""
        if not result.sales_invoice and not result.bank_transaction:
            result.failed_step = "invoice_matching"
        elif not result.bank_transaction:
            result.failed_step = "create_bank_transaction"
        elif not result.payment_entry:
            result.failed_step = "create_payment_entry"
        else:
            result.failed_step = "link_bt_pe"

    def _resolve_invoice(
        self,
        status: ProcessingStatus,
        member_name: str,
        payment_date: date,
        payment_amount: float,
        create_missing_invoice: bool,
        result: PaymentProcessingResult,
    ) -> Optional[str]:
        """Resolve the invoice for a payment: match existing, validate cached, or create new.

        Handles TOCTOU prevention (cached invoice may have been paid between status check
        and execution) and recovery-mode invoice creation.

        Returns:
            Invoice name, or None if no invoice resolved.
        """
        if not status.sales_invoice:
            return self._resolve_invoice_fresh(
                member_name, payment_date, payment_amount, create_missing_invoice, result
            )

        # Re-validate that the status-cached invoice is still payable.
        # This prevents TOCTOU issues where invoice was paid between status check and execution.
        cached_outstanding = frappe.db.get_value("Sales Invoice", status.sales_invoice, "outstanding_amount")
        if cached_outstanding and float(cached_outstanding) > 0:
            return status.sales_invoice

        # Invoice from status check is no longer payable — try to find another
        result.actions_taken.append(
            f"Invoice {status.sales_invoice} is now fully paid, searching for alternative"
        )
        return self._resolve_invoice_fresh(
            member_name, payment_date, payment_amount, create_missing_invoice, result
        )

    def _resolve_invoice_fresh(
        self,
        member_name: str,
        payment_date: date,
        payment_amount: float,
        create_missing_invoice: bool,
        result: PaymentProcessingResult,
    ) -> Optional[str]:
        """Find a matching invoice or create one if in recovery mode.

        Returns:
            Invoice name, or None if no invoice found/created.
        """
        match_result = self.find_matching_invoice(
            member_name=member_name,
            payment_date=payment_date,
            amount=payment_amount,
        )

        if match_result.found:
            result.actions_taken.append(
                f"Matched invoice {match_result.invoice_name} ({match_result.match_type})"
            )
            if match_result.overlap_warning:
                result.actions_taken.append(f"Warning: {match_result.overlap_warning}")
            return match_result.invoice_name

        # A REFUSAL is not "no invoice found", and the difference matters most here:
        # recovery mode (`create_missing_invoice=True`, set by
        # `payment_processing_recovery.complete_partial_payments`) would otherwise treat
        # a refusal as "nothing exists" and CREATE a third invoice. A member two months
        # in arrears on a flat fee who pays one month would then be billed a third for
        # having paid, with both arrears still open -- strictly worse than the arbitrary
        # pick this refusal replaced. `ambiguous_candidates` exists for this branch.
        if match_result.ambiguous_candidates:
            result.actions_taken.append(
                f"Refused to choose between {match_result.ambiguous_candidates} candidate "
                f"invoices; no invoice was resolved and none was created"
            )
            return None

        if create_missing_invoice:
            invoice_name = self._create_invoice_if_safe(
                member_name=member_name,
                payment_date=payment_date,
                payment_amount=payment_amount,
                result=result,
            )
            if invoice_name:
                result.actions_taken.append(f"Created Sales Invoice: {invoice_name}")
            return invoice_name

        # Discovery mode: don't create, just note it
        result.actions_taken.append("No matching invoice found (create_missing_invoice=False)")
        return None

    def _create_bank_transaction(
        self,
        payment: Any,
        member_name: str,
    ) -> Optional[str]:
        """
        Create Bank Transaction for a Mollie payment.

        Uses BankTransactionCreator service with proper idempotency.

        Args:
            payment: Mollie payment object
            member_name: Member name for party linking

        Returns:
            Bank Transaction name if created, None otherwise
        """
        # Get configuration
        config = self._get_bank_account_config()
        if config.get("error"):
            frappe.log_error(
                title="Mollie Bank Account Config Error",
                message=f"Bank account config error: {config['error']}",
            )
            return None

        # Get customer for party linking
        customer = frappe.db.get_value("Member", member_name, "customer")

        return self.bt_creator.create_from_mollie_payment(
            payment=payment,
            bank_account=config["bank_account"],
            company=config["company"],
            additional_description=f"Member: {member_name}",
            party_type="Customer" if customer else None,
            party=customer,
        )

    def _create_invoice_if_safe(
        self,
        member_name: str,
        payment_date: date,
        payment_amount: float,
        result: PaymentProcessingResult,
    ) -> Optional[str]:
        """
        Create invoice only if no coverage overlap exists.

        Performs overlap detection before creating to prevent duplicates.

        Args:
            member_name: Member name
            payment_date: Payment date for coverage calculation
            payment_amount: Payment amount
            result: Result object to update with warnings

        Returns:
            Sales Invoice name if created, None otherwise
        """
        from verenigingen.services.billing.coverage_calculator import calculate_coverage_for_payment_date
        from verenigingen.services.billing.coverage_overlap_detector import check_coverage_overlap

        # Calculate expected coverage
        coverage_start, coverage_end = calculate_coverage_for_payment_date(member_name, payment_date)

        # Get customer
        member = get_member_values(member_name, ["customer"])  # #1748
        if not member.customer:
            result.actions_taken.append("Cannot create invoice: member has no customer")
            return None

        # Check for overlap
        overlap_result = check_coverage_overlap(
            customer=member.customer,
            proposed_start=coverage_start,
            proposed_end=coverage_end,
            exclude_cancelled=True,
        )

        if overlap_result.has_overlap:
            if overlap_result.exact_match:
                # Exact match found - but only use it if it has outstanding amount
                exact = frappe.db.get_value(
                    "Sales Invoice",
                    overlap_result.exact_match,
                    ["outstanding_amount", "docstatus"],
                    as_dict=True,
                )
                if exact and exact.docstatus == 0:
                    # A DRAFT covers this period: not payable (Payment Entry refuses an
                    # unsubmitted reference) and not "already paid" either, since ERPNext
                    # computes outstanding_amount on every non-cancelled save. Creating a
                    # second invoice would duplicate the draft.
                    result.actions_taken.append(
                        f"Draft invoice {overlap_result.exact_match} covers this period; "
                        f"cannot allocate to a draft and will not duplicate it. "
                        f"Manual review required."
                    )
                    return None
                outstanding = exact.outstanding_amount if exact else None
                if outstanding and float(outstanding) > 0:
                    result.actions_taken.append(
                        f"Found existing unpaid invoice with exact coverage: {overlap_result.exact_match}"
                    )
                    return overlap_result.exact_match
                else:
                    # Invoice exists but is already paid - need to create new one
                    result.actions_taken.append(
                        f"Existing invoice {overlap_result.exact_match} is already paid, creating new invoice"
                    )
                    # Fall through to invoice creation below
            else:
                # Overlapping but not exact - flag for review
                overlapping_names = [inv["name"] for inv in overlap_result.overlapping_invoices]
                result.actions_taken.append(
                    f"Coverage overlap detected with: {', '.join(overlapping_names)}. "
                    f"Manual review required."
                )
                return None

        # Ensure fiscal year exists before invoice creation
        from verenigingen.e_boekhouden.utils.invoice_helpers import ensure_fiscal_year_exists

        company = resolve_company()

        try:
            fiscal_year = ensure_fiscal_year_exists(payment_date, company)
            if fiscal_year:
                result.actions_taken.append(f"Ensured Fiscal Year: {fiscal_year}")
        except NON_RESUMABLE_DB_ERRORS:
            # #3013: a 1213/1205 has already discarded (1213) or half-applied (1205) the unit of work;
            # reporting it as a normal result lets the caller carry on and count work that is gone.
            raise
        except Exception as fy_error:
            result.actions_taken.append(f"Cannot create invoice: missing fiscal year for {payment_date}")
            frappe.log_error(
                title="Mollie Fiscal Year Error",
                message=f"Could not ensure fiscal year for {payment_date}: {fy_error}",
            )
            return None

        # Safe to create
        problems = []
        invoice_name = self.dues_processor._get_or_create_historical_invoice(
            member_name, payment_date, payment_amount, problems=problems
        )
        if problems:
            result.invoice_error = "; ".join(problems)
        return invoice_name

    def _link_bt_to_pe(self, bt_name: str, pe_name: str) -> bool:
        """
        Link Bank Transaction to Payment Entry.

        Delegates to BankTransactionCreator.link_payment_entry() which uses
        ERPNext's standard reconciliation pattern.

        Args:
            bt_name: Bank Transaction name
            pe_name: Payment Entry name

        Returns:
            True if linked successfully, False otherwise
        """
        return self.bt_creator.link_payment_entry(bt_name, pe_name)

    def process_orphaned_payment(
        self,
        payment_id: str,
        payment: Optional[Any] = None,
        allow_anonymous: bool = True,
    ) -> PaymentProcessingResult:
        """
        Process an orphaned payment (no member match) - creates Bank Transaction only.

        This handles payments that cannot be matched to a member but still need
        to be recorded for accounting purposes. It:
        1. Attempts to find or create a Customer from Mollie customer data (if available)
        2. Creates Bank Transaction (linked to Customer if found, otherwise unlinked)
        3. Does NOT create Payment Entry or Sales Invoice

        Args:
            payment_id: Mollie payment ID
            payment: Optional pre-fetched Mollie payment object
            allow_anonymous: If True, allows creating BT without Customer link when
                           no Mollie customer ID exists (default: True)

        Returns:
            PaymentProcessingResult with processing outcome
        """
        result = PaymentProcessingResult(payment_id=payment_id)

        try:
            # Check if BT already exists (idempotency)
            # Mollie account, live rows only (#2620; see get_processing_status)
            existing = self._live_mollie_bank_transaction(payment_id)
            existing_bt = existing.name if existing else None
            if existing_bt:
                result.bank_transaction = existing_bt
                if not self._bank_transaction_is_submitted(payment_id, existing_bt):
                    result.status = "error"
                    result.error = (
                        f"Bank Transaction {existing_bt} is still a draft (submit refused or failed)"
                    )
                    return result
                result.status = "already_processed"
                result.skipped_reason = "Bank Transaction already exists"
                return result

            # Fetch payment from Mollie if not provided
            if not payment:
                payment = self.mollie_client.sdk_client.payments.get(payment_id)

            # Validate payment status
            if not is_payment_successful(payment):
                result.status = "skipped"
                result.skipped_reason = f"Payment status is '{payment.status}', not 'paid'"
                return result

            # Resolve the BT configuration BEFORE the customer step: with an unresolvable
            # Mollie account the lookup above sees no row, and creating a Customer for a
            # payment that may already be booked would be a side effect with no BT (#2620).
            config = self._get_bank_account_config()
            if config.get("error"):
                result.status = "error"
                result.error = f"Bank account config error: {config['error']}"
                return result

            # Get Mollie customer ID and try to find/create Customer
            mollie_customer_id = getattr(payment, "customer_id", None)
            customer_name = None

            if mollie_customer_id:
                # Try to find or create Customer from Mollie data
                customer_name = self._find_or_create_customer_from_mollie(mollie_customer_id, payment, result)
            elif not allow_anonymous:
                # No customer ID and anonymous not allowed
                result.status = "error"
                result.error = "Payment has no Mollie customer ID and anonymous processing is disabled"
                return result
            else:
                # Anonymous payment - no customer ID available
                result.actions_taken.append("Anonymous payment (no Mollie customer ID)")

            # Build description based on available info
            description_parts = ["Orphaned payment (no member match)"]
            if not customer_name:
                description_parts.append("NEEDS MANUAL REVIEW")

            # Create Bank Transaction
            bt_name = self.bt_creator.create_from_mollie_payment(
                payment=payment,
                bank_account=config["bank_account"],
                company=config["company"],
                additional_description=" | ".join(description_parts),
                party_type="Customer" if customer_name else None,
                party=customer_name,
            )

            if bt_name:
                result.bank_transaction = bt_name
                result.status = "success"
                result.actions_taken.append(f"Created Bank Transaction: {bt_name}")
                if customer_name:
                    result.actions_taken.append(f"Linked to Customer: {customer_name}")
                else:
                    result.actions_taken.append("No party link - requires manual reconciliation")
            else:
                result.status = "error"
                result.error = "Failed to create Bank Transaction"

        except NON_RESUMABLE_DB_ERRORS:
            # #3013: a 1213/1205 has already discarded (1213) or half-applied (1205) the unit of work;
            # reporting it as a normal result lets the caller carry on and count work that is gone.
            raise
        except Exception as e:
            result.status = "error"
            result.error = str(e)
            frappe.log_error(
                title="Mollie Orphaned Payment Error",
                message=f"Error processing orphaned payment {payment_id}: {e}",
            )

        return result

    def process_orphaned_payment_with_invoice(
        self,
        payment_id: str,
        payment: Optional[Any] = None,
    ) -> PaymentProcessingResult:
        """
        Process an orphaned payment by creating SI, PE, and BT with a fallback customer.

        WARNING: This creates invoices for payments that could NOT be matched to any member.
        These invoices require manual review to:
        - Identify the actual member (if possible)
        - Reallocate the payment to the correct member
        - Or write off as unidentifiable donation

        The invoices are created with:
        - A generic "Orphaned Payments" customer
        - Clear warning remarks indicating manual review is needed
        - No cost center (defaults to company cost center)

        Args:
            payment_id: Mollie payment ID
            payment: Optional pre-fetched Mollie payment object

        Returns:
            PaymentProcessingResult with processing outcome
        """
        result = PaymentProcessingResult(payment_id=payment_id)

        try:
            # Idempotency. Mollie retries a webhook until it gets a 2xx, and this path
            # previously checked nothing before creating documents: a redelivery produced
            # a SECOND orphan Sales Invoice and a SECOND Payment Entry for the same
            # payment. The other three gateway paths all guard (Mollie dues via
            # UnifiedIdempotencyManager.payment_entry_exists, Ponto on reference_no, ING
            # on transaction status); this one was the gap.
            #
            # get_processing_status() already answers all of it - has_payment_entry,
            # has_sales_invoice, has_bank_transaction - and this function already called
            # it further down, but consulted only the Bank Transaction. Fetch it once,
            # up front, and honour the whole answer.
            status = self.get_processing_status(payment_id)
            if status.has_payment_entry:
                result.status = "skipped"
                result.skipped_reason = f"Payment Entry {status.payment_entry} already exists"
                result.payment_entry = status.payment_entry
                result.sales_invoice = status.sales_invoice
                result.bank_transaction = status.bank_transaction
                return result

            # Fetch payment if not provided
            if not payment:
                payment = self.mollie_client.get_payment(payment_id)

            if not payment:
                result.status = "error"
                result.error = f"Payment {payment_id} not found in Mollie"
                return result

            # Check payment status
            if not is_payment_successful(payment):
                result.status = "skipped"
                result.skipped_reason = f"Payment status is '{getattr(payment, 'status', 'unknown')}'"
                return result

            # Extract payment data
            from verenigingen.verenigingen_payments.utils.payment_data_extractor import (
                get_payment_data_extractor,
            )

            extractor = get_payment_data_extractor()
            payment_amount = extractor.extract_amount(payment)
            payment_date = extractor.extract_date(payment, field_name="paid_at")

            # Staff cancelled this payment's entry: do not book it again (#2406). Refused before any
            # invoice or Bank Transaction exists, so a refused redelivery leaves nothing behind;
            # "skipped" is acknowledged (no retry) and the alert names the payment for staff.
            if refuse_staff_cancelled_forward_payment(payment_id, payment_amount, "the orphan payment flow"):
                result.status = "skipped"
                result.skipped_reason = "Payment Entry was cancelled by staff; not booked again"
                return result

            # Before the orphan invoice exists: status.sales_invoice is empty until a Payment Entry
            # exists, so an invoice made before this stop would be made again on every refused retry.
            if self._draft_bank_transaction_blocks(payment_id, status, result):
                return result

            # Before the first write, as in process_payment
            refuse_unless_user_may_book()

            result.actions_taken.append("WARNING: Processing as ORPHANED payment - no member match found")

            # Get or create orphaned payments customer
            orphan_customer = self._get_or_create_orphan_customer()
            if not orphan_customer:
                result.status = "error"
                result.error = "Could not create orphan payments customer"
                return result

            result.actions_taken.append(f"Using fallback customer: {orphan_customer}")

            # Reuse an invoice from a partially-completed earlier run rather than
            # creating a second one for the same payment. Without this, a redelivery
            # that got past invoice creation but failed before the Payment Entry left a
            # duplicate invoice behind on every retry.
            # status.sales_invoice is only filled once a Payment Entry exists (and then this path
            # already returned), so the earlier run's invoice is looked up by its remarks (#3407).
            invoice_name = status.sales_invoice or self._find_live_orphan_invoice(payment_id, orphan_customer)
            if invoice_name:
                result.actions_taken.append(f"Reusing existing orphan Sales Invoice: {invoice_name}")
            else:
                problems = []
                invoice_name = self._create_orphan_invoice(
                    payment_id=payment_id,
                    customer=orphan_customer,
                    amount=payment_amount,
                    payment_date=payment_date,
                    payment_description=getattr(payment, "description", None),
                    problems=problems,
                )

            if invoice_name:
                result.sales_invoice = invoice_name
                if not any("Reusing existing orphan" in a for a in result.actions_taken):
                    result.actions_taken.append(f"Created orphan Sales Invoice: {invoice_name}")
            else:
                result.status = "error"
                result.error = ": ".join(["Failed to create orphan invoice", *problems])
                return result

            # Create Bank Transaction (status was fetched once, up front)
            if not status.has_bank_transaction:
                bt_name = self._create_orphan_bank_transaction(
                    payment=payment,
                    customer=orphan_customer,
                )
                if bt_name:
                    result.bank_transaction = bt_name
                    result.actions_taken.append(f"Created Bank Transaction: {bt_name}")
            else:
                result.bank_transaction = status.bank_transaction
                result.actions_taken.append(f"Bank Transaction exists: {status.bank_transaction}")

            # Create Payment Entry
            pe_name = self._create_orphan_payment_entry(
                payment_id=payment_id,
                customer=orphan_customer,
                invoice_name=invoice_name,
                amount=payment_amount,
                payment_date=payment_date,
            )

            if pe_name:
                result.payment_entry = pe_name
                result.actions_taken.append(f"Created Payment Entry: {pe_name}")
            else:
                result.status = "partial"
                result.error = "Created invoice but failed to create Payment Entry"
                return result

            # Link BT to PE
            if result.bank_transaction and result.payment_entry:
                linked = self._link_bt_to_pe(result.bank_transaction, result.payment_entry)
                if linked:
                    result.actions_taken.append(
                        f"Linked BT {result.bank_transaction} to PE {result.payment_entry}"
                    )

            result.status = "success"
            result.actions_taken.append(
                "REMINDER: This payment requires manual review to identify the member"
            )

        except NON_RESUMABLE_DB_ERRORS:
            # #3013: a 1213/1205 has already discarded (1213) or half-applied (1205) the unit of work;
            # reporting it as a normal result lets the caller carry on and count work that is gone.
            raise
        except Exception as e:
            reraise_if_connection_lost(e)
            result.status = "error"
            result.error = str(e)
            frappe.log_error(
                title="Mollie Orphan Invoice Error",
                message=f"Error processing orphaned payment with invoice {payment_id}: {e}",
            )

        return result

    def _get_or_create_orphan_customer(self) -> Optional[str]:
        """Get or create the orphaned payments fallback customer."""
        orphan_customer_name = "Orphaned Mollie Payments"

        # Check if exists
        existing = frappe.db.get_value("Customer", {"customer_name": orphan_customer_name}, "name")
        if existing:
            return existing

        # Create it
        try:
            customer = frappe.new_doc("Customer")
            customer.customer_name = orphan_customer_name
            customer.customer_type = "Individual"
            customer.customer_group = resolve_non_group_customer_group()
            customer.territory = (
                frappe.db.get_single_value("Selling Settings", "territory") or "All Territories"
            )
            # Clear warning in the customer record
            customer.customer_details = (
                "AUTO-CREATED: This customer is used for Mollie payments that could not be "
                "matched to any member. Invoices assigned to this customer require manual "
                "review to identify the actual member."
            )

            # Security: System creates orphan customer for unmatched payments during authenticated webhook processing
            customer.insert(ignore_permissions=True)
            frappe.logger().info(f"Created orphan customer: {customer.name}")
            return customer.name

        except NON_RESUMABLE_DB_ERRORS:
            # #3013: a 1213/1205 has already discarded (1213) or half-applied (1205) the unit of work;
            # reporting it as a normal result lets the caller carry on and count work that is gone.
            raise
        except Exception as e:
            frappe.log_error(
                title="Orphan Customer Creation Error",
                message=f"Failed to create orphan customer: {e}",
            )
            return None

    def _find_live_orphan_invoice(self, payment_id: str, customer: str) -> Optional[str]:
        """The submitted orphan invoice an earlier, incomplete run made for this payment id (#3407).

        _create_orphan_invoice stamps 'Mollie Payment ID: <id>' on its own line in the remarks. The
        LIKE only narrows the candidates (it would also match 'tr_1' inside 'tr_12', and '_' is a
        wildcard); the exact-line comparison decides. Cancelled invoices are not reusable.
        """
        marker = f"Mollie Payment ID: {payment_id}"
        candidates = frappe.get_all(
            "Sales Invoice",
            filters={
                "customer": customer,
                "docstatus": 1,
                "remarks": ["like", f"%{marker}%"],
            },
            fields=["name", "remarks"],
            order_by="creation asc",
        )
        for candidate in candidates:
            if marker in (candidate.remarks or "").splitlines():
                return candidate.name
        return None

    def _create_orphan_invoice(
        self,
        payment_id: str,
        customer: str,
        amount: float,
        payment_date: date,
        payment_description: Optional[str] = None,
        problems: Optional[List[str]] = None,
    ) -> Optional[str]:
        """Create a Sales Invoice for an orphaned payment.

        On a failure nothing stays behind, None is returned and the reason is added to ``problems`` (#5022).
        """
        try:
            from verenigingen.e_boekhouden.utils.invoice_helpers import ensure_fiscal_year_exists
            from verenigingen.utils.invoice_price_list import get_selling_price_list_for_currency

            settings = frappe.get_single("Verenigingen Settings")
            company = resolve_company()

            # Ensure fiscal year
            ensure_fiscal_year_exists(payment_date, company)

            # Get income account
            from verenigingen.utils.settings_utils import get_payments_settings

            payments_settings = get_payments_settings()
            income_account = payments_settings.dues_income_account if payments_settings else None
            if not income_account:
                income_account = frappe.get_cached_value("Company", company, "default_income_account")

            # Create invoice
            invoice = frappe.new_doc("Sales Invoice")
            invoice.customer = customer
            invoice.company = company
            # Pin the invoice to the company currency rather than inheriting the
            # global default (which need not match the company's receivable account
            # currency, e.g. an INR system default against a EUR company) -- the
            # mismatch otherwise fails Sales Invoice validation.
            invoice.currency = frappe.get_cached_value("Company", company, "default_currency")
            # #2810: pin a price list in that currency, else the site default (possibly
            # another currency) triggers a live rate fetch a webhook user is refused.
            invoice.selling_price_list = get_selling_price_list_for_currency(invoice.currency, customer)
            invoice.posting_date = payment_date
            invoice.due_date = payment_date
            invoice.is_membership_invoice = 1

            # Warning remarks
            desc = payment_description or "No description"
            invoice.remarks = (
                f"⚠️ ORPHANED PAYMENT - MANUAL REVIEW REQUIRED ⚠️\n\n"
                f"This invoice was auto-generated for a Mollie payment that could NOT be "
                f"matched to any member.\n\n"
                f"Mollie Payment ID: {payment_id}\n"
                f"Original Description: {desc}\n\n"
                f"ACTION NEEDED:\n"
                f"1. Identify the actual member who made this payment\n"
                f"2. Create a proper invoice for that member\n"
                f"3. Reallocate the Payment Entry to the correct invoice\n"
                f"4. Cancel this orphan invoice"
            )

            # Get or create dues item - find a valid item dynamically
            dues_item = getattr(settings, "default_membership_dues_item", None)
            if not dues_item or not frappe.db.exists("Item", dues_item):
                # Try to find an existing membership dues item
                dues_item = frappe.db.get_value(
                    "Item",
                    {"item_code": ["like", "%Membership Dues%"], "disabled": 0},
                    "item_code",
                )
                if not dues_item:
                    # Fallback: find any active sales item
                    dues_item = frappe.db.get_value(
                        "Item",
                        {"is_sales_item": 1, "disabled": 0},
                        "item_code",
                    )
                if not dues_item:
                    raise ValueError("No valid item found for orphan invoice")

            invoice.append(
                "items",
                {
                    "item_code": dues_item,
                    "qty": 1,
                    "rate": amount,
                    "income_account": income_account,
                    "description": f"Orphaned payment {payment_id} - requires manual review",
                },
            )

            # Security: System creates orphan invoice for unmatched payment during authenticated webhook - enables financial reconciliation
            invoice.flags.ignore_permissions = True
            insert_and_submit_atomically(invoice)

            return invoice.name

        except NON_RESUMABLE_DB_ERRORS:
            # #3013: a 1213/1205 has already discarded (1213) or half-applied (1205) the unit of work;
            # reporting it as a normal result lets the caller carry on and count work that is gone.
            raise
        except Exception as e:
            reraise_if_connection_lost(e)
            if problems is not None:
                problems.append(strip_html(str(e)))
            frappe.log_error(
                title="Orphan Invoice Creation Error",
                message=f"Failed to create orphan invoice for {payment_id}: {e}",
            )
            return None

    def _create_orphan_bank_transaction(
        self,
        payment: Any,
        customer: str,
    ) -> Optional[str]:
        """Create Bank Transaction for orphaned payment."""
        config = self._get_bank_account_config()
        if config.get("error"):
            return None

        from verenigingen.verenigingen_payments.utils.payment_data_extractor import (
            get_payment_data_extractor,
        )

        extractor = get_payment_data_extractor()
        payment_id = extractor.extract_payment_id(payment)

        return self.bt_creator.create_from_mollie_payment(
            payment=payment,
            bank_account=config["bank_account"],
            company=config["company"],
            additional_description="ORPHANED - requires member identification",
            party_type="Customer",
            party=customer,
        )

    def _create_orphan_payment_entry(
        self,
        payment_id: str,
        customer: str,
        invoice_name: str,
        amount: float,
        payment_date: date,
    ) -> Optional[str]:
        """Create Payment Entry for orphaned payment.

        Delegates to PaymentEntryCreationService so the orphan path shares one
        payment-entry contract with the rest of the app. The service also sets
        custom_remarks alongside the text, without which Payment Entry.validate()
        regenerates remarks from the amount and party - which is what used to discard
        the "requires manual review" banner this entry exists to carry.
        """
        # The writer guards too, not only its caller: the key hashes the party, so a different
        # party is not stopped by the unique index and would book the payment again (#2406).
        if refuse_staff_cancelled_forward_payment(payment_id, amount, "the orphan Payment Entry writer"):
            return None

        try:
            from verenigingen.verenigingen_payments.services.mollie_configuration_service import (
                get_mollie_config,
            )
            from verenigingen.verenigingen_payments.services.payment import payment_entry_service

            settings = frappe.get_single("Verenigingen Settings")

            payment_entry = payment_entry_service.create_payment_entry_from_invoice(
                invoice_name=invoice_name,
                amount=Decimal(str(amount)),
                posting_date=payment_date,
                reference_no=payment_id,
                reference_date=payment_date,
                mode_of_payment=getattr(settings, "mode_of_payment", None) or "Mollie",
                bank_account=get_mollie_config().get_clearing_account(),
                remarks=(
                    f"⚠️ ORPHANED PAYMENT - Mollie ID: {payment_id}\n"
                    f"This payment requires manual review to identify the member."
                ),
            )

            return payment_entry.name

        except NON_RESUMABLE_DB_ERRORS:
            # #3013: a 1213/1205 has already discarded (1213) or half-applied (1205) the unit of work;
            # reporting it as a normal result lets the caller carry on and count work that is gone.
            raise
        except Exception as e:
            frappe.log_error(
                title="Orphan PE Creation Error",
                message=f"Failed to create orphan PE for {payment_id}: {e}",
            )
            return None

    def process_bt_only_payment(
        self,
        payment_id: str,
        payment: Optional[Any] = None,
        member_name: Optional[str] = None,
    ) -> PaymentProcessingResult:
        """
        Process a payment in BT-only mode - creates Bank Transaction only, no Payment Entry.

        This handles payments that have a member but no matching invoice. It:
        1. Finds the member and their Customer record
        2. Creates Bank Transaction linked to that Customer
        3. Does NOT create Payment Entry or Sales Invoice

        Use this mode when you want to record the bank transaction for reconciliation
        but need to handle invoicing separately or manually.

        Args:
            payment_id: Mollie payment ID
            payment: Optional pre-fetched Mollie payment object
            member_name: Optional pre-resolved member name

        Returns:
            PaymentProcessingResult with processing outcome
        """
        result = PaymentProcessingResult(payment_id=payment_id)

        try:
            # Check if BT already exists (idempotency)
            # Mollie account, live rows only (#2620; see get_processing_status)
            existing = self._live_mollie_bank_transaction(payment_id)
            existing_bt = existing.name if existing else None
            if existing_bt:
                result.bank_transaction = existing_bt
                if not self._bank_transaction_is_submitted(payment_id, existing_bt):
                    result.status = "error"
                    result.error = (
                        f"Bank Transaction {existing_bt} is still a draft (submit refused or failed)"
                    )
                    return result
                result.status = "already_processed"
                result.skipped_reason = "Bank Transaction already exists"
                return result

            # Fetch payment from Mollie if not provided
            if not payment:
                payment = self.mollie_client.sdk_client.payments.get(payment_id)

            # Validate payment status
            if not is_payment_successful(payment):
                result.status = "skipped"
                result.skipped_reason = f"Payment status is '{payment.status}', not 'paid'"
                return result

            # Find member if not provided
            if not member_name:
                member_name = self.dues_processor.find_member_for_payment(payment)

            if member_name:
                result.member = member_name

            # Get Customer from member
            customer_name = None
            if member_name:
                customer_name = frappe.db.get_value("Member", member_name, "customer")
                if customer_name:
                    result.actions_taken.append(f"Found member's Customer: {customer_name}")

            # Get BT configuration
            config = self._get_bank_account_config()
            if config.get("error"):
                result.status = "error"
                result.error = f"Bank account config error: {config['error']}"
                return result

            # Create Bank Transaction (BT only mode - no PE)
            bt_name = self.bt_creator.create_from_mollie_payment(
                payment=payment,
                bank_account=config["bank_account"],
                company=config["company"],
                additional_description=f"BT-only mode (no matching invoice)",
                party_type="Customer" if customer_name else None,
                party=customer_name,
            )

            if bt_name:
                result.bank_transaction = bt_name
                result.status = "success"
                result.actions_taken.append(f"Created Bank Transaction: {bt_name}")
                result.actions_taken.append("PE skipped: bt_only mode (no matching invoice)")
            else:
                result.status = "error"
                result.error = "Failed to create Bank Transaction"

        except NON_RESUMABLE_DB_ERRORS:
            # #3013: a 1213/1205 has already discarded (1213) or half-applied (1205) the unit of work;
            # reporting it as a normal result lets the caller carry on and count work that is gone.
            raise
        except Exception as e:
            result.status = "error"
            result.error = str(e)
            frappe.log_error(
                title="Mollie BT-Only Payment Error",
                message=f"Error processing bt_only payment {payment_id}: {e}",
            )

        return result

    def _find_or_create_customer_from_mollie(
        self,
        mollie_customer_id: str,
        payment: Any,
        result: PaymentProcessingResult,
    ) -> Optional[str]:
        """
        Find existing Customer by Mollie customer ID or create a new one.

        Args:
            mollie_customer_id: Mollie customer ID
            payment: Mollie payment object (for additional data)
            result: Result object to update with actions

        Returns:
            Customer name if found/created, None otherwise
        """
        # Try to find existing Customer with this Mollie customer ID
        existing_customer = frappe.db.get_value(
            "Customer",
            {"custom_mollie_customer_id": mollie_customer_id},
            "name",
        )
        if existing_customer:
            result.actions_taken.append(f"Found existing Customer: {existing_customer}")
            return existing_customer

        # Try to get customer details from Mollie
        try:
            mollie_customer = self.mollie_client.sdk_client.customers.get(mollie_customer_id)
            customer_name = getattr(mollie_customer, "name", None)
            customer_email = getattr(mollie_customer, "email", None)

            if not customer_name:
                # Use email prefix or customer ID as fallback name
                if customer_email:
                    customer_name = customer_email.split("@")[0].replace(".", " ").title()
                else:
                    customer_name = f"Mollie Customer {mollie_customer_id}"

            # Create new Customer
            customer = frappe.new_doc("Customer")
            customer.customer_name = f"{customer_name} (Orphaned)"
            customer.customer_type = "Individual"
            customer.customer_group = resolve_non_group_customer_group()
            customer.territory = (
                frappe.db.get_single_value("Selling Settings", "territory") or "All Territories"
            )
            customer.custom_mollie_customer_id = mollie_customer_id

            # NB: the Customer DocType has no `email_ids` child table (email lives on a
            # linked Contact in ERPNext, not on the Customer doc). Appending to it raised
            # AttributeError, which the outer except swallowed -> every Mollie customer
            # that HAS an email (the common case) failed to be created and the orphaned
            # Bank Transaction was left unlinked. The email remains recoverable from
            # Mollie via custom_mollie_customer_id, so we do not attach it here.

            # Security: Orphan customer creation - authorization via webhook HMAC or @high_security_api
            # - Webhook path: authenticated via Mollie HMAC-SHA256 signature verification
            # - Admin batch path: authenticated via @high_security_api(OperationType.FINANCIAL)
            # Customer created with "(Orphaned)" suffix for easy identification during reconciliation.
            try:
                customer.insert(ignore_permissions=True)
                result.actions_taken.append(f"Created Customer: {customer.name} from Mollie data")
                return customer.name
            except frappe.exceptions.DuplicateEntryError:
                # Race condition: another process created this Customer concurrently
                existing_customer = frappe.db.get_value(
                    "Customer",
                    {"custom_mollie_customer_id": mollie_customer_id},
                    "name",
                )
                if existing_customer:
                    result.actions_taken.append(f"Found concurrently created Customer: {existing_customer}")
                    return existing_customer
                raise  # Re-raise if we still can't find it

        except NON_RESUMABLE_DB_ERRORS:
            # #3013: a 1213/1205 has already discarded (1213) or half-applied (1205) the unit of work;
            # reporting it as a normal result lets the caller carry on and count work that is gone.
            raise
        except Exception as e:
            frappe.log_error(
                title="Mollie Customer Creation Error",
                message=f"Could not fetch/create customer from Mollie {mollie_customer_id}: {e}",
            )
            result.actions_taken.append(f"Warning: Could not create Customer ({e})")
            return None

    def process_payments_batch(
        self,
        payment_ids: List[str],
        create_missing_invoice: bool = False,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Process multiple payments in batch.

        Args:
            payment_ids: List of Mollie payment IDs to process
            create_missing_invoice: If True, creates invoices if not found
            dry_run: If True, only check status without making changes

        Returns:
            Dict with batch processing results
        """
        batch_result = {
            "total_requested": len(payment_ids),
            "processed": 0,
            "skipped": 0,
            "errors": 0,
            "already_complete": 0,
            "results": [],
            "dry_run": dry_run,
            "timestamp": frappe.utils.now(),
        }

        for payment_id in payment_ids:
            if dry_run:
                # Just check status
                status = self.get_processing_status(payment_id)
                batch_result["results"].append(
                    {
                        "payment_id": payment_id,
                        "status": "dry_run",
                        "current_status": status.to_dict(),
                    }
                )
                continue

            result = self.process_payment(
                payment_id=payment_id,
                create_missing_invoice=create_missing_invoice,
            )

            batch_result["results"].append(result.to_dict())

            if result.status == "success":
                batch_result["processed"] += 1
            elif result.status == "already_processed":
                batch_result["already_complete"] += 1
            elif result.status == "skipped":
                batch_result["skipped"] += 1
            elif result.status == "error":
                batch_result["errors"] += 1

        return batch_result


# Singleton accessor
_orchestrator_instance = None


def get_payment_orchestrator() -> MolliePaymentOrchestrator:
    """Get singleton MolliePaymentOrchestrator instance."""
    global _orchestrator_instance
    if _orchestrator_instance is None:
        _orchestrator_instance = MolliePaymentOrchestrator()
    return _orchestrator_instance


def reset_payment_orchestrator(doc=None, method=None) -> None:
    """Reset the singleton orchestrator's cached bank-account configuration (#867).

    Wired via hooks/doc_events.py on "Mollie Settings" (mollie_settings.py's own
    on_update/clear_configuration_cache call this directly), "Bank Account" and
    "Verenigingen Settings" on_update -- the doctypes
    `get_mollie_bank_account_config()` reads through
    MollieConfigurationService.validate_all_mollie_accounts / get_clearing_account
    (Mollie Settings), the Bank Account lookup by clearing GL account, and
    `_get_default_company` (Verenigingen Settings).

    Does not construct the orchestrator if it does not exist yet -- there is
    nothing to clear, and building one here would run its (expensive) __init__.

    Signature matches Frappe's doc_events call convention: fn(doc, method=None).
    """
    if _orchestrator_instance is not None:
        _orchestrator_instance.clear_bank_config_cache()
