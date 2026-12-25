"""
SEPA Rollback Manager with Compensation Transactions

Comprehensive rollback and recovery system for failed SEPA batch operations,
including compensation transactions, audit trails, and automated notifications.

Implements Week 3 Day 5 requirements from the SEPA billing improvements project.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

import frappe
from frappe import _
from frappe.utils import add_days, escape_html, flt, getdate, now, today

from verenigingen.services.communication.email_service import get_email_service
from verenigingen.utils.constants import Roles
from verenigingen.utils.error_handling import SEPAError, handle_api_error, log_error
from verenigingen.utils.performance_utils import performance_monitor
from verenigingen.utils.security.api_security_framework import OperationType, critical_api
from verenigingen.utils.security.client_ip import get_client_ip_or_none
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.utils.sepa_constants import (
    COLLECTED_ROW_STATUSES,
    row_left_out_of_file,
    row_returned_by_bank,
)
from verenigingen.verenigingen_payments.utils.shared.db_helpers import insert_audit_row


class RollbackReason(Enum):
    """Reasons for batch rollback"""

    BATCH_PROCESSING_FAILED = "batch_processing_failed"
    BANK_REJECTION = "bank_rejection"
    VALIDATION_ERRORS = "validation_errors"
    MANDATE_ISSUES = "mandate_issues"
    TECHNICAL_ERROR = "technical_error"
    BUSINESS_RULE_VIOLATION = "business_rule_violation"
    USER_REQUESTED = "user_requested"
    COMPLIANCE_ISSUE = "compliance_issue"


class RollbackScope(Enum):
    """Scope of rollback operation"""

    FULL_BATCH = "full_batch"
    PARTIAL_BATCH = "partial_batch"
    SINGLE_TRANSACTION = "single_transaction"
    RELATED_BATCHES = "related_batches"


class CompensationAction(Enum):
    """Types of compensation actions"""

    CREDIT_NOTE = "credit_note"
    INVOICE_CANCELLATION = "invoice_cancellation"
    ACCOUNT_ADJUSTMENT = "account_adjustment"
    MANUAL_CORRECTION = "manual_correction"


@dataclass
class RollbackOperation:
    """Rollback operation details"""

    operation_id: str
    batch_name: str
    reason: RollbackReason
    scope: RollbackScope
    initiated_by: str
    initiated_at: datetime
    affected_invoices: List[str]
    affected_members: List[str]
    total_amount: Decimal
    compensation_actions: List[CompensationAction] = field(default_factory=list)
    status: str = "pending"
    completed_at: Optional[datetime] = None
    error_log: List[str] = field(default_factory=list)
    # Records of this rollback that could not be written; staff read them in the result and the mail (#4791)
    missing_records: List[str] = field(default_factory=list)
    # Payment Entries that this rollback cancelled
    cancelled_payments: List[str] = field(default_factory=list)
    # The corrections that staff judge and book; the app books none of them (#4885)
    work_by_hand: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class CompensationTransaction:
    """Compensation transaction details"""

    transaction_id: str
    action_type: CompensationAction
    original_invoice: str
    original_amount: Decimal
    compensation_amount: Decimal
    reason: str
    status: str
    created_at: datetime
    document_references: List[str] = field(default_factory=list)


@dataclass
class AuditEntry:
    """Audit trail entry"""

    entry_id: str
    operation_id: str
    timestamp: datetime
    action: str
    details: Dict[str, Any]
    user: str
    system_info: Dict[str, Any]


class SEPARollbackManager:
    """
    Comprehensive SEPA batch rollback and recovery manager

    Features:
    - Full and partial batch rollbacks
    - A row for each correction that staff must judge and book by hand
    - Comprehensive audit trails
    - Automated notifications
    - Recovery workflow management
    - Financial reconciliation
    """

    def __init__(self):
        self.operation_cache = {}
        self.audit_entries = []
        # Table existence is guaranteed by
        # verenigingen.verenigingen_payments.utils.shared.sepa_ops_tables
        # .ensure_sepa_ops_tables(), called from after_install/after_migrate
        # (see #1510). Creating them here, mid-request, raised
        # ImplicitCommitError as soon as the caller had a pending write (e.g.
        # the batch just created by the caller of initiate_batch_rollback),
        # and that error was silently swallowed -- so on a fresh site the
        # table was never created.

    @performance_monitor(threshold_ms=10000)
    def initiate_batch_rollback(
        self,
        batch_name: str,
        reason: RollbackReason,
        scope: RollbackScope = RollbackScope.FULL_BATCH,
        affected_invoices: List[str] = None,
        metadata: Dict[str, Any] = None,
    ) -> Dict[str, Any]:
        """
        Initiate rollback operation for a SEPA batch

        Args:
            batch_name: Name of the batch to rollback
            reason: Reason for rollback
            scope: Scope of rollback operation
            affected_invoices: Specific invoices to rollback (for partial)
            metadata: Additional metadata

        Returns:
            Rollback operation result
        """
        try:
            # Generate operation ID
            operation_id = f"ROLLBACK_{batch_name}_{uuid.uuid4().hex[:8].upper()}"

            # Validate batch exists and get details
            batch_info = self._get_batch_info(batch_name)
            if not batch_info:
                return {
                    "success": False,
                    "error": f"Batch not found: {batch_name}",
                    "operation_id": operation_id,
                }

            # A row the SEPA file does not contain was never collected by this batch (#4741). Its invoice
            # may be collected in another batch, so no step of the rollback may touch it.
            batch_info["invoices"] = [
                inv for inv in batch_info["invoices"] if not row_left_out_of_file(inv.status, inv.result_code)
            ]
            if affected_invoices:
                in_file = {inv.invoice for inv in batch_info["invoices"]}
                # An invoice that is named twice needs its correction once.
                affected_invoices = [name for name in dict.fromkeys(affected_invoices) if name in in_file]

            # Determine affected invoices and members
            if scope == RollbackScope.FULL_BATCH:
                affected_invoices = [inv.invoice for inv in batch_info["invoices"]]
            elif scope == RollbackScope.PARTIAL_BATCH and not affected_invoices:
                return {
                    "success": False,
                    "error": "Affected invoices must be specified for partial rollback",
                    "operation_id": operation_id,
                }

            # Get affected members
            affected_members = list(
                set(
                    inv.member
                    for inv in batch_info["invoices"]
                    if inv.invoice in affected_invoices and inv.member
                )
            )

            # Calculate total amount
            total_amount = sum(
                Decimal(str(inv.amount)) for inv in batch_info["invoices"] if inv.invoice in affected_invoices
            )

            # Create rollback operation
            operation = RollbackOperation(
                operation_id=operation_id,
                batch_name=batch_name,
                reason=reason,
                scope=scope,
                initiated_by=frappe.session.user if frappe.session else "system",
                initiated_at=datetime.now(),
                affected_invoices=affected_invoices,
                affected_members=affected_members,
                total_amount=total_amount,
            )

            # Save operation to database
            self._save_rollback_operation(operation, metadata or {})

            # Create audit entry. The operation itself is stored, so a missing row does not stop the
            # rollback.
            self._keep_record(
                operation,
                _("audit row {0}").format("rollback_initiated"),
                lambda: self._create_audit_entry(
                    operation_id=operation_id,
                    action="rollback_initiated",
                    details={
                        "batch_name": batch_name,
                        "reason": reason.value,
                        "scope": scope.value,
                        "affected_invoices_count": len(affected_invoices),
                        "total_amount": float(total_amount),
                    },
                ),
            )

            # Execute rollback steps
            rollback_result = self._execute_rollback_steps(operation, batch_info)

            # Name the corrections that staff must judge
            if rollback_result["success"]:
                compensation_result = self._generate_compensation_transactions(operation, batch_info)
                rollback_result["compensation_result"] = compensation_result

            # Update operation status
            final_status = "completed" if rollback_result["success"] else "failed"
            self._keep_record(
                operation,
                _("status of rollback operation {0} (should be {1})").format(operation_id, final_status),
                lambda: self._update_operation_status(
                    operation_id, final_status, rollback_result.get("errors", [])
                ),
                attempts=2,
            )

            work = _work_for_reader(operation.work_by_hand)

            # Send notifications
            self._send_rollback_notifications(operation, rollback_result)

            return {
                "success": rollback_result["success"],
                "operation_id": operation_id,
                "batch_name": batch_name,
                "affected_invoices_count": len(affected_invoices),
                "total_amount": float(total_amount),
                "rollback_details": rollback_result,
                "missing_records": operation.missing_records,
                "work_by_hand": work,
                "message": ". ".join(
                    [
                        f"Rollback {'completed' if rollback_result['success'] else 'failed'} for batch {batch_name}",
                        *self._missing_records_remark(operation, rollback_result),
                        *self._work_by_hand_remark(work),
                    ]
                ),
            }

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            error_msg = f"Rollback initiation failed: {str(e)}"
            log_error(
                e,
                context={"batch_name": batch_name, "reason": reason.value, "scope": scope.value},
                module="sepa_rollback_manager",
            )

            return {
                "success": False,
                "error": error_msg,
                "operation_id": operation_id,
                "batch_name": batch_name,
            }

    def _keep_record(
        self, operation: RollbackOperation, record: str, write: Callable[[], Any], attempts: int = 1
    ) -> bool:
        """Write a record of the rollback; name it in ``missing_records`` when that fails (#4791).

        The steps are committed one by one, so an error here cannot undo them and must not make a finished
        rollback look failed.
        """
        for _attempt in range(attempts):
            try:
                write()
                return True
            except Exception as e:
                reraise_if_job_timeout(e)
                frappe.logger().error(f"Rollback {operation.operation_id}: {record} not written: {e}")
            try:
                frappe.db.rollback()  # so that the next commit does not store half of what failed
            except Exception as e:  # non-resumable-ok: the rollback has an outcome to report first
                reraise_if_job_timeout(e)
                frappe.logger().error(f"Rollback of the open transaction failed: {e}")
        operation.missing_records.append(record)
        return False

    @staticmethod
    def _missing_records_remark(operation: RollbackOperation, result: Dict[str, Any]) -> List[str]:
        """The one text about records that are missing; empty when there are none."""
        if not operation.missing_records:
            return []
        remark = _("These records of the rollback are missing or not up to date: {0}.").format(
            "; ".join(operation.missing_records)
        )
        if result["success"]:
            remark += " " + _("The rollback itself is done; do not run it again for this.")
        return [remark]

    @staticmethod
    def _work_by_hand_remark(work: List[Dict[str, Any]]) -> List[str]:
        """The one text about the corrections for staff; empty when there are none."""
        if not work:
            return []
        return ["\n- ".join([_work_by_hand_heading(), *(entry["text"] for entry in work)])]

    @staticmethod
    def _payments_in_books(invoice: str, batch_name: str, cancelled_now: List[str]) -> List[Dict[str, Any]]:
        """The Payment Entries on the invoice that are of this batch (``certain``) or can be.

        ``cancelled_now`` holds those this rollback cancelled: an entry of the bank matcher does not name
        the batch. When staff cancelled such an entry earlier, nothing tells which batch it was of.
        """
        rows = frappe.db.sql(
            """
            SELECT name, docstatus, amount, certain
            FROM (
                SELECT pe.name, pe.docstatus, SUM(per.allocated_amount) AS amount,
                    (pe.name IN %(now)s OR %(batch)s IN (pe.reference_no, pe.custom_sepa_batch)) IS TRUE AS certain,
                    (pe.docstatus = 2 AND pe.mode_of_payment = 'SEPA Direct Debit'
                        AND IFNULL(pe.custom_sepa_batch, '') = ''
                        AND NOT EXISTS (SELECT 1 FROM `tabDirect Debit Batch` b WHERE b.name = pe.reference_no)
                    ) IS TRUE AS possible
                FROM `tabPayment Entry` pe
                JOIN `tabPayment Entry Reference` per ON per.parent = pe.name
                WHERE per.reference_doctype = 'Sales Invoice'
                  AND per.reference_name = %(invoice)s
                  AND pe.docstatus IN (1, 2)
                GROUP BY pe.name
            ) entries
            WHERE certain OR possible
            ORDER BY name
            """,
            {"invoice": invoice, "batch": batch_name, "now": tuple(cancelled_now) or ("",)},
            as_dict=True,
        )
        return [
            {
                "name": row.name,
                "amount": float(row.amount),
                "cancelled": row.docstatus == 2,
                "certain": bool(row.certain),
            }
            for row in rows
        ]

    @staticmethod
    def _invoice_in_books(invoice: str) -> Dict[str, Any]:
        """What the books say about the invoice now; no open amount for one that is cancelled or gone."""
        state = frappe.db.get_value(
            "Sales Invoice",
            invoice,
            ["docstatus", "outstanding_amount", "rounded_total", "grand_total"],
            as_dict=True,
        )
        if not state or state.docstatus == 2:
            return {"invoice_state": "cancelled" if state else "gone", "outstanding": None}
        return {
            "invoice_state": "live",
            "outstanding": flt(state.outstanding_amount, 2),
            "invoice_total": flt(state.rounded_total or state.grand_total, 2),
            "credit_notes": [
                {
                    "name": row.name,
                    "amount": flt(-(row.rounded_total or row.grand_total), 2),
                    # A credit note keeps its own balance by default: the invoice then stays open for it.
                    "unused": max(flt(-row.outstanding_amount, 2), 0.0),
                }
                for row in frappe.get_all(
                    "Sales Invoice",
                    filters={"return_against": invoice, "is_return": 1, "docstatus": 1},
                    fields=["name", "rounded_total", "grand_total", "outstanding_amount"],
                    order_by="name asc",
                )
            ],
        }

    def _get_batch_info(self, batch_name: str) -> Optional[Dict[str, Any]]:
        """Get comprehensive batch information"""
        try:
            batch = frappe.get_doc("Direct Debit Batch", batch_name)
            return {
                "name": batch.name,
                "status": batch.status,
                "batch_date": batch.batch_date,
                "total_amount": batch.total_amount,
                "invoices": batch.invoices,
                "docstatus": batch.docstatus,
            }
        except NON_RESUMABLE_DB_ERRORS:
            raise  # not "Batch not found"
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.logger().error(f"Error fetching batch info for {batch_name}: {str(e)}")
            return None

    def _save_rollback_operation(self, operation: RollbackOperation, metadata: Dict[str, Any]):
        """Save rollback operation to database"""
        try:
            timestamp = now()
            user = frappe.session.user if frappe.session else "system"
            insert_audit_row(
                "tabSEPA_Rollback_Operation",
                {
                    "name": f"ROLLBACK_OP_{operation.operation_id}",
                    "creation": timestamp,
                    "modified": timestamp,
                    "modified_by": user,
                    "owner": user,
                    "operation_id": operation.operation_id,
                    "batch_name": operation.batch_name,
                    "reason": operation.reason.value,
                    "scope": operation.scope.value,
                    "initiated_by": operation.initiated_by,
                    "initiated_at": operation.initiated_at,
                    "affected_invoices": frappe.as_json(operation.affected_invoices),
                    "affected_members": frappe.as_json(operation.affected_members),
                    "total_amount": operation.total_amount,
                    "status": operation.status,
                    "metadata": frappe.as_json(metadata),
                },
            )

        except Exception as e:
            frappe.logger().error(f"Error saving rollback operation: {str(e)}")
            raise

    def _execute_rollback_steps(
        self, operation: RollbackOperation, batch_info: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Execute the actual rollback steps"""
        try:
            rollback_steps = []
            errors = []

            # Step 1: Update batch status. Ruling #3054: a rollback that does not cover every
            # invoice of the batch keeps the batch's status; only the affected rows are rolled back.
            batch_invoices = {inv.invoice for inv in batch_info["invoices"]}
            if batch_invoices.issubset(set(operation.affected_invoices)):
                step_result = self._rollback_batch_status(operation.batch_name)
            else:
                step_result = {"success": True, "message": "Partial rollback: batch status kept"}
            rollback_steps.append({"step": "batch_status_update", "result": step_result})
            if not step_result["success"]:
                errors.extend(step_result.get("errors", []))

            # Step 2: Handle invoice status updates
            step_result = self._rollback_invoice_statuses(operation.affected_invoices)
            rollback_steps.append({"step": "invoice_status_rollback", "result": step_result})
            if not step_result["success"]:
                errors.extend(step_result.get("errors", []))

            # Step 3: Reverse payment entries (if any were created)
            step_result = self._rollback_payment_entries(operation.affected_invoices, operation.batch_name)
            operation.cancelled_payments = step_result.get("cancelled_payments", [])
            rollback_steps.append({"step": "payment_entries_rollback", "result": step_result})
            if not step_result["success"]:
                errors.extend(step_result.get("errors", []))

            # Step 3b (#3021): rows whose Payment Entry could not be cancelled stay as they
            # are (a live PE still backs them). Placed before step 4 so its commit covers this.
            payment_failed = step_result.get("failed_invoices")
            if payment_failed is None and not step_result["success"]:
                payment_failed = list(operation.affected_invoices)  # step died before reporting
            step_result = self._rollback_batch_invoice_rows(operation, payment_failed or [])
            rollback_steps.append({"step": "batch_invoice_rows_rollback", "result": step_result})
            if not step_result["success"]:
                errors.extend(step_result.get("errors", []))

            # Step 4: Update membership payment statuses
            step_result = self._rollback_membership_statuses(operation.affected_members)
            rollback_steps.append({"step": "membership_status_rollback", "result": step_result})
            if not step_result["success"]:
                errors.extend(step_result.get("errors", []))

            # Step 5: Handle mandate usage tracking
            step_result = self._rollback_mandate_usage(operation.affected_invoices, batch_info)
            rollback_steps.append({"step": "mandate_usage_rollback", "result": step_result})
            if not step_result["success"]:
                errors.extend(step_result.get("errors", []))

            # Create comprehensive audit entry
            self._keep_record(
                operation,
                _("audit row {0}").format("rollback_steps_executed"),
                lambda: self._create_audit_entry(
                    operation_id=operation.operation_id,
                    action="rollback_steps_executed",
                    details={"steps": rollback_steps, "errors": errors, "success": len(errors) == 0},
                ),
            )

            return {"success": len(errors) == 0, "steps": rollback_steps, "errors": errors}

        except Exception as e:
            reraise_if_job_timeout(e)
            error_msg = f"Rollback execution failed: {str(e)}"
            frappe.logger().error(error_msg)
            return {"success": False, "steps": [], "errors": [error_msg]}

    def _rollback_batch_status(self, batch_name: str) -> Dict[str, Any]:
        """Rollback batch status"""
        try:
            # Update batch status to "Failed" or "Rolled Back"
            frappe.db.set_value(
                "Direct Debit Batch", batch_name, {"status": "Rolled Back", "modified": now()}
            )

            # Add comment to batch
            batch_doc = frappe.get_doc("Direct Debit Batch", batch_name)
            batch_doc.add_comment("Info", f"Batch rolled back at {now()} due to processing issues")

            frappe.db.commit()

            return {"success": True, "message": f"Batch {batch_name} status updated to 'Rolled Back'"}

        except Exception as e:
            reraise_if_job_timeout(e)
            return {"success": False, "errors": [f"Failed to update batch status: {str(e)}"]}

    def _rollback_batch_invoice_rows(
        self, operation: RollbackOperation, skip_invoices: List[str]
    ) -> Dict[str, Any]:
        """Reset the affected rows that were collected to Pending (#3021).

        The rollback cancels their Payment Entries, so they are un-collected and
        collectable again (a Pending row is what a freshly batched invoice has: no
        result_code/result_message, the bank has not answered). Rows that are already
        Pending/Failed are left alone, and so are rows of ``skip_invoices`` (Payment
        Entry cancel failed). No commit here: the membership step's commit covers it.
        """
        try:
            rows = frappe.get_all(
                "Direct Debit Batch Invoice",
                filters={
                    "parent": operation.batch_name,
                    "invoice": [
                        "in",
                        [i for i in operation.affected_invoices if i not in skip_invoices] or [""],
                    ],
                    "status": ["in", ["Successful", "Processed"]],
                },
                pluck="name",
            )
            for row_name in rows:
                # set_value, not save(): the batch is submitted and the row fields are not allow_on_submit
                frappe.db.set_value(
                    "Direct Debit Batch Invoice",
                    row_name,
                    {"status": "Pending", "result_code": None, "result_message": None},
                    update_modified=False,
                )
            return {"success": True, "processed_count": len(rows)}
        except Exception as e:
            reraise_if_job_timeout(e)
            return {"success": False, "errors": [f"Failed to update batch invoice rows: {str(e)}"]}

    def _rollback_invoice_statuses(self, invoice_names: List[str]) -> Dict[str, Any]:
        """Rollback invoice statuses to unpaid"""
        try:
            success_count = 0
            errors = []

            for invoice_name in invoice_names:
                try:
                    # Reset invoice status to unpaid
                    invoice_doc = frappe.get_doc("Sales Invoice", invoice_name)

                    # Only rollback if it was marked as paid
                    if invoice_doc.status in ["Paid", "Partly Paid"]:
                        frappe.db.set_value(
                            "Sales Invoice", invoice_name, {"status": "Unpaid", "modified": now()}
                        )

                        # Add comment
                        invoice_doc.add_comment(
                            "Info", f"Status rolled back to Unpaid due to SEPA batch rollback at {now()}"
                        )

                        success_count += 1

                except Exception as e:
                    reraise_if_job_timeout(e)
                    errors.append(f"Failed to rollback invoice {invoice_name}: {str(e)}")

            frappe.db.commit()

            return {"success": len(errors) == 0, "processed_count": success_count, "errors": errors}

        except Exception as e:
            reraise_if_job_timeout(e)
            return {"success": False, "errors": [f"Invoice status rollback failed: {str(e)}"]}

    def _rollback_payment_entries(self, invoice_names: List[str], batch_name: str) -> Dict[str, Any]:
        """Cancel the Payment Entries this batch collected for these invoices.

        Any other payment stays: cancelling it too would reopen an amount the member already paid, and
        the next batch would debit that (#4741).
        """
        try:
            cancelled_payments = []
            errors = []
            failed_invoices = []

            for invoice_name in invoice_names:
                try:
                    # The status step wrote "Unpaid" before it was known which payments stay.
                    frappe.get_doc("Sales Invoice", invoice_name).set_status(update=True)

                    for payment_entry in self._payment_entries_of_batch(invoice_name, batch_name):
                        # Cancel the payment entry
                        payment_doc = frappe.get_doc("Payment Entry", payment_entry)
                        payment_doc.add_comment("Info", f"Cancelled due to SEPA batch rollback at {now()}")
                        payment_doc.cancel()
                        cancelled_payments.append(payment_entry)

                except Exception as e:
                    reraise_if_job_timeout(e)
                    failed_invoices.append(invoice_name)
                    errors.append(f"Failed to rollback payments for invoice {invoice_name}: {str(e)}")

            return {
                "success": len(errors) == 0,
                "cancelled_payments": cancelled_payments,
                "failed_invoices": failed_invoices,
                "errors": errors,
            }

        except Exception as e:
            reraise_if_job_timeout(e)
            return {"success": False, "errors": [f"Payment entry rollback failed: {str(e)}"]}

    @staticmethod
    def _payment_entries_of_batch(invoice_name: str, batch_name: str) -> List[str]:
        """The Payment Entries with which this batch collected the invoice; refuses when that is unclear."""
        from verenigingen.verenigingen_payments.services.batch_processing_service import (
            batch_processing_service,
        )

        row = frappe.db.get_value(
            "Direct Debit Batch Invoice",
            {"parent": batch_name, "invoice": invoice_name},
            ["invoice", "parent", "amount", "status"],
            as_dict=True,
        )
        if not row:
            return []
        entries, certain = batch_processing_service.payment_entries_that_collected(row)
        if not certain:
            frappe.throw(
                _("Payment Entry {0} can belong to this batch or not; judge and cancel it by hand").format(
                    ", ".join(entries)
                )
            )
        return entries

    def _rollback_membership_statuses(self, member_names: List[str]) -> Dict[str, Any]:
        """Rollback membership payment statuses"""
        try:
            updated_memberships = []
            errors = []

            for member_name in member_names:
                try:
                    # Find active memberships for this member
                    memberships = frappe.get_all(
                        "Membership",
                        filters={"member": member_name, "status": "Active"},
                        fields=["name", "status"],
                    )

                    for membership in memberships:
                        # Note: payment_status field doesn't exist in Membership doctype
                        # Membership status itself indicates payment status
                        if membership.status == "Active":
                            updated_memberships.append(membership.name)

                except Exception as e:
                    reraise_if_job_timeout(e)
                    errors.append(f"Failed to rollback membership status for member {member_name}: {str(e)}")

            frappe.db.commit()

            return {"success": len(errors) == 0, "updated_memberships": updated_memberships, "errors": errors}

        except Exception as e:
            reraise_if_job_timeout(e)
            return {"success": False, "errors": [f"Membership status rollback failed: {str(e)}"]}

    def _rollback_mandate_usage(self, invoice_names: List[str], batch_info: Dict[str, Any]) -> Dict[str, Any]:
        """Roll back mandate usage tracking for the rolled-back invoices.

        Mandate usage is modelled as ``SEPA Mandate Usage`` rows in each
        mandate's ``usage_history`` child table, keyed by
        (reference_doctype, reference_name) = the collected invoice -- NOT as a
        scalar counter (the previous code's UPDATE against a non-existent
        ``usage_count`` column always failed, which falsely blocked the whole
        rollback since compensation generation is gated on rollback success).

        A rolled-back collection never effectively happened, so any usage row
        for an affected invoice that has not yet been collected
        (``Pending`` / ``Processing``) is marked ``Cancelled``. Leaving it live
        would (a) misreport mandate usage and (b) skew FRST/RCUR sequence-type
        determination for the mandate's next collection (which keys off prior
        ``Collected`` usage).

        Rows already in a terminal money state are deliberately left untouched:
        a ``Collected`` row represents a settled debit that staff unwind with a
        correction by hand (a credit note / refund), not by rewriting
        history; ``Failed`` / ``Returned`` / ``Cancelled`` are already terminal.
        """
        try:
            if not invoice_names:
                return {"success": True, "cancelled_usages": [], "affected_mandates": [], "errors": []}

            # Usage rows are keyed on the invoice (reference_name). Only the
            # not-yet-collected rows are reversible; everything else is terminal.
            usage_rows = frappe.get_all(
                "SEPA Mandate Usage",
                filters={
                    "reference_name": ["in", invoice_names],
                    "status": ["in", ["Pending", "Processing"]],
                },
                fields=["name", "parent", "reference_name", "status"],
            )

            cancelled_usages = []
            errors = []
            for row in usage_rows:
                try:
                    frappe.db.set_value(
                        "SEPA Mandate Usage",
                        row.name,
                        {"status": "Cancelled", "failure_reason": "SEPA batch rollback"},
                    )
                    cancelled_usages.append(row.name)
                except Exception as e:
                    reraise_if_job_timeout(e)
                    errors.append(
                        f"Failed to cancel mandate usage {row.name} "
                        f"(invoice {row.reference_name}): {str(e)}"
                    )

            # Affected mandates: the parents of the cancelled rows, falling back
            # to the batch's mandate references for visibility when no reversible
            # usage row existed (e.g. usage was never recorded for the batch).
            affected_mandates = sorted({row.parent for row in usage_rows})
            if not affected_mandates:
                affected_mandates = sorted(
                    {
                        invoice.mandate_reference
                        for invoice in batch_info["invoices"]
                        if invoice.invoice in invoice_names and invoice.mandate_reference
                    }
                )

            frappe.db.commit()

            return {
                "success": len(errors) == 0,
                "cancelled_usages": cancelled_usages,
                "affected_mandates": affected_mandates,
                "errors": errors,
            }

        except Exception as e:
            reraise_if_job_timeout(e)
            return {"success": False, "errors": [f"Mandate usage rollback failed: {str(e)}"]}

    def _generate_compensation_transactions(
        self, operation: RollbackOperation, batch_info: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Store and name the corrections that staff must judge; nothing is booked here (#4885)"""
        try:
            compensation_transactions = []
            errors = []

            # Determine appropriate compensation actions based on rollback reason
            compensation_actions = self._determine_compensation_actions(operation.reason)

            for invoice_name in operation.affected_invoices:
                # Find invoice details
                invoice_details = next(
                    (inv for inv in batch_info["invoices"] if inv.invoice == invoice_name), None
                )

                if not invoice_details:
                    errors.append(f"Invoice details not found for {invoice_name}")
                    continue

                for action in compensation_actions:
                    try:
                        compensation = self._create_compensation_transaction(
                            operation, action, invoice_details, operation.reason
                        )

                        if compensation:
                            compensation_transactions.append(compensation)
                        else:
                            errors.append(f"Failed to create compensation for {invoice_name}")

                    except Exception as e:
                        reraise_if_job_timeout(e)
                        errors.append(f"Failed to create compensation for {invoice_name}: {str(e)}")

            return {
                "success": len(errors) == 0,
                "compensation_transactions": compensation_transactions,
                "errors": errors,
            }

        except Exception as e:
            reraise_if_job_timeout(e)
            return {"success": False, "errors": [f"Compensation generation failed: {str(e)}"]}

    def _determine_compensation_actions(self, reason: RollbackReason) -> List[CompensationAction]:
        """Determine appropriate compensation actions based on rollback reason"""
        compensation_map = {
            RollbackReason.BATCH_PROCESSING_FAILED: [CompensationAction.MANUAL_CORRECTION],
            RollbackReason.BANK_REJECTION: [CompensationAction.CREDIT_NOTE],
            RollbackReason.VALIDATION_ERRORS: [CompensationAction.MANUAL_CORRECTION],
            RollbackReason.MANDATE_ISSUES: [CompensationAction.MANUAL_CORRECTION],
            RollbackReason.TECHNICAL_ERROR: [CompensationAction.ACCOUNT_ADJUSTMENT],
            RollbackReason.BUSINESS_RULE_VIOLATION: [CompensationAction.INVOICE_CANCELLATION],
            RollbackReason.USER_REQUESTED: [CompensationAction.MANUAL_CORRECTION],
            RollbackReason.COMPLIANCE_ISSUE: [CompensationAction.CREDIT_NOTE],
        }

        return compensation_map.get(reason, [CompensationAction.MANUAL_CORRECTION])

    def _create_compensation_transaction(
        self,
        operation: RollbackOperation,
        action: CompensationAction,
        invoice_details: Any,
        reason: RollbackReason,
    ) -> Optional[CompensationTransaction]:
        """Name one correction for staff; None when its row could not be stored.

        The app does not book it, so the row says ``requires_manual_action`` from the start.
        """
        operation_id = operation.operation_id
        transaction_id = f"COMP_{operation_id}_{uuid.uuid4().hex[:8].upper()}"

        compensation = CompensationTransaction(
            transaction_id=transaction_id,
            action_type=action,
            original_invoice=invoice_details.invoice,
            original_amount=Decimal(str(invoice_details.amount)),
            compensation_amount=Decimal(str(invoice_details.amount)),
            reason=f"Rollback compensation: {reason.value}",
            status="requires_manual_action",
            created_at=datetime.now(),
        )
        invoice = compensation.original_invoice

        work = {
            "correction": action.value,
            "batch": operation.batch_name,
            "invoice": invoice,
            "member": invoice_details.member,
            "member_name": invoice_details.member_name,
            "batch_amount": float(compensation.compensation_amount),
            "collection": _collection_of_row(invoice_details),
        }

        def read_books():
            payments = self._payments_in_books(invoice, operation.batch_name, operation.cancelled_payments)
            work.update(self._invoice_in_books(invoice), payments=payments)

        self._keep_record(
            operation, _("state of invoice {0} in the books").format(invoice), read_books, attempts=2
        )
        work["text"] = _work_in_words(work)
        operation.work_by_hand.append(work)

        # What the status call cannot find in the books later: the row of the batch goes back to Pending,
        # and a payment does not always name its batch.
        cancelled = operation.cancelled_payments
        if "payments" in work:
            on_invoice = {payment["name"] for payment in work["payments"]}
            cancelled = [name for name in cancelled if name in on_invoice]
        metadata = {"cancelled_payments": cancelled, "collection": work["collection"]}

        def store_row():
            # A commit that reports an error can have stored the row: never insert it twice.
            if frappe.db.sql(
                "SELECT name FROM `tabSEPA_Compensation_Transaction` WHERE transaction_id = %s",
                (transaction_id,),
            ):
                return
            timestamp = now()
            user = frappe.session.user if frappe.session else "system"
            insert_audit_row(
                "tabSEPA_Compensation_Transaction",
                {
                    "name": f"COMP_TXN_{transaction_id}",
                    "creation": timestamp,
                    "modified": timestamp,
                    "modified_by": user,
                    "owner": user,
                    "transaction_id": transaction_id,
                    "operation_id": operation_id,
                    "action_type": action.value,
                    "original_invoice": invoice,
                    "original_amount": compensation.original_amount,
                    "compensation_amount": compensation.compensation_amount,
                    "reason": compensation.reason,
                    "status": compensation.status,
                    "created_at": compensation.created_at,
                    "metadata": frappe.as_json(metadata),
                },
            )

        if not self._keep_record(
            operation, _("compensation row of invoice {0}").format(invoice), store_row, attempts=2
        ):
            return None
        return compensation

    def _create_audit_entry(self, operation_id: str, action: str, details: Dict[str, Any]):
        """Create audit trail entry; raises, see _keep_record"""
        entry_id = f"AUDIT_{operation_id}_{uuid.uuid4().hex[:8].upper()}"

        # get_client_ip_or_none is safe outside an HTTP request (background
        # jobs, scheduled tasks, tests), so the audit INSERT below is never
        # swallowed there, and it resolves the real client behind the proxy.
        ip_address = get_client_ip_or_none()

        timestamp = now()
        insert_audit_row(
            "tabSEPA_Rollback_Audit",
            {
                "name": f"AUDIT_{entry_id}",
                "creation": timestamp,
                "modified": timestamp,
                "entry_id": entry_id,
                "operation_id": operation_id,
                "timestamp": timestamp,
                "action": action,
                "details": frappe.as_json(details),
                "user": frappe.session.user if frappe.session else "system",
                "system_info": frappe.as_json(
                    {
                        "site": frappe.local.site if frappe.local else "unknown",
                        "ip_address": ip_address,
                    }
                ),
            },
        )

    def _update_operation_status(self, operation_id: str, status: str, errors: List[str] = None):
        """Update rollback operation status; raises, see _keep_record"""
        frappe.db.sql(
            """
            UPDATE `tabSEPA_Rollback_Operation`
            SET status = %s, completed_at = %s, error_log = %s, modified = %s
            WHERE operation_id = %s
        """,
            (
                status,
                now() if status in ["completed", "failed"] else None,
                frappe.as_json(errors or []),
                now(),
                operation_id,
            ),
        )

        frappe.db.commit()

    def _send_rollback_notifications(self, operation: RollbackOperation, result: Dict[str, Any]):
        """Send notifications about rollback operation"""
        try:
            # Get notification recipients
            recipients = self._get_notification_recipients(operation.reason)

            if not recipients:
                return

            # Prepare notification content
            state = "Completed" if result["success"] else "Failed"
            remark = self._missing_records_remark(operation, result)
            notes = ["records missing"] if remark else []
            if operation.work_by_hand:
                notes.append("corrections by hand")
            if notes:
                state += f" ({', '.join(notes)})"
            work = ""
            if operation.work_by_hand:
                # The invoice and the kind only: the full lines are in the result and the status call.
                lines = "".join(
                    f"<li>{escape_html(_kind_in_words(entry))}</li>" for entry in operation.work_by_hand
                )
                closing = _("The amounts are on the invoice, and the treasurer can book the correction.")
                work = f"<p>{escape_html(_work_by_hand_heading())}</p><ul>{lines}</ul><p>{closing}</p>"
            subject = f"SEPA Batch Rollback {state}: {operation.batch_name}"

            message = f"""
            SEPA Batch Rollback Operation

            Operation ID: {operation.operation_id}
            Batch: {operation.batch_name}
            Reason: {operation.reason.value}
            Scope: {operation.scope.value}
            Status: {state}

            Affected Invoices: {len(operation.affected_invoices)}
            Total Amount: €{operation.total_amount:,.2f}

            Initiated by: {operation.initiated_by}
            Initiated at: {operation.initiated_at}

            {'Rollback completed.' if result['success'] else f"Rollback failed with errors: {'; '.join(result.get('errors', []))}"}
            {' '.join(remark)}
            {work}

            Please review the rollback operation and take any necessary follow-up actions.
            """

            # Send notifications
            email_service = get_email_service()
            for recipient in recipients:
                try:
                    email_service.send_simple_email(
                        recipients=[recipient],
                        subject=subject,
                        message=message,
                        reference_doctype="Direct Debit Batch",
                        reference_name=operation.batch_name,
                        notification_key="sepa_batch_error",
                    )
                except NON_RESUMABLE_DB_ERRORS:
                    # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
                    raise
                except Exception as e:
                    reraise_if_job_timeout(e)
                    frappe.logger().warning(f"Failed to send notification to {recipient}: {str(e)}")

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.logger().error(f"Error sending rollback notifications: {str(e)}")

    def _get_notification_recipients(self, reason: RollbackReason) -> List[str]:
        """Get notification recipients based on rollback reason.

        The ``sepa_batch_error`` key's own recipients (Verenigingen Email Configuration) come
        first, then the admin roles; Administrator is never a recipient and an empty result is
        written to the Error Log once a day (#2036). The sends below use the same key.
        """
        try:
            from verenigingen.verenigingen_payments.api.sepa_batch_notifications import (
                get_financial_admin_emails,
            )

            return get_financial_admin_emails("sepa_batch_error")
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.log_error(
                title="SEPA rollback notification recipients",
                message=f"Error getting notification recipients: {e}\n{frappe.get_traceback(with_context=False)}",
            )
            return []

    def get_rollback_status(self, operation_id: str) -> Dict[str, Any]:
        """Get status of rollback operation"""
        try:
            # SEPA_Rollback_Operation is a raw SQL tracking table (created by
            # sepa_ops_tables.ensure_sepa_ops_tables()), NOT a registered
            # DocType. frappe.db.get_value
            # would run meta-driven field validation and raise
            # "DocType SEPA_Rollback_Operation not found" as soon as a row matches,
            # so read it with raw parameterized SQL like the rest of this manager.
            operation_rows = frappe.db.sql(
                """
                SELECT operation_id, batch_name, reason, scope, initiated_by,
                       initiated_at, affected_invoices, affected_members,
                       total_amount, status, completed_at, error_log
                FROM `tabSEPA_Rollback_Operation`
                WHERE operation_id = %s
            """,
                (operation_id,),
                as_dict=True,
            )

            if not operation_rows:
                return {"success": False, "error": f"Rollback operation not found: {operation_id}"}

            operation_data = operation_rows[0]

            # Get compensation transactions
            compensation_transactions = frappe.db.sql(
                """
                SELECT transaction_id, action_type, original_invoice, compensation_amount, status,
                       created_at, metadata
                FROM `tabSEPA_Compensation_Transaction`
                WHERE operation_id = %s
                ORDER BY created_at DESC
            """,
                (operation_id,),
                as_dict=True,
            )

            # Get audit trail
            audit_entries = frappe.db.sql(
                """
                SELECT entry_id, timestamp, action, details, user
                FROM `tabSEPA_Rollback_Audit`
                WHERE operation_id = %s
                ORDER BY timestamp DESC
            """,
                (operation_id,),
                as_dict=True,
            )

            work = _work_for_reader(self._work_of_operation(operation_data, compensation_transactions))
            message = f"Rollback {operation_data.status} for batch {operation_data.batch_name}"
            if work:
                message += ". " + _("Corrections that staff must judge by hand: {0}").format(len(work))
            return {
                "success": True,
                "message": ". ".join([message, *self._work_by_hand_remark(work)]),
                "work_by_hand": work,
                "operation": {
                    "operation_id": operation_data.operation_id,
                    "batch_name": operation_data.batch_name,
                    "reason": operation_data.reason,
                    "scope": operation_data.scope,
                    "initiated_by": operation_data.initiated_by,
                    "initiated_at": str(operation_data.initiated_at),
                    "affected_invoices": frappe.parse_json(operation_data.affected_invoices),
                    "affected_members": frappe.parse_json(operation_data.affected_members),
                    "total_amount": float(operation_data.total_amount),
                    "status": operation_data.status,
                    "completed_at": str(operation_data.completed_at) if operation_data.completed_at else None,
                    "errors": frappe.parse_json(operation_data.error_log) if operation_data.error_log else [],
                },
                "compensation_transactions": [
                    {
                        "transaction_id": comp.transaction_id,
                        "action_type": comp.action_type,
                        "original_invoice": comp.original_invoice,
                        "compensation_amount": float(comp.compensation_amount),
                        "status": comp.status,
                        "created_at": str(comp.created_at),
                    }
                    for comp in compensation_transactions
                ],
                "audit_trail": [
                    {
                        "entry_id": audit.entry_id,
                        "timestamp": str(audit.timestamp),
                        "action": audit.action,
                        "details": frappe.parse_json(audit.details) if audit.details else {},
                        "user": audit.user,
                    }
                    for audit in audit_entries
                ],
            }

        except Exception as e:
            reraise_if_job_timeout(e)
            return {"success": False, "error": str(e)}

    def _work_of_operation(self, operation: Dict[str, Any], stored: List[Dict]) -> List[Dict[str, Any]]:
        """The corrections of a stored rollback, with what the books say about the invoices now.

        A finished rollback needs one for every invoice, also when its row could not be stored. An older
        row can say ``completed``: nothing was booked for it either (#4885).
        """
        rows = {(row.original_invoice, row.action_type): row for row in stored}
        batch_rows = {
            row.invoice: row
            for row in frappe.get_all(
                "Direct Debit Batch Invoice",
                filters={"parent": operation.batch_name},
                fields=["invoice", "member", "member_name", "amount", "status", "result_code"],
            )
        }
        work = []
        for invoice, action in self._corrections_expected(operation):
            row = rows.get((invoice, action.value))
            if not row and operation.status != "completed":
                continue
            batch_row = batch_rows.get(invoice) or frappe._dict()
            metadata = frappe.parse_json(row.metadata) if row and row.metadata else {}
            payments = self._payments_in_books(
                invoice, operation.batch_name, metadata.get("cancelled_payments") or []
            )
            collection = metadata.get("collection")
            if not collection and row_returned_by_bank(batch_row.status, batch_row.result_code):
                collection = "returned"
            elif not collection and any(payment["certain"] for payment in payments):
                collection = "collected"
            entry = {
                "correction": action.value,
                "batch": operation.batch_name,
                "invoice": invoice,
                "member": batch_row.member,
                "member_name": batch_row.member_name,
                "batch_amount": float((row.compensation_amount if row else batch_row.amount) or 0),
                "collection": collection,
                "payments": payments,
                **self._invoice_in_books(invoice),
            }
            entry["text"] = _work_in_words(entry)
            work.append(entry)
        return work

    def _corrections_expected(self, operation: Dict[str, Any]) -> List[Tuple[str, CompensationAction]]:
        """(invoice, correction) for every correction that a stored rollback leaves to staff."""
        reason = next((r for r in RollbackReason if r.value == operation.reason), None)
        actions = self._determine_compensation_actions(reason)
        invoices = dict.fromkeys(frappe.parse_json(operation.affected_invoices) or [])
        return [(invoice, action) for invoice in invoices for action in actions]


def _work_by_hand_heading() -> str:
    return _("The app has booked no correction. Judge each line, and book by hand only what is still needed:")


def _collection_of_row(row: Any) -> str:
    """What became of the debit of a batch row, before the rollback resets the row."""
    if row_returned_by_bank(row.status, row.result_code):
        return "returned"
    return "collected" if row.status in COLLECTED_ROW_STATUSES else "asked"


def _work_for_reader(work: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The corrections as the user may see them: the books only with the right to read them."""
    return [entry if _may_read_books(entry) else _work_without_books(entry) for entry in work]


def _may_read_books(entry: Dict[str, Any]) -> bool:
    documents = [("Sales Invoice", entry["invoice"] if entry.get("invoice_state") != "gone" else None)]
    documents += [("Sales Invoice", credit_note["name"]) for credit_note in entry.get("credit_notes") or []]
    documents += [("Payment Entry", payment["name"]) for payment in entry.get("payments") or [{"name": None}]]
    try:
        return all(frappe.has_permission(doctype, "read", doc=name) for doctype, name in documents)
    # A finished rollback keeps its result; the text then leaves the books out.
    except Exception as e:  # swallow-ok: caller-checks  # non-resumable-ok: see above
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Right to read invoice {entry['invoice']} not checked: {e}")
        return False


def _kind_in_words(entry: Dict[str, Any]) -> str:
    kinds = {
        CompensationAction.CREDIT_NOTE.value: _("credit note"),
        CompensationAction.INVOICE_CANCELLATION.value: _(
            "credit note, because the batch blocks cancelling the invoice"
        ),
        CompensationAction.ACCOUNT_ADJUSTMENT.value: _("journal entry"),
        CompensationAction.MANUAL_CORRECTION.value: _("check by hand"),
    }
    return _("Invoice {0}: {1}").format(entry["invoice"], kinds[entry["correction"]])


def _work_without_books(entry: Dict[str, Any]) -> Dict[str, Any]:
    text = _("{0}. Only if it is still needed: ask the treasurer what the books show.").format(
        _kind_in_words(entry)
    )
    return {"correction": entry["correction"], "invoice": entry["invoice"], "text": text}


def _correction_name(correction: str) -> str:
    return {
        CompensationAction.CREDIT_NOTE.value: _("credit note"),
        CompensationAction.INVOICE_CANCELLATION.value: _("cancellation of the invoice"),
        CompensationAction.ACCOUNT_ADJUSTMENT.value: _("journal entry"),
        CompensationAction.MANUAL_CORRECTION.value: _("correction"),
    }[correction]


def _work_in_words(work: Dict[str, Any]) -> str:
    """One correction for staff. It follows what is open now, not the amount of the batch (#4885)."""
    member = " ".join(filter(None, [work["member_name"], f"({work['member']})" if work["member"] else ""]))
    collection = {
        "collected": _("The batch collected {0}"),
        "returned": _("The batch asked for {0}, and the bank returned it"),
        "asked": _("The batch asked for {0}, and it is not marked as collected"),
    }.get(work["collection"], _("The batch row says {0}"))
    sentences = [
        _("Invoice {0}, member {1}: {2}").format(work["invoice"], member or "?", _advice_in_words(work)),
        collection.format(_euro(work["batch_amount"])),
        *_payments_in_words(work.get("payments")),
    ]
    if work.get("outstanding") is not None:
        for credit_note in work["credit_notes"]:
            sentence = _("Credit note {0} ({1}) exists").format(
                credit_note["name"], _euro(credit_note["amount"])
            )
            if credit_note["unused"]:
                sentence += _(", and {0} of it is not used yet").format(_euro(credit_note["unused"]))
            sentences.append(sentence)
        sentences.append(
            _("Open now: {0} of {1}").format(_euro(work["outstanding"]), _euro(work["invoice_total"]))
        )
    return ". ".join(sentences) + "."


def _advice_in_words(work: Dict[str, Any]) -> str:
    """What to correct, never for more than the books leave open."""
    name = _correction_name(work["correction"])
    state = work.get("invoice_state")
    if not state:
        return _(
            "{0}, only if it is still needed; "
            "book nothing before you have looked at the invoice and the payment of this batch"
        ).format(name)
    if state == "gone":
        return _("no {0} is needed, because the invoice does not exist any more").format(name)
    if state == "cancelled":
        return _("no {0} is needed, because the invoice is cancelled").format(name)
    if work["outstanding"] <= 0:
        return _(
            "no {0} seems needed, because nothing is open on the invoice. "
            "Check that the payments and credit notes on it are right"
        ).format(name)

    left = flt(work["outstanding"] - sum(credit_note["unused"] for credit_note in work["credit_notes"]), 2)
    if left <= 0:
        return _("no {0} seems needed, because credit notes cover what is open").format(name)
    if work["correction"] == CompensationAction.CREDIT_NOTE.value:
        return _("credit note for at most {0}, if the member does not have to pay that").format(_euro(left))
    if work["correction"] == CompensationAction.ACCOUNT_ADJUSTMENT.value:
        return _("journal entry for at most {0}, if an account is still wrong").format(_euro(left))
    if work["correction"] == CompensationAction.INVOICE_CANCELLATION.value:
        return _(
            "credit note for at most {0}, if the invoice is wrong (batch {1} blocks cancelling it)"
        ).format(_euro(left), work["batch"])
    return _("check whether anything is still wrong")


def _payments_in_words(payments: Optional[List[Dict[str, Any]]]) -> List[str]:
    """What the books show about the payments of the batch; nothing when they could not be read."""
    if payments is None:
        return []
    sentences = []
    for heading, chosen in (
        (_("Booked, and not cancelled: payment {0}"), [p for p in payments if not p["cancelled"]]),
        (
            _("Already cancelled, do not reverse it again: payment {0}"),
            [p for p in payments if p["cancelled"] and p["certain"]],
        ),
        (
            _("Cancelled, and possibly of this batch: payment {0}"),
            [p for p in payments if p["cancelled"] and not p["certain"]],
        ),
    ):
        if chosen:
            sentences.append(heading.format(", ".join(f"{p['name']} ({_euro(p['amount'])})" for p in chosen)))
    if not any(p["certain"] for p in payments):
        sentences.insert(0, _("The books show no payment of this batch on this invoice"))
    return sentences


def _euro(amount: float) -> str:
    return f"€{amount:,.2f}"


# API Functions


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
@handle_api_error
def initiate_sepa_batch_rollback(
    batch_name: str, reason: str, scope: str = "full_batch", affected_invoices: str = None, **metadata
) -> Dict[str, Any]:
    """
    API endpoint to initiate SEPA batch rollback

    Args:
        batch_name: Name of batch to rollback
        reason: Reason for rollback
        scope: Scope of rollback (full_batch, partial_batch, single_transaction)
        affected_invoices: Comma-separated list of invoices (for partial rollback)
        **metadata: Additional metadata

    Returns:
        Rollback operation result
    """
    user_roles = frappe.get_roles()
    if Roles.SYSTEM_MANAGER not in user_roles and Roles.VERENIGINGEN_ADMIN not in user_roles:
        raise SEPAError(_("Insufficient permissions for batch rollback"))

    try:
        rollback_reason = RollbackReason(reason)
        rollback_scope = RollbackScope(scope)
    except ValueError as e:
        return {"success": False, "error": f"Invalid parameter: {str(e)}"}

    # Parse affected invoices if provided
    invoice_list = None
    if affected_invoices:
        invoice_list = [inv.strip() for inv in affected_invoices.split(",") if inv.strip()]

    manager = SEPARollbackManager()
    return manager.initiate_batch_rollback(
        batch_name=batch_name,
        reason=rollback_reason,
        scope=rollback_scope,
        affected_invoices=invoice_list,
        metadata=metadata,
    )


@frappe.whitelist()
@critical_api(operation_type=OperationType.REPORTING)
@handle_api_error
def get_rollback_operation_status(operation_id: str) -> Dict[str, Any]:
    """
    API endpoint to get rollback operation status

    Args:
        operation_id: Rollback operation ID

    Returns:
        Operation status and details
    """
    manager = SEPARollbackManager()
    return manager.get_rollback_status(operation_id)


@frappe.whitelist()
@critical_api(operation_type=OperationType.REPORTING)
@handle_api_error
def list_rollback_operations(batch_name: str = None, days_back: int = 30) -> Dict[str, Any]:
    """
    API endpoint to list rollback operations

    Args:
        batch_name: Filter by batch name
        days_back: Number of days to look back

    Returns:
        List of rollback operations
    """
    try:
        # Use safer approach with pre-built WHERE clauses
        base_sql = """
            SELECT operation_id, batch_name, reason, scope, initiated_by, initiated_at,
                   total_amount, status, completed_at, affected_invoices,
                   (SELECT COUNT(*) FROM `tabSEPA_Compensation_Transaction` c
                    WHERE c.operation_id = o.operation_id) AS stored_corrections
            FROM `tabSEPA_Rollback_Operation` o
            WHERE initiated_at >= %s
        """

        params = [add_days(today(), -days_back)]

        if batch_name:
            # Add batch name filter safely
            base_sql += " AND batch_name = %s"
            params.append(batch_name)

        # Add ordering
        base_sql += " ORDER BY initiated_at DESC"

        operations = frappe.db.sql(base_sql, params, as_dict=True)
        manager = SEPARollbackManager()

        return {
            "success": True,
            "operations": [
                {
                    "operation_id": op.operation_id,
                    "batch_name": op.batch_name,
                    "reason": op.reason,
                    "scope": op.scope,
                    "initiated_by": op.initiated_by,
                    "initiated_at": str(op.initiated_at),
                    "total_amount": float(op.total_amount),
                    "status": op.status,
                    # The rollback is completed, its corrections are not: staff judge them (#4885). A row can
                    # be missing, and so can the status "completed".
                    "corrections_by_hand": (
                        len(manager._corrections_expected(op))
                        if op.status == "completed"
                        else op.stored_corrections
                    ),
                    "completed_at": str(op.completed_at) if op.completed_at else None,
                }
                for op in operations
            ],
            "total_operations": len(operations),
        }

    # #505: this catch-all sits below @handle_api_error; without this a 1205/1213
    # here is logged and returned as a plain failure dict one frame below the
    # decorator's own guard (#504). Re-raise unconditionally.
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        return {"success": False, "error": str(e)}
