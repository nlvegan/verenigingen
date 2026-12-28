"""
SEPA Reconciliation API

This module provides comprehensive API endpoints for reconciling SEPA direct debit
batches with bank transaction data in the Verenigingen association management system.
It implements a phased approach to ensure accuracy and reliability in financial
reconciliation processes.

Key Features:
    - Bank transaction identification and matching
    - SEPA batch reconciliation with conservative and enhanced modes
    - Duplicate prevention and processing locks
    - Comprehensive validation and error handling
    - Performance monitoring and optimization
    - Audit logging for financial reconciliation

Architecture:
    Phase 1: Conservative Approach
        - Safe identification of SEPA transactions
        - Manual verification and approval workflow
        - Comprehensive validation before processing

    Phase 2: Enhanced Processing
        - Automated matching with configurable confidence levels
        - Bulk processing with rollback capabilities
        - Advanced reconciliation algorithms

Security Model:
    - SEPA-specific permission levels (READ, WRITE, ADMIN)
    - Operation-based authorization validation
    - Critical API security for financial operations
    - Comprehensive audit logging
    - Processing locks to prevent concurrent operations

Business Process:
    1. Identify potential SEPA transactions from bank data
    2. Match transactions with existing direct debit batches
    3. Validate mandate and amount compliance
    4. Create reconciliation entries with audit trail
    5. Handle exceptions and manual review cases

Compliance:
    - SEPA Direct Debit Core Scheme compliance
    - Financial audit trail requirements
    - Data protection (GDPR) compliance
    - Dutch banking reconciliation standards

Integration Points:
    - Bank Transaction import systems
    - Direct Debit Batch processing
    - Payment Entry creation and tracking
    - Financial reporting and analytics

Performance Considerations:
    - Batch processing for large transaction volumes
    - Database optimization with proper indexing
    - Processing locks to prevent resource conflicts
    - Background job processing for heavy operations

Author: Verenigingen Development Team
License: MIT
"""

import json
import re
from typing import Any, Dict, List, NamedTuple, Optional

import frappe
from frappe import _
from frappe.utils import add_days, flt, getdate
from frappe.utils.user import get_users_with_role

from verenigingen.api.sepa_duplicate_prevention import (
    ConcurrentOperationError,
    acquire_processing_lock,
    check_batch_processing_status,
    create_payment_entry_with_duplicate_check,
    release_processing_lock,
    validate_batch_mandates,
)
from verenigingen.utils.error_handling import handle_api_error, validate_required_fields
from verenigingen.utils.migration.migration_performance import BatchProcessor
from verenigingen.utils.performance_utils import performance_monitor
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.security.authorization import (
    SEPAAuthorizationManager,
    SEPAOperation,
    SEPAPermissionLevel,
    require_sepa_permission,
)
from verenigingen.utils.transaction_errors import (
    NON_RESUMABLE_DB_ERRORS,
    atomic_status_transition,
    insert_and_submit_atomically,
)
from verenigingen.verenigingen_payments.utils.bank_transaction_status import RECONCILED_OUTCOMES
from verenigingen.verenigingen_payments.utils.invoice_candidates import (
    InvoiceChoice,
    log_ambiguous_refusal,
    unambiguous_invoice,
)
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    COLLECTED_ROW_STATUSES,
    batch_is_submitted,
    row_left_out_of_file,
    row_returned_by_bank,
)
from verenigingen.verenigingen_payments.utils.sepa_file_rows import (
    DOUBTFUL,
    NOT_CHECKED,
    NOT_IN_FILE,
    check_rows_against_file,
    not_checked_message,
    why_not_booked,
)
from verenigingen.verenigingen_payments.utils.staff_text import mask_ibans_in_messages, staff_text

# ========================
# PHASE 1: CONSERVATIVE APPROACH
# ========================


@frappe.whitelist()
@handle_api_error
@standard_api(operation_type=OperationType.FINANCIAL)
@require_sepa_permission(SEPAPermissionLevel.READ, SEPAOperation.BATCH_VALIDATE)
def identify_sepa_transactions():
    """
    Identify bank transactions that are potentially from SEPA direct debit batches.

    This function implements the conservative approach (Phase 1) for SEPA transaction
    identification, focusing on safe detection with minimal false positives. It
    searches through recent bank transactions for SEPA-related indicators and
    attempts to match them with existing direct debit batches.

    Returns:
        dict: Identification results with the following structure:
            {
                'success': True,
                'potential_matches': [
                    {
                        'transaction_name': 'BT-2024-001',
                        'date': '2024-08-02',
                        'amount': 125.50,
                        'description': 'SEPA DD BATCH 2024-001',
                        'reference_number': 'REF123456',
                        'bank_account': 'NL91ABNA0417164300',
                        'matched_batches': [
                            {
                                'batch_name': 'DD-BATCH-2024-001',
                                'batch_date': '2024-08-02',
                                'total_amount': 125.50,
                                'confidence': 'High'
                            }
                        ],
                        'confidence_level': 'High',
                        'sepa_indicators': ['sepa', 'dd', 'batch']
                    }
                ],
                'unmatched_transactions': [...],
                'processing_summary': {
                    'total_reviewed': 45,
                    'potential_sepa': 12,
                    'high_confidence': 8,
                    'medium_confidence': 3,
                    'low_confidence': 1
                }
            }

    Raises:
        frappe.PermissionError: If user lacks SEPA batch validation permissions
        frappe.ValidationError: If transaction data is inconsistent

    Security:
        - Requires SEPA READ permission level
        - Validates BATCH_VALIDATE operation authorization
        - Uses standard API security framework
        - Comprehensive audit logging

    Business Logic:
        - Searches transactions from last 30 days
        - Filters for deposit (incoming) transactions only
        - Excludes already processed SEPA transactions
        - Uses keyword matching for SEPA identification
        - Attempts amount and date matching with batches

    Performance:
        - Optimized database queries with appropriate filters
        - Limited time range to prevent excessive processing
        - Efficient keyword matching algorithms
        - Result caching for repeated analysis

    Database Access:
        - Reads from: tabBank Transaction, tabDirect Debit Batch
        - Filters: Date range, transaction status, SEPA processing status
        - Indexes used: date, docstatus, custom_sepa_batch

    Keywords Detected:
        - sepa, dd, direct debit, incasso, lastschrift, batch
        - Additional localized terms for international compatibility
    """
    try:
        # Get unprocessed bank transactions from last 30 days
        unprocessed_transactions = frappe.get_all(
            "Bank Transaction",
            filters={
                "date": [">=", add_days(getdate(), -30)],
                "docstatus": ["!=", 2],
                "deposit": [">", 0],  # Only incoming transactions
            },
            fields=[
                "name",
                "date",
                "description",
                "deposit",
                "reference_number",
                "bank_account",
                "custom_sepa_batch",
            ],
        )
        free_again = _deposits_with_cancelled_payments(
            [txn.name for txn in unprocessed_transactions if txn.custom_sepa_batch]
        )
        unprocessed_transactions = [
            txn for txn in unprocessed_transactions if not txn.custom_sepa_batch or txn.name in free_again
        ]

        potential_sepa_matches = []

        for txn in unprocessed_transactions:
            # Look for SEPA-related keywords in description
            sepa_keywords = ["sepa", "dd", "direct debit", "incasso", "lastschrift", "batch"]
            description_lower = (txn.description or "").lower()

            if any(keyword in description_lower for keyword in sepa_keywords):
                # Try to find matching SEPA batch
                matching_batches = find_matching_sepa_batches(txn)

                if matching_batches:
                    potential_sepa_matches.append(
                        {
                            "bank_transaction": txn.name,
                            "transaction_amount": txn.deposit,
                            "description": txn.description,
                            "matching_batches": matching_batches,
                        }
                    )

        return {
            "success": True,
            "potential_matches": potential_sepa_matches,
            "total_found": len(potential_sepa_matches),
        }

    # #505: this catch-all sits below @handle_api_error; without this a 1205/1213
    # here is logged and returned as a plain failure dict one frame below the
    # decorator's own guard (#504). Re-raise unconditionally.
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(f"Error identifying SEPA transactions: {str(e)}")
        return {"success": False, "error": str(e)}


def get_invoices_booked_by_mark_as_processed(batch_name: str, invoices: List[str]) -> List[str]:
    """Invoices of this batch that "Mark as Processed" already paid (#2937).

    mark_batch_invoices_as_paid books each Payment Entry with reference_no = the batch name
    (reconciliation books its own with the bank transaction's reference number, so the two
    never collide), and nothing links such a Payment Entry to a Bank Transaction. A cancelled
    Payment Entry (e.g. a rolled-back batch, #3021) no longer counts.
    """
    if not invoices:
        return []
    marked_entries = frappe.get_all(
        "Payment Entry",
        filters={"reference_no": batch_name, "docstatus": 1, "payment_type": "Receive"},
        pluck="name",
    )
    if not marked_entries:
        return []
    return frappe.get_all(
        "Payment Entry Reference",
        filters={
            "parent": ["in", marked_entries],
            "parenttype": "Payment Entry",
            "reference_doctype": "Sales Invoice",
            "reference_name": ["in", invoices],
        },
        pluck="reference_name",
    )


def _batch_booked_by_mark_as_processed(batch_name: str) -> List[str]:
    invoices = frappe.get_all("Direct Debit Batch Invoice", filters={"parent": batch_name}, pluck="invoice")
    return get_invoices_booked_by_mark_as_processed(batch_name, invoices)


def find_matching_sepa_batches(bank_transaction):
    """Find SEPA Direct Debit Batches that might match this bank transaction"""

    # Search for batches within 7 days of transaction date
    date_range_start = add_days(bank_transaction.date, -7)
    date_range_end = add_days(bank_transaction.date, 3)

    potential_batches = frappe.get_all(
        "Direct Debit Batch",
        filters={
            "batch_date": ["between", [date_range_start, date_range_end]],
            "docstatus": 1,  # Submitted batches only
            # #3797: a shortfall batch keeps "Partially Collected" once submitted;
            # submitted_on says it was sent (filtered below).
            "status": ["in", ["Submitted", "Processed", "Partially Collected"]],
        },
        fields=["name", "batch_date", "total_amount", "status", "entry_count", "submitted_on"],
    )
    potential_batches = [b for b in potential_batches if batch_is_submitted(b)]

    matches = []
    for batch in potential_batches:
        # #2937: reconciliation refuses a batch Mark as Processed already booked, so do not
        # offer it (staff link that Bank Transaction by hand).
        if _batch_booked_by_mark_as_processed(batch.name):
            continue

        # Check for amount match (exact or close)
        amount_difference = abs(flt(bank_transaction.deposit) - flt(batch.total_amount))

        if amount_difference == 0:
            matches.append(
                {
                    "batch_name": batch.name,
                    "match_type": "exact_amount",
                    "confidence": "high",
                    "batch_amount": batch.total_amount,
                    "difference": 0,
                }
            )
        elif amount_difference <= flt(batch.total_amount) * 0.1:  # Within 10%
            matches.append(
                {
                    "batch_name": batch.name,
                    "match_type": "approximate_amount",
                    "confidence": "medium",
                    "batch_amount": batch.total_amount,
                    "difference": amount_difference,
                }
            )

    return matches


@critical_api(operation_type=OperationType.FINANCIAL)
@require_sepa_permission(SEPAPermissionLevel.PROCESS, SEPAOperation.BATCH_PROCESS)
@frappe.whitelist()
def process_sepa_transaction_conservative(bank_transaction_name: str, sepa_batch_name: str):
    """Process SEPA transaction with conservative approach and duplicate prevention"""

    from verenigingen.verenigingen_payments.services.batch_processing_service import (
        batch_processing_service,
    )

    # Acquire processing lock to prevent concurrent processing
    if not acquire_processing_lock("sepa_batch", sepa_batch_name):
        return {"success": False, "error": "Another process is currently working on this SEPA batch"}

    try:
        if not batch_processing_service.lock_for_bank_reconciliation(sepa_batch_name):
            return {
                "success": False,
                "error": _(
                    "Nothing was booked for batch {0}: its invoices were changed at this moment, by a colleague "
                    "or by the daily job. Match the deposit again."
                ).format(sepa_batch_name),
            }

        # #3074: a Rolled Back batch is never reconciled again (re-collect via a NEW batch)
        batch_processing_service.refuse_if_rolled_back(sepa_batch_name, _("reconciled"))

        # Check if batch has already been processed
        try:
            check_batch_processing_status(sepa_batch_name, bank_transaction_name)
        except frappe.ValidationError as e:
            # #4922: an answer, because the page shows nothing for a bare exception.
            bank_transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
            return {
                "success": False,
                "error": _why_deposit_is_taken(bank_transaction, sepa_batch_name) or str(e),
            }

        # Validate batch mandates before processing
        sepa_batch = frappe.get_doc("Direct Debit Batch", sepa_batch_name)
        sepa_batch.check_permission("read")
        batch_validation = validate_batch_mandates({"invoices": sepa_batch.invoices})

        if not batch_validation["valid"]:
            return {
                "success": False,
                "error": _(
                    "Nothing was booked for batch {0}, because these invoices have no active SEPA mandate for "
                    "membership dues: {1}. If the bank did collect them, use Mark as Processed, and link the "
                    "Bank Transaction to the Payment Entries by hand."
                ).format(
                    sepa_batch_name,
                    ", ".join(item["invoice"] for item in batch_validation["missing_mandates"]),
                ),
                "missing_mandates": batch_validation["missing_mandates"],
            }

        # Continue with original processing logic
        return _process_sepa_transaction_conservative_internal(bank_transaction_name, sepa_batch_name)

    finally:
        mask_ibans_in_messages()
        # Always release the lock
        release_processing_lock("sepa_batch", sepa_batch_name)


def _process_sepa_transaction_conservative_internal(bank_transaction_name, sepa_batch_name):
    """Conservative processing: Link transaction to batch but handle reconciliation carefully"""
    try:
        bank_transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
        sepa_batch = frappe.get_doc("Direct Debit Batch", sepa_batch_name)

        already_booked = _why_deposit_is_taken(bank_transaction, sepa_batch_name)
        if already_booked:
            return {"success": False, "error": already_booked}

        received_amount = flt(bank_transaction.deposit)
        expected_amount = flt(sepa_batch.total_amount)

        def save_full_reconciliation(reconciled_items):
            # #4369: runs INSIDE reconcile_full_sepa_batch, before its commit, so the Payment
            # Entries and the Bank Transaction that carries them persist together or not at all.
            # "Fully Reconciled" is a terminal pool outcome (#2082): written only here, i.e. when
            # the batch really reconciled. The same goes for the link to the batch: it takes the
            # deposit off the list of the page (#4922).
            bank_transaction.custom_sepa_batch = sepa_batch_name
            bank_transaction.custom_processing_status = "Fully Reconciled"
            _save_bank_transaction_with_payment_entries(
                bank_transaction, [d["payment_entry"] for d in reconciled_items]
            )

        if received_amount == expected_amount:
            # Full success - reconcile all items
            result = reconcile_full_sepa_batch(
                bank_transaction, sepa_batch, before_commit=save_full_reconciliation
            )
            if result.get("type") != "full_reconciliation" or not result.get("reconciled_count"):
                # #4922: every other answer booked nothing, also one that is not known here. The Bank
                # Transaction is not saved, so the deposit stays on the list.
                return {
                    "success": False,
                    "error": _why_nothing_was_booked(sepa_batch_name, result),
                    "processing_result": result,
                }

        else:
            # Nothing is booked, so nothing is written on the Bank Transaction: it stays on the list (#4922)
            handle = (
                handle_partial_sepa_batch if received_amount < expected_amount else handle_excess_sepa_payment
            )
            result = handle(bank_transaction, sepa_batch)
            return {
                "success": False,
                "error": _(
                    "Nothing was booked for batch {0}, because the amounts differ: the deposit is {1}, and the "
                    "batch is {2}. Task {3} for staff is on the tab Pending Review. The deposit stays on the list."
                ).format(
                    sepa_batch_name,
                    received_amount,
                    expected_amount,
                    result.get("review_task") or result.get("investigation_task"),
                ),
                "processing_result": result,
            }

        return {
            "success": True,
            "processing_result": result,
            "status": bank_transaction.custom_processing_status,
        }

    # #681: a 1213/1205 is not a per-item or status-dict outcome; see transaction_errors.py.
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(title="Error processing SEPA transaction", message=staff_text(e))
        return {"success": False, "error": staff_text(e)}


def _payments_that_name(names) -> list:
    """The submitted and cancelled Payment Entries that name one of these deposits as theirs (#4922).

    A deposit that was deleted by force can leave a payment behind, and the next deposit can get its name. A
    payment that was last changed before the deposit was made is not its booking. The time alone is not enough,
    because a clock can go back: a payment with the same reference, or one that can not be told apart by its
    reference (Mollie writes its own), still counts.
    """
    deposits = {
        row.name: row
        for row in frappe.get_all(
            "Bank Transaction", {"name": ["in", names or [""]]}, ["name", "creation", "reference_number"]
        )
    }
    if not deposits:
        return []  # an empty filter would find the payments that name no deposit
    payments = frappe.get_all(
        "Payment Entry",
        {"custom_bank_transaction": ["in", list(deposits)], "docstatus": ["in", [1, 2]]},
        [
            "name",
            "custom_bank_transaction",
            "docstatus",
            "modified",
            "reference_no",
            "custom_mollie_payment_id",
        ],
    )

    def is_of_an_older_deposit(payment):
        deposit = deposits[payment.custom_bank_transaction]
        return (
            payment.modified < deposit.creation
            and deposit.reference_number
            and payment.reference_no != deposit.reference_number
            and not payment.custom_mollie_payment_id
        )

    return [payment for payment in payments if not is_of_an_older_deposit(payment)]


def _deposits_with_cancelled_payments(names) -> set:
    """Of these deposits, the ones that were booked and whose payments staff all cancelled (#4922).

    Only read, not written on the deposit: without its status, the daily job would book it again by itself.
    """
    payments = _payments_that_name(names)
    linked = frappe.get_all("Bank Transaction Payments", {"parent": ["in", names or [""]]}, pluck="parent")
    return {p.custom_bank_transaction for p in payments} - {
        *linked,
        *(p.custom_bank_transaction for p in payments if p.docstatus == 1),
    }


def _why_deposit_is_taken(bank_transaction, batch_name) -> str | None:
    """For staff: with what this deposit was booked before, and what to do. None when it is free (#4922).

    The status alone does not say it: that stays "Fully Reconciled" after staff cancelled the payments.
    """
    booked = {row.payment_entry for row in bank_transaction.payment_entries}
    booked.update(p.name for p in _payments_that_name([bank_transaction.name]) if p.docstatus == 1)
    if booked:
        return _(
            "Nothing was booked for batch {0}: Bank Transaction {1} is already booked, with {2}. If that is "
            "right, there is nothing left to do. If it is wrong, cancel that first, and match the deposit again."
        ).format(batch_name, bank_transaction.name, ", ".join(sorted(booked)))

    status = bank_transaction.custom_processing_status
    if status in RECONCILED_OUTCOMES and not _deposits_with_cancelled_payments([bank_transaction.name]):
        return _(
            "Nothing was booked for batch {0}: Bank Transaction {1} has the status {2}, but no payment was found "
            "for it. Look up how it was booked, and link the Bank Transaction to that by hand."
        ).format(batch_name, bank_transaction.name, status)
    return None


def _why_nothing_was_booked(batch_name, result) -> str:
    """For staff: which invoice stopped the booking of a deposit, and what to do (#4922)."""
    if result.get("reason") in ("already_booked_by_mark_as_processed", "rows_not_in_file"):
        return result["error"]  # #2937, #4900: says it all

    kind = result.get("type")
    if kind == "full_reconciliation":
        return _("Nothing was booked: batch {0} has no invoice that the SEPA file asks the bank for.").format(
            batch_name
        )
    errors = result.get("validation_errors") or [
        {"invoice": result.get("failed_at"), "error": result.get("error") or _("the reason is not known.")}
    ]
    reasons = " ".join(staff_text(error["error"], error.get("invoice")) for error in errors)
    if kind in ("validation_failed", "atomic_failure"):
        advice = _(
            "Correct this, and match the deposit again. If an invoice was paid in another way meanwhile, "
            "there are two ways. Take that payment off the invoice (UnReconcile on its Payment Entry), and match "
            "the deposit again. Or use Mark as Processed for the other invoices, book the rest of the deposit "
            "by hand as a Payment Entry for the member, and link the Bank Transaction to these Payment Entries."
        )
    else:
        advice = _("Match the deposit again. If it fails again, look in the Error Log.")
    return _("Nothing was booked for batch {0}. {1} {2}").format(batch_name, reasons, advice)


def _save_bank_transaction_with_payment_entries(bank_transaction, payment_entry_names):
    """Save ``bank_transaction`` with the booked Payment Entries linked, as one unit (#3713).

    A refused save of a SUBMITTED Bank Transaction must also undo the status ERPNext's
    before_update_after_submit has already db_set, and the child rows linked here.
    """
    with atomic_status_transition("sepa_bt_link"):
        if payment_entry_names:
            _link_payment_entries_to_bank_transaction(bank_transaction, payment_entry_names)
        bank_transaction.save()


def _link_payment_entries_to_bank_transaction(bank_transaction, payment_entry_names) -> bool:
    """Append the booked Payment Entries to ``bank_transaction.payment_entries`` (#3713).

    ERPNext derives ``allocated_amount`` / ``unallocated_amount`` from that child table, so
    without the rows a reconciled deposit reads as wholly unallocated (#521 did this for the
    other writer). The row is added to the caller's in-memory document and persisted by the
    caller's ``save()``. When the entries (plus rows already on the document) total MORE
    than the deposit no row is written, as in #521: ``unallocated_amount`` would go negative.
    Returns whether the rows were appended.
    """
    from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
        allocate_submitted_payment_entries,
    )

    entries = [frappe.get_doc("Payment Entry", name) for name in payment_entry_names]
    new_names = {entry.name for entry in entries}
    booked = sum(flt(entry.received_amount) for entry in entries if entry.docstatus == 1)
    already = sum(
        flt(row.allocated_amount)
        for row in (bank_transaction.payment_entries or [])
        if row.payment_entry not in new_names
    )
    if flt(booked + already, 2) > flt(bank_transaction.deposit, 2):
        return False
    allocate_submitted_payment_entries(bank_transaction, entries)
    return True


def _validate_batch_reconciliation(batch_items: List[Dict], bank_transaction) -> List[Dict]:
    """
    Phase 1: Validate all batch items before any writes.

    This ensures all items can be reconciled before committing any changes.
    Returns list of validation errors (empty if all valid).
    """
    from erpnext.accounts.doctype.journal_entry.journal_entry import get_default_bank_cash_account

    validation_errors = []

    for item in batch_items:
        try:
            # Validate customer exists for member
            customer = frappe.db.get_value("Member", item.member, "customer")
            if not customer:
                validation_errors.append(
                    {
                        "invoice": item.invoice,
                        "error": f"No customer found for member {item.member}",
                    }
                )
                continue

            # Validate invoice exists and has required data
            invoice_data = frappe.db.get_value(
                "Sales Invoice",
                item.invoice,
                ["company", "debit_to", "status", "outstanding_amount"],
                as_dict=True,
            )
            if not invoice_data:
                validation_errors.append(
                    {
                        "invoice": item.invoice,
                        "error": f"Invoice {item.invoice} not found",
                    }
                )
                continue

            if invoice_data.status == "Cancelled":
                validation_errors.append(
                    {
                        "invoice": item.invoice,
                        "error": f"Invoice {item.invoice} is cancelled",
                    }
                )
                continue

            # Validate bank account exists for company
            bank_account_data = get_default_bank_cash_account(invoice_data.company, "Bank")
            if not bank_account_data or not bank_account_data.get("account"):
                validation_errors.append(
                    {
                        "invoice": item.invoice,
                        "error": f"No default bank account for company {invoice_data.company}",
                    }
                )
                continue

        except NON_RESUMABLE_DB_ERRORS:
            # #681: a lookup that deadlocked is not "this item is invalid".
            raise
        except Exception as e:
            validation_errors.append(
                {
                    "invoice": item.invoice,
                    "error": staff_text(e),
                }
            )

    return validation_errors


def _create_payment_entry_atomic(
    item: Dict,
    bank_transaction,
    sepa_batch,
    company: str,
    customer: str,
    receivable_account: str,
    bank_account: str,
) -> Dict:
    """
    Create a single payment entry within an atomic transaction.

    This function is called within a transaction context. On any error,
    the caller should rollback the entire batch.
    """
    payment_data = {
        "doctype": "Payment Entry",
        "payment_type": "Receive",
        "company": company,
        "party_type": "Customer",
        "party": customer,
        "posting_date": bank_transaction.date,
        "paid_amount": item.amount,
        "received_amount": item.amount,
        "paid_from": receivable_account,
        "paid_to": bank_account,
        "paid_from_account_currency": "EUR",
        "paid_to_account_currency": "EUR",
        "target_exchange_rate": 1,
        "source_exchange_rate": 1,
        "reference_no": bank_transaction.reference_number,
        "reference_date": bank_transaction.date,
        "mode_of_payment": "SEPA Direct Debit",
        "custom_bank_transaction": bank_transaction.name,
        "custom_sepa_batch": sepa_batch.name,
        "references": [
            {
                "reference_doctype": "Sales Invoice",
                "reference_name": item.invoice,
                "total_amount": item.amount,
                "outstanding_amount": item.amount,
                "allocated_amount": item.amount,
            }
        ],
    }

    payment_result = create_payment_entry_with_duplicate_check(item.invoice, item.amount, payment_data)

    return {
        "invoice": item.invoice,
        "amount": item.amount,
        "payment_entry": payment_result.get("payment_entry"),
        "status": "success",
    }


def _refuse_batch_booked_by_mark_as_processed(batch_name, batch_items, booked_invoices) -> Dict[str, Any]:
    message = _(
        "SEPA batch {0} was already booked with Mark as Processed ({1} of {2} invoices have a Payment "
        "Entry). It cannot be bank-reconciled automatically: link the Bank Transaction to the "
        "existing Payment Entries by hand."
    ).format(batch_name, len(booked_invoices), len(batch_items))
    errors = [{"invoice": invoice, "error": message} for invoice in booked_invoices]
    return {
        "type": "validation_failed",
        "reason": "already_booked_by_mark_as_processed",
        "total_items": len(batch_items),
        "reconciled_count": 0,
        "failed_count": len(errors),
        "error": message,
        "validation_errors": errors,
        "details": errors,
    }


def _refuse_batch_with_rows_not_in_file(sepa_batch, batch_items, verdicts) -> Dict[str, Any] | None:
    """The deposit equals the total of the batch, but the bank was not asked for every row (#4900).

    So it is not clear what the deposit paid, and nothing is booked.
    """
    errors = [
        {"invoice": item.invoice, "error": why_not_booked(sepa_batch.name, item.invoice, verdicts[item.name])}
        for item in batch_items
        if verdicts[item.name] in (NOT_IN_FILE, DOUBTFUL)
    ]
    if not errors:
        return None
    message = _(
        "Nothing was booked for batch {0}, because the deposit equals a total that has invoices the bank "
        "may not have been asked for. {1} Compare the deposit with the SEPA file. Then use Mark as Processed "
        "for the invoices in the file, and link the Bank Transaction to their Payment Entries by hand."
    ).format(sepa_batch.name, " ".join(error["error"] for error in errors))
    return {
        "type": "validation_failed",
        "reason": "rows_not_in_file",
        "total_items": len(batch_items),
        "reconciled_count": 0,
        "failed_count": len(errors),
        "error": message,
        "validation_errors": errors,
        "details": errors,
    }


def _refuse_when_not_stored(batch_items, reconciled_items, bank_transaction) -> None:
    """The last check before the commit reads the database, not what the steps before it answered (#4922).

    A deadlock undoes everything that was booked before it. Swallowed anywhere, it leaves half a booking.
    """
    from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import stored_allocations

    stored = stored_allocations(item["payment_entry"] for item in reconciled_items)
    for item in batch_items:
        if stored.get(item.invoice) != flt(item.amount, 2):
            raise frappe.ValidationError(
                _("The payment of invoice {0} was not stored, so everything was undone.").format(item.invoice)
            )
    total = flt(sum(stored.values()), 2)
    if total > flt(bank_transaction.deposit, 2):
        raise frappe.ValidationError(
            _("The invoices together are {0}, and the deposit is only {1}, so everything was undone.").format(
                total, flt(bank_transaction.deposit, 2)
            )
        )


def reconcile_full_sepa_batch(bank_transaction, sepa_batch, before_commit=None) -> Dict[str, Any]:
    """
    Reconcile all items in SEPA batch atomically with transaction boundaries.

    Implements a two-phase approach:
    - Phase 1: Validate all items (read-only) - fail fast if any validation errors
    - Phase 2: Create payment entries atomically with FOR UPDATE lock

    If any item fails during Phase 2, the entire batch is rolled back to
    prevent partial reconciliation state.

    Args:
        bank_transaction: Bank Transaction document
        sepa_batch: Direct Debit Batch document
        before_commit: optional callable taking the per-item results, run after every
            Payment Entry is booked and BEFORE the commit (#4369). The caller updates the
            Bank Transaction there, so a failure rolls the Payment Entries back with it.

    Returns:
        Dict with reconciliation result:
        - type: "full_reconciliation", "validation_failed", "atomic_failure", or "transaction_error"
        - details: List of per-item results
    """
    from erpnext.accounts.doctype.journal_entry.journal_entry import get_default_bank_cash_account

    from verenigingen.verenigingen_payments.services.batch_processing_service import (
        batch_processing_service,
    )

    # Get all batch items
    batch_items = frappe.get_all(
        "Direct Debit Batch Invoice",
        filters={"parent": sepa_batch.name},
        fields=["name", "invoice", "amount", "member", "member_name", "idx", "status", "result_code"],
    )
    # #2839: a row the generated file does not contain was never collected; the bank
    # transaction covers only the rows that were in the file.
    batch_items = [i for i in batch_items if not row_left_out_of_file(i.status, i.result_code)]

    if not batch_items:
        return {
            "type": "full_reconciliation",
            "total_items": 0,
            "reconciled_count": 0,
            "failed_count": 0,
            "details": [],
        }

    # =========================================================================
    # PHASE 1: Validate all items (read-only, no writes)
    # =========================================================================
    # #2937: refuse, before any write, a batch whose rows Mark as Processed already booked.
    # Phase 2 would only fail on the first row ("already fully paid") and roll back.
    booked = get_invoices_booked_by_mark_as_processed(sepa_batch.name, [i.invoice for i in batch_items])
    if booked:
        return _refuse_batch_booked_by_mark_as_processed(sepa_batch.name, batch_items, booked)

    verdicts = check_rows_against_file(sepa_batch, batch_items)
    refusal = _refuse_batch_with_rows_not_in_file(sepa_batch, batch_items, verdicts)
    if refusal:
        return refusal

    validation_errors = _validate_batch_reconciliation(batch_items, bank_transaction)

    if validation_errors:
        return {
            "type": "validation_failed",
            "total_items": len(batch_items),
            "reconciled_count": 0,
            "failed_count": len(validation_errors),
            "validation_errors": validation_errors,
            "details": validation_errors,
        }

    # =========================================================================
    # PHASE 2: Execute atomically with transaction boundaries
    # =========================================================================
    # Deliberately NO frappe.db.begin(). The live caller
    # (process_sepa_transaction_conservative) first calls acquire_processing_lock()
    # and check_batch_processing_status(), both of which are decorated
    # @high_security_api / @critical_api and write an audit row when they return -
    # so the transaction ALWAYS has pending writes here and START TRANSACTION
    # always raised ImplicitCommitError (measured: transaction_writes 0 -> 1 after
    # the first decorated helper). The FOR UPDATE below takes the batch lock inside
    # the ambient transaction and the existing commit()/rollback() release it, so
    # the atomicity this block wants is unchanged. Do NOT use a savepoint: releasing
    # one does not free the row lock.
    try:
        # Lock the batch row to prevent concurrent processing (FOR UPDATE)
        # This ensures only one process can reconcile this batch at a time
        frappe.db.sql(
            """
            SELECT name FROM `tabDirect Debit Batch`
            WHERE name = %s
            FOR UPDATE
            """,
            sepa_batch.name,
        )

        reconciled_items = []

        for item in batch_items:
            # Get required data (already validated in Phase 1)
            customer = frappe.db.get_value("Member", item.member, "customer")
            invoice_data = frappe.db.get_value(
                "Sales Invoice",
                item.invoice,
                ["company", "debit_to"],
                as_dict=True,
            )
            company = invoice_data.company
            receivable_account = invoice_data.debit_to
            bank_account_data = get_default_bank_cash_account(company, "Bank")
            bank_account = bank_account_data.get("account")

            try:
                result = _create_payment_entry_atomic(
                    item, bank_transaction, sepa_batch, company, customer, receivable_account, bank_account
                )
                reconciled_items.append(result)
                # #2798: the bank settled this row; record it like Mark as Processed does,
                # inside the same transaction as the Payment Entry (a rollback undoes both).
                batch_processing_service.record_collected_by_bank_reconciliation(
                    frappe.get_doc("Direct Debit Batch Invoice", item.name), result["payment_entry"]
                )

            except ConcurrentOperationError as e:
                # Concurrent operation - rollback and inform caller
                frappe.db.rollback()
                frappe.log_error(
                    title="SEPA Batch Reconciliation",
                    message=f"Concurrent operation during batch reconciliation: {staff_text(e)}",
                )
                return {
                    "type": "concurrent_operation",
                    "total_items": len(batch_items),
                    "reconciled_count": 0,
                    "failed_count": 1,
                    "failed_at": item.invoice,
                    "error": staff_text(e),
                    "details": reconciled_items,
                }

            except NON_RESUMABLE_DB_ERRORS:
                # #681: deliberately NO frappe.db.rollback() here. On a 1213 the server has
                # already rolled the whole transaction back (a further rollback can raise and
                # mask the real error, the #561 shape); on a 1205 it would discard a
                # transaction the caller owns. Propagate; the transaction owner decides.
                raise

            except Exception as e:
                # Any failure during atomic phase - rollback entire batch
                frappe.db.rollback()
                frappe.log_error(
                    title="SEPA Batch Reconciliation",
                    message=f"Atomic batch reconciliation failed at {item.invoice}: {staff_text(e)}",
                )
                return {
                    "type": "atomic_failure",
                    "total_items": len(batch_items),
                    "reconciled_count": 0,  # All rolled back
                    "failed_count": 1,
                    "failed_at": item.invoice,
                    "error": staff_text(e),
                    "completed_before_failure": reconciled_items,
                    "details": reconciled_items
                    + [
                        {
                            "invoice": item.invoice,
                            "amount": item.amount,
                            "status": "failed",
                            "error": staff_text(e),
                        }
                    ],
                }

        # #2798: batch status follows the rows just recorded (Processed when all collected).
        batch_processing_service.refresh_batch_status_from_rows(sepa_batch)

        # #4369: the Bank Transaction is updated before the commit, never after it.
        if before_commit:
            before_commit(reconciled_items)

        # #4900: in the same transaction, so it is never booked without the comment.
        not_checked = [item.invoice for item in batch_items if verdicts[item.name] == NOT_CHECKED]
        if not_checked:
            bank_transaction.add_comment("Comment", not_checked_message(sepa_batch.name, not_checked))

        _refuse_when_not_stored(batch_items, reconciled_items, bank_transaction)

        # All items processed successfully - commit the transaction
        frappe.db.commit()

        return {
            "type": "full_reconciliation",
            "total_items": len(batch_items),
            "reconciled_count": len(reconciled_items),
            "failed_count": 0,
            "details": reconciled_items,
        }

    except NON_RESUMABLE_DB_ERRORS:
        # #681: no rollback, same reasoning as the per-item handler above.
        raise
    except Exception as e:
        # Unexpected error - ensure rollback
        frappe.db.rollback()
        frappe.log_error(
            title="SEPA Batch Reconciliation",
            message=f"Transaction error during batch reconciliation: {staff_text(e)}",
        )
        return {
            "type": "transaction_error",
            "total_items": len(batch_items),
            "reconciled_count": 0,
            "failed_count": len(batch_items),
            "error": staff_text(e),
            "details": [],
        }


def _review_task(bank_transaction, sepa_batch, priority, description) -> str:
    """The open task for staff about this deposit and this batch, made once (#4922).

    Frappe shows a ToDo only to who made it, who it is assigned to, and who it is shared with, so it is
    shared with everyone who may process a batch.
    """
    names_deposit = re.compile(rf"Bank Transaction: {re.escape(bank_transaction.name)}(?![\w-])")
    open_tasks = frappe.get_all(
        "ToDo",
        {"reference_type": "Direct Debit Batch", "reference_name": sepa_batch.name, "status": "Open"},
        ["name", "description"],
    )
    for task in open_tasks:
        if names_deposit.search(task.description or ""):
            return task.name

    task = frappe.get_doc(
        {
            "doctype": "ToDo",
            "description": description,
            "priority": priority,
            "status": "Open",
            "reference_type": "Direct Debit Batch",
            "reference_name": sepa_batch.name,
            "assigned_by": frappe.session.user,
        }
    )
    task.insert()
    roles = [
        role
        for role, levels in SEPAAuthorizationManager.ROLE_PROFILE_PERMISSIONS.items()
        if SEPAPermissionLevel.PROCESS in levels
    ]
    for user in sorted({user for role in roles for user in get_users_with_role(role)}):
        frappe.share.add_docshare("ToDo", task.name, user, write=1, flags={"ignore_share_permission": True})
    return task.name


def handle_partial_sepa_batch(bank_transaction, sepa_batch):
    """Handle partial SEPA batch success - create manual review task"""

    received_amount = flt(bank_transaction.deposit)
    expected_amount = flt(sepa_batch.total_amount)
    failed_amount = expected_amount - received_amount

    task = _review_task(
        bank_transaction,
        sepa_batch,
        "High",
        f"""
SEPA Batch Partial Success - Manual Review Required

Batch: {sepa_batch.name}
Expected Amount: €{expected_amount:,.2f}
Received Amount: €{received_amount:,.2f}
Failed Amount: €{failed_amount:,.2f}

Bank Transaction: {bank_transaction.name}
Transaction Date: {bank_transaction.date}

Action Required:
1. Identify which member payments failed
2. Update invoice statuses accordingly
3. Process individual reconciliations
4. Follow up on failed payments
        """,
    )

    return {
        "type": "partial_success_review",
        "expected_amount": expected_amount,
        "received_amount": received_amount,
        "failed_amount": failed_amount,
        "review_task": task,
        "action": "Manual review task created",
    }


def handle_excess_sepa_payment(bank_transaction, sepa_batch):
    """Handle cases where more money was received than expected"""

    received_amount = flt(bank_transaction.deposit)
    expected_amount = flt(sepa_batch.total_amount)
    excess_amount = received_amount - expected_amount

    task = _review_task(
        bank_transaction,
        sepa_batch,
        "Medium",
        f"""
SEPA Batch Excess Payment - Investigation Required

Batch: {sepa_batch.name}
Expected Amount: €{expected_amount:,.2f}
Received Amount: €{received_amount:,.2f}
Excess Amount: €{excess_amount:,.2f}

Bank Transaction: {bank_transaction.name}
Transaction Date: {bank_transaction.date}

Possible Causes:
- Multiple batches combined by bank
- Additional payments included
- Currency conversion differences
- Bank processing fees refunded

Action Required: Investigate source of excess payment
        """,
    )

    return {
        "type": "excess_payment_investigation",
        "expected_amount": expected_amount,
        "received_amount": received_amount,
        "excess_amount": excess_amount,
        "investigation_task": task,
    }


# ========================
# PHASE 2: ENHANCED PROCESSING
# ========================


@critical_api(operation_type=OperationType.FINANCIAL)
@require_sepa_permission(SEPAPermissionLevel.PROCESS, SEPAOperation.BATCH_PROCESS)
@frappe.whitelist()
def process_sepa_return_file(file_content, file_type="csv"):
    """Process SEPA return file with failure details"""
    try:
        if file_type.lower() == "csv":
            return_items = parse_sepa_return_csv(file_content)
        elif file_type.lower() == "xml":
            return_items = parse_sepa_return_xml(file_content)
        else:
            return {"success": False, "error": "Unsupported file type"}

        processed_returns = []

        for return_item in return_items:
            result = process_individual_return(return_item)
            processed_returns.append(result)

        status_counts = {}
        for result in processed_returns:
            status = result.get("status")
            status_counts[status] = status_counts.get(status, 0) + 1
        # A "processed" row can still carry dunning_failed: the reversal stands but the
        # dues schedule was not dunned (#3347). Counted here so the file-level answer
        # cannot be a lying success; the per-row flag alone is easy to miss.
        dunning_failed = sum(1 for result in processed_returns if result.get("dunning_failed"))

        # Read by the dashboard (getErrorMessage -> "message") to show a PARTIAL result.
        # A "processed" row can equally carry row_update_failed (#4005): the reversal stands but
        # the batch row / mandate usage were not marked returned.
        row_update_failed = sum(1 for result in processed_returns if result.get("row_update_failed"))
        partial_messages = []
        if dunning_failed:
            from verenigingen.services.billing.sepa_return_dunning_service import dunning_failed_message

            partial_messages.append(dunning_failed_message(dunning_failed))
        if row_update_failed:
            partial_messages.append(
                _(
                    "{0} returns were reversed, but the batch row / mandate usage could not be "
                    "marked returned; see Error Log 'SEPA Return Batch Row Update Failed'"
                ).format(row_update_failed)
            )
        refused = [r["action"] for r in processed_returns if r.get("status") == "invalid_amount"]
        if refused:
            partial_messages.append(
                _(
                    "{0} returns were not processed because the amount could not be read: {1}. "
                    "Correct and upload only the refused lines, not the whole file again."
                ).format(len(refused), "; ".join(refused))
            )
        without_member = [r["action"] for r in processed_returns if r.get("status") == "missing_member"]
        if without_member:
            partial_messages.append(
                _(
                    "{0} returns were not processed because the row does not say which member it belongs "
                    "to: {1}. Correct and upload only the refused lines, not the whole file again."
                ).format(len(without_member), "; ".join(without_member))
            )
        partial = {"message": " ".join(partial_messages)} if partial_messages else {}

        return {
            **partial,
            # "success" means every return in this file was actually APPLIED -- not
            # merely that nothing threw, which is what it used to mean and is how #576
            # stayed invisible. Any row that is not "processed" is money the bank has
            # clawed back with nothing reversed, and needs a human: "error" threw,
            # "not_reversed" matched an invoice no direct debit settled, "ambiguous"
            # refused to choose between two, "invalid_amount" could not read the amount
            # (#4720), "missing_member" had no value in the member column (#4770), and
            # "not_found" could not identify the member at all.
            # Only "ambiguous" writes an Error Log row of its own (log_ambiguous_refusal);
            # "not_found" records nothing anywhere, which is exactly why it may not be
            # counted as a success. status_counts is what tells the operator
            # which of the six they are looking at.
            # A processed row whose dunning failed also needs a human (dunning_failed).
            "success": set(status_counts) <= {"processed"} and not dunning_failed and not row_update_failed,
            "dunning_failed": dunning_failed,
            "row_update_failed": row_update_failed,
            "processed_returns": processed_returns,
            "total_processed": len(processed_returns),
            "status_counts": status_counts,
        }

    except NON_RESUMABLE_DB_ERRORS:
        # process_individual_return's own guard only helps if this frame does not catch
        # the class again one frame above it -- the #481/#505 shape, where a correctly
        # placed guard could never fire. Let it reach the request boundary, which rolls
        # back (frappe/app.py) and answers non-200 instead of a lying success body.
        raise
    except Exception as e:
        # Keyword form for the same reason as process_individual_return's: positionally,
        # this message lands in the 140-char `method` column and the title is lost.
        frappe.log_error(
            title="SEPA Return File Processing Failed",
            message=f"SEPA return file ({file_type}) could not be processed: {e}\n\n{frappe.get_traceback()}",
        )
        return {"success": False, "error": str(e)}


def _read_return_amount(raw):
    """Read a return row's amount. Returns (amount, None), or (None, reason) when it is refused.

    A lone separator before three digits ('1,250', '1.250') is 1250 or 1.25, and a wrong guess
    can reverse the wrong payment, so SEPAInputValidator's two-decimals rule refuses it. With
    both separators present the last one is the decimal mark, so only the other is dropped.
    """
    import re

    from verenigingen.verenigingen_payments.utils.sepa_input_validation import SEPAInputValidator

    text = (raw or "").strip()
    if re.fullmatch(r"\d{1,3}(\.\d{3})+,\d{1,2}", text):
        text = text.replace(".", "")
    elif re.fullmatch(r"\d{1,3}(,\d{3})+\.\d{1,2}", text):
        text = text.replace(",", "")

    if "_" in text:  # Decimal() reads '25_00' as 2500
        return None, _("'{0}' is not an amount").format(text)

    result = SEPAInputValidator.validate_amount(text)
    if not result["valid"]:
        return None, f"'{text}': " + "; ".join(result["errors"])
    return flt(result["cleaned_amount"]), None


def _split_amount_reason(header, fields):
    """Why the value under Amount may be only part of an amount, or belong to another column; or None.

    An unquoted '42,50' is split into two fields and would be read as 42. Usually that leaves the
    row longer than the header, but not when a last column is omitted or is empty.

    A row of another length is only accepted when the surplus cells are empty and nothing after
    Amount starts like a number: after any split, decimals or the real amount stand there.

    Known gap: a decimal comma split in an EARLIER column puts another value under Amount.
    'M,2,50,1250.00,x' (Fee '2,50') is refused, because a decimal number follows a whole one. Not
    recognised: 'M,2,50,1250,x' and 'M,2,50,30.00,1250.00' (as long as the header), and
    'M,2,42,,x,' (longer, but nothing after the 42 starts like a number).
    """
    import re

    length_differs = _("the row has {0} fields, the header has {1}").format(len(fields), len(header))
    if any(value.strip() for value in fields[len(header) :]):
        return length_differs
    if any(value.strip() for name, value in zip(header, fields) if not name.strip()):
        return _("the row has a value in a column without a name")

    position = header.index("Amount")
    amount = "".join(fields[position : position + 1]).strip()
    date = r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4})"
    later = [value.strip() for value in fields[position + 1 :]]
    later = ["" if re.fullmatch(date, value) else value for value in later]

    if len(fields) != len(header):
        if any(re.match(r"\W*(EUR\W*)?\d", value, re.IGNORECASE) for value in later):
            return length_differs
        # A line cut off inside its amount ('1250.00' -> '12') also ends here.
        if len(fields) < len(header) and not later and not re.search(r"[.,]\d{2}$", amount):
            return length_differs

    decimals = r"\W*(\d{1,3}(\D|$)|\d{4,6}$|\d+[.,]\d)"
    if re.fullmatch(r"[+-]?\d+", amount) and re.match(decimals, "".join(later[:1])):
        return _("the amount may be split by a comma: '{0},{1}'").format(amount, later[0])
    return None


def _return_column_names(header):
    """The header's names as the user sees them: without case or surrounding spaces, quotes or a BOM."""
    return [name.strip(" \t\u00a0\ufeff\"'").casefold() for name in header]


def _refuse_repeated_return_columns(header):
    """Refuse the file when a column that parse_sepa_return_csv reads occurs twice (#4767).

    dict(zip()) keeps the last one, so the return could be booked on another member. Names that
    differ only in case or in surrounding spaces, quotes or a BOM look the same to the user and
    count as a repeat. Member_ID is read in any of those spellings (#4770), the other columns by
    their exact name only, so without that name nothing is read.
    """
    # Reason counts even next to Return_Reason: a row that omits its last columns falls back to it.
    # Reference is not read next to Member_ID, but two of them still make the file doubtful.
    read = ("Member_ID", "Reference", "Amount", "Return_Reason", "Reason")
    read += ("Return_Code", "Transaction_Date", "Mandate_Reference")
    names = _return_column_names(header)
    for column in read:
        positions = [str(i) for i, name in enumerate(names, start=1) if name == column.casefold()]
        if (column in header or column == "Member_ID") and len(positions) > 1:
            raise ValueError(
                _(
                    "The '{0}' column occurs more than once (columns {1}), so it is not certain which "
                    "value is right. No return was processed. Remove the extra column and upload the file again."
                ).format(column, ", ".join(positions))
            )


def _find_return_member_column(header):
    """Which column names the member, for the whole file: (name, position). Raises when unclear.

    Decided per file, because a row that fell back to Reference on its own could reverse the
    payment of another member (#4770). Reference is used only in a file without Member_ID. A name
    such as 'Member ID' is not taken for Member_ID, but it does show that Reference is not meant.
    """
    import re

    names = _return_column_names(header)
    if "member_id" in names:
        return "Member_ID", names.index("member_id")
    if "Reference" in header and not any(re.sub(r"[\W_]", "", name) == "memberid" for name in names):
        return "Reference", header.index("Reference")
    raise ValueError(
        _(
            "The 'Member_ID' column was not found, so it is not certain which member each return "
            "belongs to. No return was processed. Give the column with the member IDs the name "
            "Member_ID and upload the file again."
        )
    )


def parse_sepa_return_csv(csv_content):
    """Parse CSV return file

    A row whose amount cannot be read with certainty gets `amount` None plus `amount_error`
    and `line`; process_individual_return refuses it (#4720). A row without a value in the
    file's member column likewise gets `member_error` and `line` (#4770).
    """
    import csv
    import io

    returns = []
    csv_reader = csv.reader(io.StringIO(csv_content))
    header = next(csv_reader, [])
    if "Amount" not in header:
        raise ValueError(
            _("The 'Amount' column was not found. The file must be comma-separated, with a header line.")
        )
    _refuse_repeated_return_columns(header)
    member_column, member_position = _find_return_member_column(header)

    for fields in csv_reader:
        if not fields:
            continue
        row = dict(zip(header, fields))
        amount, amount_error = None, _split_amount_reason(header, fields)
        if not amount_error:
            amount, amount_error = _read_return_amount(row.get("Amount"))
        member_reference = "".join(fields[member_position : member_position + 1])
        errors = {"amount_error": amount_error} if amount_error else {}
        if not member_reference.strip():
            errors["member_error"] = _("'{0}' is empty or missing").format(member_column)
        returns.append(
            {
                "member_reference": member_reference,
                "amount": amount,
                "return_reason": row.get("Return_Reason", row.get("Reason", "")),
                "return_code": row.get("Return_Code", ""),
                "transaction_date": row.get("Transaction_Date", ""),
                "mandate_reference": row.get("Mandate_Reference", ""),
                **({**errors, "line": csv_reader.line_num} if errors else {}),
            }
        )

    return returns


def parse_sepa_return_xml(xml_content: str) -> List[Dict]:
    """
    Parse XML return file (SEPA pain.002 format) securely.

    Uses defusedxml for XXE protection and enforces size limits.
    Supports pain.002.001.03 and pain.002.001.10 formats.

    Args:
        xml_content: XML content as string

    Returns:
        List of return item dictionaries with keys:
        - end_to_end_id: Original end-to-end reference
        - status: Transaction status (RJCT, ACCP, etc.)
        - reason_code: SEPA reason code (MD01, AC04, etc.)
        - reason_description: Human-readable reason
        - amount: Original transaction amount
        - debtor_name: Debtor name from original transaction
        - mandate_id: SEPA mandate reference

    Raises:
        XMLSecurityError: If malicious XML detected
        ValueError: If XML is malformed
    """
    from verenigingen.utils.secure_xml import XMLSecurityError
    from verenigingen.verenigingen_payments.utils.sepa_return_parser import (
        parse_sepa_return_file,
    )

    try:
        return parse_sepa_return_file(xml_content)
    except XMLSecurityError as e:
        frappe.log_error(
            title="SEPA Return Processing", message=f"Security violation in SEPA return file: {e}"
        )
        raise
    except ValueError as e:
        frappe.log_error(title="SEPA Return Processing", message=f"Invalid SEPA return file: {e}")
        raise
    except Exception as e:
        frappe.log_error(title="SEPA Return Processing", message=f"Error parsing SEPA return file: {e}")
        raise ValueError(f"Failed to parse SEPA return file: {e}") from e


def process_individual_return(return_item):
    """Process a single returned payment"""
    if return_item.get("amount_error"):
        return {
            "member_reference": return_item.get("member_reference"),
            "status": "invalid_amount",
            "action": _("line {0}: {1}").format(return_item["line"], return_item["amount_error"]),
        }
    if return_item.get("member_error"):
        return {
            "member_reference": return_item.get("member_reference"),
            "status": "missing_member",
            "action": _("line {0}: {1}").format(return_item["line"], return_item["member_error"]),
        }

    try:
        # Find the member and related invoice
        member = None
        invoice = None

        # Try to find member by reference
        if return_item.get("member_reference"):
            member = frappe.db.get_value(
                "Member", {"member_id": return_item["member_reference"]}, ["name", "customer"]
            )

        # Which of the member's settled invoices this return claws back.
        #
        # This filtered on the amount, so it looked like the narrowest member of
        # #559's class -- but `db.get_value` returns ONE row, `ORDER BY creation
        # DESC LIMIT 1` emitted into the SQL, and two settled invoices of the same
        # grand_total for one customer is ordinary for recurring dues. The
        # consequence is worse than a misapplied payment: reverse_failed_sepa_payment
        # CANCELS the original Receive Payment Entry, so an arbitrary pick re-opens a
        # settled invoice and notifies the member about a payment that did not fail
        # (#567).
        #
        # `grand_total` is the discriminator here, not `outstanding_amount`: these
        # candidates are already settled, so their outstanding is 0 and carries no
        # information. `docstatus: 1` is new, and a never-issued invoice is not
        # something a return can reverse. #559's figure of 35 such rows does NOT
        # support this filter -- those are `Unpaid`/`Overdue`, which this filter can
        # never admit. The rows that matter here are `docstatus = 0 AND status =
        # 'Paid'`, of which veg11 holds **4**. (veg11 is a TEST instance; that count
        # shows the state occurs, and says nothing about any production population.)
        #
        # Since #4741 that filter is only the fallback: the bank returns what a batch row
        # asked, and for a partly paid invoice that is not the grand_total.
        choice = None
        debit = None
        if member:
            debit = find_returned_debit(member[1], return_item["amount"])
            choice = debit.choice
            if choice.candidates == 0 and not debit.already_returned:
                choice = unambiguous_invoice(
                    filters={
                        "customer": member[1],
                        "docstatus": 1,
                        "grand_total": return_item["amount"],
                        "status": ["in", ["Paid", "Partly Paid"]],
                        "name": ["not in", debit.debited_invoices],
                    },
                    amount=return_item["amount"],
                    amount_field="grand_total",
                    fields=["name", "outstanding_amount"],
                )
            invoice = choice.invoice

        if choice is not None and choice.is_ambiguous:
            # Reversing nothing leaves the return for a human to place, which is
            # recoverable. Reversing the wrong invoice takes money back off a member
            # who paid, and tells them their payment failed.
            judge = (
                f" Judge Payment Entry {', '.join(debit.possible_entries)}." if debit.possible_entries else ""
            )
            log_ambiguous_refusal(
                title="SEPA Return Ambiguous",
                refused=choice,
                detail=(
                    f"SEPA return of {return_item['amount']} for member {member[0]} "
                    f"matches {choice.candidates} debited invoice(s) without telling which "
                    f"payment came back; refusing to choose. Reverse it manually.{judge}"
                ),
            )
            return {
                "member_reference": return_item.get("member_reference"),
                "status": "ambiguous",
                "action": f"{choice.candidates} invoice(s) of this amount; manual reversal required.{judge}",
            }

        if invoice:
            invoice_name = invoice["name"]

            # Reverse the payment entry
            if debit.choice.invoice:
                # Only the entry that booked the returned row, not another debit of the invoice.
                reversed_payment_entry = debit.payment_entry and reverse_failed_sepa_payment(
                    invoice_name, return_item, debit.payment_entry
                )
            else:
                reversed_payment_entry = reverse_failed_sepa_payment(invoice_name, return_item)

            if not reversed_payment_entry:
                # The candidate filter above asks only {customer, docstatus, grand_total,
                # status}; nothing in it asks HOW the invoice was settled. But
                # reverse_failed_sepa_payment cancels ONLY a submitted Payment Entry whose
                # mode_of_payment is "SEPA Direct Debit", and returns None otherwise -- so a
                # dues invoice of the same amount paid by iDEAL, bank transfer or a Journal
                # Entry used to come back "Payment reversed and member notified" having
                # reversed nothing, with a failed-payment Comment and a High-priority ToDo
                # telling a member their payment failed when it had not (#576's own sentence
                # with a different status string, plus #567's consequence).
                #
                # Refusing is recoverable; the two writes below are not. So neither runs.
                frappe.log_error(
                    title="SEPA Return Not Reversed",
                    message=(
                        f"SEPA return for member reference {return_item.get('member_reference')} "
                        f"(amount {return_item.get('amount')}, return code "
                        f"{return_item.get('return_code')}) matched invoice {invoice_name}, which "
                        "has no submitted SEPA Direct Debit payment to cancel. Nothing was "
                        "reversed and the member was not notified; place this return by hand."
                    ),
                )
                return {
                    "member_reference": return_item.get("member_reference"),
                    "invoice": invoice_name,
                    "status": "not_reversed",
                    "action": "Matched invoice has no submitted SEPA Direct Debit payment to reverse",
                }

            # #4005: the batch row, the mandate usage and the batch status still say
            # "collected"; record the return on them. The reversal stands either way, but a
            # failure here cannot be retried by a repeat return (the PE is cancelled).
            from verenigingen.verenigingen_payments.services.batch_processing_service import (
                RETURN_RECORD_FAILED,
                batch_processing_service,
            )

            row_outcome = batch_processing_service.record_returned_collection(
                invoice_name, reversed_payment_entry, return_item
            )

            # Dunning (#3347): keyed on the cancelled Payment Entry, so a return is counted once.
            from verenigingen.services.billing.sepa_return_dunning_service import record_failed_collection

            dunning_outcome = record_failed_collection(
                invoice_name,
                reversed_payment_entry,
                return_item.get("return_reason") or "",
                return_item.get("return_code") or "",
            )

            # Create failed payment record
            create_failed_payment_record(member[0], invoice_name, return_item)

            # Notify member of failed payment
            notify_member_of_failed_payment(member[0], invoice_name, return_item)

            result = {
                "member_reference": return_item.get("member_reference"),
                "invoice": invoice_name,
                "status": "processed",
                "action": "Payment reversed and member notified",
            }
            if row_outcome == RETURN_RECORD_FAILED:
                result["row_update_failed"] = True
                result["action"] += (
                    "; batch row / mandate usage NOT marked returned, "
                    "see Error Log 'SEPA Return Batch Row Update Failed'"
                )
            if dunning_outcome == "failed":
                result["dunning_failed"] = True
                result["action"] += "; dunning FAILED, see Error Log 'SEPA Return Dunning Failed'"
            return result
        else:
            # Since #4741 this does write an Error Log row, unlike what the note at the file-level
            # "success" above still says (left alone there: #4768 rewrites that note).
            # An XML status report names no member, and it also lists the accepted transactions.
            if not return_item.get("is_accepted"):
                if "end_to_end_id" in return_item:
                    reference = f"EndToEndId {return_item['end_to_end_id']}"
                    code = return_item.get("reason_code")
                else:
                    reference = f"member reference {return_item.get('member_reference')}"
                    code = return_item.get("return_code")
                amount = "not given" if return_item.get("amount") is None else return_item["amount"]
                status = return_item.get("status")
                pending = status == "PDNG"
                frappe.log_error(
                    title="SEPA Return Not Matched",
                    message=(
                        f"SEPA {'transaction' if pending else 'return'} for {reference} (amount {amount}, "
                        f"{f'status {status}, ' if status else ''}return code {code}) "
                        "matches no collected direct debit"
                        + (
                            "; a debit of this amount was already marked returned"
                            if debit and debit.already_returned
                            else ""
                        )
                        + (
                            ". The bank has not decided yet; nothing to reverse."
                            if pending
                            else ". Nothing was reversed; place this return by hand."
                        )
                    ),
                )
            return {
                "member_reference": return_item.get("member_reference"),
                "status": "not_found",
                "action": "Could not identify member/invoice",
            }

    except NON_RESUMABLE_DB_ERRORS:
        # A 1213 has already discarded the whole transaction and a 1205 has left this
        # unit of work half-applied, so there is nothing here to record against and
        # nothing to carry on with -- the remaining rows of the file would be processed
        # against state the server has thrown away.
        #
        # NOT retried, and the two members need different reasons for that:
        #
        # * 1213 cannot be retried IN PLACE at all -- the transaction and every savepoint
        #   in it are gone, so there is no state to retry FROM (transaction_errors.py's
        #   docstring is the standing statement of this).
        # * 1205 leaves the transaction live and half-applied, so a retry is mechanically
        #   possible and still wrong, because this unit of work is not idempotent:
        #   create_failed_payment_record and notify_member_of_failed_payment each insert
        #   unconditionally, so a second pass duplicates the Comment and the follow-up
        #   ToDo; and once reverse_failed_sepa_payment has cancelled the Receive entry the
        #   invoice is no longer Paid, so the retry would not recognise it as this
        #   return's candidate and would report "not_found" over a reversal that happened.
        #
        # Re-running the whole file once the transaction is gone IS safe -- an already
        # reversed invoice is no longer a candidate -- so that is what the operator is
        # left to do, loudly.
        #
        # No frappe.db.rollback() here, deliberately (#504): the request boundary
        # already rolls back, and process_sepa_return_file -- the only caller -- has no
        # transaction of its own left to protect.
        raise
    except Exception as e:
        # Without this the failure was returned as DATA and written nowhere: the returned
        # direct debit stayed un-reversed, the member was never notified, and
        # process_sepa_return_file reported {"success": True} (#576). Keyword args, not
        # positional: log_error's signature is (title, message), and the positional form
        # puts the message in the 140-char `method` column and loses the title.
        frappe.log_error(
            title="SEPA Return Processing Failed",
            message=(
                f"SEPA return for member reference {return_item.get('member_reference')} "
                f"(amount {return_item.get('amount')}, return code "
                f"{return_item.get('return_code')}) was NOT reversed: {e}\n\n"
                f"{frappe.get_traceback()}"
            ),
        )
        return {"member_reference": return_item.get("member_reference"), "status": "error", "error": str(e)}


class ReturnedDebit(NamedTuple):
    """What the batch rows say about a returned amount."""

    choice: InvoiceChoice  # the invoice, none (0 candidates), or a refusal
    payment_entry: str | None  # the entry that booked the returned row; None: nothing booked yet
    debited_invoices: list  # every invoice of this customer that a SEPA file asked for
    already_returned: bool  # a debit of this amount is already marked returned
    possible_entries: tuple = ()  # on a refusal: the entries among which staff must judge


def find_returned_debit(customer, amount) -> ReturnedDebit:
    """Find the debit the bank returned among the rows it was asked to collect (#4741).

    A row that is not booked yet also counts: the bank can answer before staff mark the batch as paid,
    and the only BOOKED debit of the same amount would then be the wrong invoice. The same goes for a
    batch that was cancelled or rolled back after its file was made.
    """
    from verenigingen.verenigingen_payments.services.batch_processing_service import batch_processing_service

    rows = frappe.db.sql(
        """
        SELECT ddi.invoice, ddi.parent, ddi.amount, ddi.status, ddi.result_code
        FROM `tabDirect Debit Batch Invoice` ddi
        JOIN `tabDirect Debit Batch` ddb ON ddb.name = ddi.parent
        JOIN `tabSales Invoice` si ON si.name = ddi.invoice
        WHERE si.customer = %(customer)s
          AND (ddb.sepa_file_generated = 1 OR ddi.status IN %(collected)s)
        """,
        {"customer": customer, "collected": COLLECTED_ROW_STATUSES},
        as_dict=True,
    )
    rows = [r for r in rows if not row_left_out_of_file(r.status, r.result_code)]
    debited_invoices = sorted({r.invoice for r in rows})
    rows = [r for r in rows if flt(r.amount, 2) == flt(amount, 2)]
    open_rows = [r for r in rows if not row_returned_by_bank(r.status, r.result_code)]
    already_returned = len(open_rows) < len(rows)

    candidates = [{"name": name} for name in sorted({r.invoice for r in open_rows})]
    if len(candidates) != 1:
        return ReturnedDebit(
            InvoiceChoice(None, len(candidates), candidates), None, debited_invoices, already_returned
        )

    entries, certain = set(), True
    for row in open_rows:
        names, row_certain = batch_processing_service.payment_entries_that_collected(row)
        entries.update(names)
        certain = certain and row_certain
    if not certain or len(entries) > 1:
        return ReturnedDebit(
            InvoiceChoice(None, 1, candidates),
            None,
            debited_invoices,
            already_returned,
            tuple(sorted(entries)),
        )
    return ReturnedDebit(
        InvoiceChoice(candidates[0], 1, candidates),
        entries.pop() if entries else None,
        debited_invoices,
        already_returned,
    )


def reverse_failed_sepa_payment(invoice_name, return_item, payment_entry_name=None):
    """Reverse the Payment Entry for a returned/failed SEPA direct debit.

    A returned direct debit means the bank clawed the money back, so the
    receivable must be restored: the Sales Invoice has to go back to Unpaid/
    Overdue with outstanding == grand_total, and no stray on-account credit may
    be left on the customer.

    We achieve this by CANCELLING the original submitted "Receive" Payment
    Entry. Cancelling a PE automatically:
      - reverses its GL entries (the bank/receivable postings), and
      - unsets the allocation on the linked Sales Invoice, which restores
        outstanding_amount and flips the invoice status back to Unpaid/Overdue.

    Cancellation (rather than a forward on-account reversal) is the correct
    accounting model here: it leaves no unallocated credit dangling on the
    customer and keeps a clean audit trail (the cancelled PE stays visible with
    docstatus 2, and a comment records the return reason).

    `payment_entry_name` limits the reversal to that one entry.
    """

    # Find the payment entry to reverse
    payment_entries = frappe.get_all(
        "Payment Entry Reference",
        filters={"reference_name": invoice_name, "reference_doctype": "Sales Invoice"},
        fields=["parent"],
    )

    for pe_ref in payment_entries:
        if payment_entry_name and pe_ref.parent != payment_entry_name:
            continue
        payment_entry = frappe.get_doc("Payment Entry", pe_ref.parent)

        # Only reverse a submitted SEPA collection.
        if payment_entry.mode_of_payment == "SEPA Direct Debit" and payment_entry.docstatus == 1:
            # Cancelling the original Receive PE auto-restores the invoice to its
            # unpaid state (outstanding == grand_total) and removes the allocation,
            # leaving no orphaned on-account credit.
            payment_entry.cancel()

            # Record the return reason on the cancelled entry for the audit trail.
            payment_entry.add_comment(
                "Info",
                _("SEPA direct debit returned. Reason: {0}").format(
                    return_item.get("return_reason", "Unknown")
                ),
            )

            return payment_entry.name

    return None


def create_failed_payment_record(member_name, invoice_name, return_item):
    """Create a record of the failed payment for tracking"""

    failed_payment = frappe.get_doc(
        {
            "doctype": "Comment",  # Using Comment as a simple tracking method
            "comment_type": "Info",
            "reference_doctype": "Member",
            "reference_name": member_name,
            "content": f"""
SEPA Payment Failed
Invoice: {invoice_name}
Amount: €{return_item.get('amount', 0):,.2f}
Return Reason: {return_item.get('return_reason', 'Unknown')}
Return Code: {return_item.get('return_code', '')}
Date: {getdate()}

Action Required: Follow up with member for alternative payment method
        """,
        }
    )
    failed_payment.insert()

    return failed_payment.name


def notify_member_of_failed_payment(member_name, invoice_name, return_item):
    """Send notification to member about failed payment"""

    member = frappe.get_doc("Member", member_name)

    # Create email notification (simplified) - unused
    # email_content = """
    # Dear {member.first_name or member.full_name},

    # We were unable to process your membership payment via direct debit.

    # Invoice: {invoice_name}
    # Amount: €{return_item.get('amount', 0):,.2f}
    # Reason: {return_item.get('return_reason', 'Bank declined the payment')}

    # Please update your payment method or contact us to resolve this issue.

    # Best regards,
    # Membership Team
    # """

    # Create a task for follow-up rather than sending email directly
    # (Email sending would need proper template setup)
    task = frappe.get_doc(
        {
            "doctype": "ToDo",
            "description": f"Follow up with {member.full_name} - Failed SEPA payment {invoice_name}",
            "priority": "High",
            "status": "Open",
            "reference_type": "Member",
            "reference_name": member_name,
        }
    )
    task.insert()

    return task.name


@high_security_api(operation_type=OperationType.FINANCIAL)
@require_sepa_permission(SEPAPermissionLevel.VALIDATE, SEPAOperation.BATCH_VALIDATE)
@frappe.whitelist()
def correlate_return_transactions():
    """Look for return transactions and correlate with SEPA batches"""
    try:
        # Find recent outgoing transactions that might be returns
        recent_returns = frappe.get_all(
            "Bank Transaction",
            filters={
                "date": [">=", add_days(getdate(), -14)],
                "withdrawal": [">", 0],
                "custom_sepa_batch": ["is", "not set"],
            },
            fields=["name", "date", "description", "withdrawal", "reference_number"],
        )

        correlated_returns = []

        for return_txn in recent_returns:
            # Look for SEPA-related keywords
            description_lower = (return_txn.description or "").lower()
            sepa_keywords = ["return", "reject", "failed", "sepa", "dd", "direct debit"]

            if any(keyword in description_lower for keyword in sepa_keywords):
                # Try to find the original SEPA batch
                original_batch = find_original_sepa_batch_for_return(return_txn)

                if original_batch:
                    correlated_returns.append(
                        {
                            "return_transaction": return_txn.name,
                            "amount": return_txn.withdrawal,
                            "original_batch": original_batch["batch_name"],
                            "confidence": original_batch["confidence"],
                        }
                    )

        return {
            "success": True,
            "correlated_returns": correlated_returns,
            "total_found": len(correlated_returns),
        }

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(f"Error correlating return transactions: {str(e)}")
        return {"success": False, "error": str(e)}


def find_original_sepa_batch_for_return(return_transaction):
    """Find the original SEPA batch that this return transaction relates to"""

    # Look for SEPA batches in the 2 weeks before this return
    search_start = add_days(return_transaction.date, -14)
    search_end = add_days(return_transaction.date, -1)

    potential_batches = frappe.get_all(
        "Direct Debit Batch",
        filters={
            "batch_date": ["between", [search_start, search_end]],
            "docstatus": 1,
            # #1232: a submitted batch whose SEPA file generation was
            # deferred (Staff-submit path, see PR #1231) stays at
            # sepa_file_generated=0/status="Draft" and cannot have been
            # taken to a bank, so it must not be offered as a return's
            # origin. Filtering on this Check field -- not a status
            # allowlist -- is deliberate: the sibling
            # find_matching_sepa_batches() keeps only batches for which
            # sepa_constants.batch_is_submitted() holds (status Submitted or
            # Processed, or a shortfall batch with submitted_on set) for FORWARD matching
            # (which batch produced a successful deposit), but a return
            # correlates most plausibly to a batch that WAS sent and then
            # came back "Failed"/"Partially Failed" -- copying that allowlist
            # here would exclude exactly the batches a return is most likely
            # to name.
            #
            # sepa_file_generated is a proxy, not proof of transmission: this
            # app has no bank-submission API and no "sent" field at all --
            # "Submit to Bank" calls an unwhitelisted method and silently
            # no-ops (#1207) -- so nothing here can confirm a file actually
            # reached a bank, only that one was produced for a human to act
            # on. It is also not reliably implied by a post-Draft status:
            # mark_invoices_as_paid() (the live path that writes
            # Processed/Failed) checks only docstatus, not this field, so a
            # batch can reach a terminal status while sepa_file_generated
            # stays 0 (see #1242). This filter still excludes that batch
            # correctly, because it checks the field directly rather than
            # inferring it from status.
            "sepa_file_generated": 1,
        },
        fields=["name", "batch_date", "total_amount", "entry_count"],
    )

    # Look for amount matches within the batch items
    for batch in potential_batches:
        batch_items = frappe.get_all(
            "Direct Debit Batch Invoice",
            filters={"parent": batch.name},
            fields=["amount", "member", "invoice"],
        )

        # Check if any batch item amount matches the return amount
        for item in batch_items:
            if abs(flt(item.amount) - flt(return_transaction.withdrawal)) < 0.01:
                return {"batch_name": batch.name, "confidence": "high", "matching_item": item}

    return None


# ========================
# UTILITY FUNCTIONS
# ========================


@frappe.whitelist()
@handle_api_error
@performance_monitor()
@standard_api(operation_type=OperationType.FINANCIAL)
@require_sepa_permission(SEPAPermissionLevel.READ, SEPAOperation.BATCH_VALIDATE)
def get_sepa_reconciliation_dashboard():
    """Get dashboard data for SEPA reconciliation status"""
    try:
        # Recent SEPA batches
        recent_batches = frappe.get_all(
            "Direct Debit Batch",
            filters={"batch_date": [">=", add_days(getdate(), -30)], "docstatus": 1},
            fields=["name", "batch_date", "total_amount", "status", "entry_count"],
        )

        # Bank transactions with SEPA links
        linked_transactions = frappe.get_all(
            "Bank Transaction",
            filters={"custom_sepa_batch": ["is", "set"], "date": [">=", add_days(getdate(), -30)]},
            fields=["name", "date", "deposit", "custom_sepa_batch", "custom_processing_status"],
        )
        free_again = _deposits_with_cancelled_payments([row.name for row in linked_transactions])
        linked_transactions = [row for row in linked_transactions if row.name not in free_again]

        # Manual review tasks
        pending_reviews = frappe.get_all(
            "ToDo",
            filters={
                "reference_type": "Direct Debit Batch",
                "status": "Open",
                "creation": [">=", add_days(getdate(), -30)],
            },
            fields=["name", "description", "reference_name", "creation"],
        )

        return {
            "success": True,
            "recent_batches": recent_batches,
            "linked_transactions": linked_transactions,
            "pending_reviews": pending_reviews,
            "summary": {
                "total_batches": len(recent_batches),
                "total_linked_transactions": len(linked_transactions),
                "pending_reviews": len(pending_reviews),
            },
        }

    # #505: this catch-all sits below @handle_api_error; without this a 1205/1213
    # here is logged and returned as a plain failure dict one frame below the
    # decorator's own guard (#504). Re-raise unconditionally.
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        return {"success": False, "error": str(e)}


@critical_api(operation_type=OperationType.FINANCIAL)
@require_sepa_permission(SEPAPermissionLevel.PROCESS, SEPAOperation.BATCH_PROCESS)
@frappe.whitelist()
def manual_sepa_reconciliation(bank_transaction_name: str, batch_items_json: str):
    """Manually reconcile specific items from a SEPA batch"""
    at_invoice = None  # the one that an error is about (#4922)
    try:
        bank_transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
        bank_transaction.check_permission("write")
        batch_items = [item for item in json.loads(batch_items_json) if item.get("reconcile", False)]
        if not batch_items:
            return {"success": False, "error": _("Nothing was booked: no invoice was chosen.")}

        # #2760 (maintainer ruling): all-or-nothing across items. One savepoint around the
        # whole batch, so a later failure undoes the Payment Entries already booked for
        # earlier items; the except below then reports the failure. No commit may run inside.
        reconciled_items = []
        with atomic_status_transition("manual_sepa_recon"):
            for item in batch_items:
                at_invoice = item.get("invoice")
                # Create payment entry for this specific item
                result = create_manual_payment_entry(bank_transaction, item)
                reconciled_items.append(result)
            at_invoice = None

            # Update bank transaction status
            _link_payment_entries_to_bank_transaction(
                bank_transaction, [r["payment_entry"] for r in reconciled_items]
            )
            bank_transaction.custom_processing_status = "Manually Reconciled"
            bank_transaction.save()

        return {
            "success": True,
            "reconciled_items": reconciled_items,
            "total_reconciled": len(reconciled_items),
        }

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        error = staff_text(e, at_invoice)
        frappe.log_error(title="Error in manual SEPA reconciliation", message=error)
        return {"success": False, "error": error}


def create_manual_payment_entry(bank_transaction, batch_item):
    """Create payment entry for manually selected batch item"""

    # Get customer from member
    customer = frappe.db.get_value("Member", batch_item["member"], "customer")
    if not customer:
        frappe.throw(f"No customer found for member {batch_item['member']}")

    # Get company and accounts from the invoice
    invoice_data = frappe.db.get_value(
        "Sales Invoice",
        batch_item["invoice"],
        ["company", "debit_to"],
        as_dict=True,
    )
    if not invoice_data:
        frappe.throw(f"Invoice {batch_item['invoice']} not found")

    company = invoice_data.company
    receivable_account = invoice_data.debit_to

    # Get default bank account for the company
    from erpnext.accounts.doctype.journal_entry.journal_entry import (
        get_default_bank_cash_account,
    )

    bank_account_data = get_default_bank_cash_account(company, "Bank")
    bank_account = bank_account_data.get("account") if bank_account_data else None

    if not bank_account:
        frappe.throw(f"No default bank account configured for company {company}")

    payment_entry = frappe.get_doc(
        {
            "doctype": "Payment Entry",
            "payment_type": "Receive",
            "company": company,
            "party_type": "Customer",
            "party": customer,
            "posting_date": bank_transaction.date,
            "paid_amount": batch_item["amount"],
            "received_amount": batch_item["amount"],
            "paid_from": receivable_account,
            "paid_to": bank_account,
            "paid_from_account_currency": "EUR",
            "paid_to_account_currency": "EUR",
            "target_exchange_rate": 1,
            "source_exchange_rate": 1,
            "reference_no": bank_transaction.reference_number,
            "reference_date": bank_transaction.date,
            "mode_of_payment": "SEPA Direct Debit",
            "custom_bank_transaction": bank_transaction.name,
            "references": [
                {
                    "reference_doctype": "Sales Invoice",
                    "reference_name": batch_item["invoice"],
                    "total_amount": batch_item["amount"],
                    "outstanding_amount": batch_item["amount"],
                    "allocated_amount": batch_item["amount"],
                }
            ],
        }
    )

    # One unit (#2447): a failed submit must not leave a draft or a docstatus-1 row without GL
    # behind -- this endpoint swallows the exception and the request then commits.
    # reload() guards against #609 (whole-second creation/modified timestamp ->
    # TimestampMismatchError / CannotChangeConstantError on submit(), frappe#38219
    # precedent). Belt-and-braces alongside the doc_events["*"] on_change
    # normaliser -- see verenigingen/api/chapter_join.py's matching call for the
    # full rationale.
    insert_and_submit_atomically(payment_entry, reload_before_submit=True)

    return {
        "invoice": batch_item["invoice"],
        "amount": batch_item["amount"],
        "payment_entry": payment_entry.name,
        "status": "success",
    }
