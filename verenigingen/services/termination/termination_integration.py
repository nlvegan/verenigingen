# ===== File: verenigingen/utils/termination_integration.py =====
"""Termination helpers: log the failure, return a count, let the caller carry on.

That contract is deliberate -- an admin's termination should not abort because one of
fourteen steps could not reach one chapter -- and it is wrong for exactly two errors.
``NON_RESUMABLE_DB_ERRORS`` (1213 deadlock, 1205 lock-wait timeout) do not describe a
step that failed; they describe a transaction the server has already discarded or left
half-applied. Recording one and carrying on means the writes these helpers go on to make
are issued on state that no longer exists, and the count they return describes writes
that did not survive. So every catch-all here re-raises those two first, before its own
handling. See ``verenigingen/utils/transaction_errors`` for what each one destroys.

Enforced across the whole ``services/termination`` package by
``tests/unit/test_termination_non_resumable_errors.py``: a catch-all added later must
carry the guard, and the guard's body must be a bare ``raise``. What that cannot check is
whether an exemption's stated reason is true, so the four exemptions in
``termination_execution_service`` remain a human claim. #470.
"""

import re
from contextlib import contextmanager

import frappe
from frappe.utils import flt, now, strip_html_tags, today

from verenigingen.services.payment.sepa_mandate_consent import LIFECYCLE_WRITE_FLAG
from verenigingen.services.volunteer.status_derivation_service import CURRENT_ASSIGNMENT_STATUSES
from verenigingen.utils import append_to_text_field
from verenigingen.utils.board_seat import count_live_seats
from verenigingen.utils.constants import Roles
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.status_transition_guard import (
    DUES_SCHEDULE_SKIP_MEMBERSHIP_VALIDATION,
    MEMBER_TERMINATION_FINAL_STATUS,
    owned_by_status_flow,
    server_context,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, rollback_to_savepoint
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

# Machine-readable marker written into a Team Member row's `notes` when a
# membership is soft-disabled by suspension. Restoration (unsuspension) only
# re-enables rows carrying this marker, so team rows that were already inactive
# *before* suspension are never wrongly reactivated.
SUSPENSION_TEAM_MARKER = "[SUSPENDED-TEAM-MEMBERSHIP]"
TEAM_RESTORED_NOTE = "Team membership restored on"
TEAM_ENDED_NOTE = "Team membership had already ended on"
# How every termination route starts its reason. The marker of a termination is not one to restore.
MEMBER_TERMINATED_REASON = "Member terminated -"
_TEAM_SUSPENSION_IS_OVER = re.compile(
    # The date can carry a time: "2026-12-24 00:00:00"
    rf"\A Suspended on \S+(?: [\d:.]+)? - {re.escape(MEMBER_TERMINATED_REASON)}"
    rf"|^(?:{re.escape(TEAM_RESTORED_NOTE)}|{re.escape(TEAM_ENDED_NOTE)}) ",
    re.MULTILINE,
)


def cancel_membership_safe(
    membership_name, cancellation_date=None, cancellation_reason=None, cancellation_type="Immediate"
):
    """
    Cancel membership safely without modifying ERPNext core
    Uses direct document manipulation
    """
    try:
        if not cancellation_date:
            cancellation_date = today()

        membership = frappe.get_doc("Membership", membership_name)

        # Validate cancellation is allowed
        if membership.status == "Cancelled":
            frappe.logger().info(f"Membership {membership_name} already cancelled")
            return True

        # Set cancellation details
        membership.status = "Cancelled"
        membership.cancellation_date = cancellation_date
        membership.cancellation_reason = cancellation_reason or "Membership cancelled"
        membership.cancellation_type = cancellation_type

        # Cancel associated dues schedule if exists
        # Note: Membership doesn't have a dues_schedule field - query from Membership Dues Schedule
        dues_schedule = frappe.db.get_value(
            "Membership Dues Schedule", {"membership": membership_name, "status": ["!=", "Cancelled"]}, "name"
        )
        if dues_schedule:
            cancel_dues_schedule_safe(dues_schedule)

        # Save with proper flags
        membership.flags.ignore_validate_update_after_submit = True

        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        membership_result = secure_document_operation(
            operation="save",
            doc=membership,
            justification=f"Cancel membership {membership_name} with termination type {cancellation_type}",
            required_permissions=["Membership:write"],
        )

        if not membership_result.success:
            frappe.log_error(
                f"Failed to cancel membership: {'; '.join(membership_result.errors)}",
                "Membership Termination Security",
            )
            return False

        frappe.logger().info(f"Cancelled membership {membership_name}")
        return True

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to cancel membership {membership_name}: {str(e)}")
        return False


def cancel_dues_schedule_safe(dues_schedule_name):
    """
    Cancel dues schedule safely
    Handles edge cases with docstatus and data integrity issues
    """
    try:
        # Locked, so read as it is now: a stale copy is refused on save (#4864)
        dues_schedule = frappe.get_doc("Membership Dues Schedule", dues_schedule_name, for_update=True)

        # Check if already cancelled
        if dues_schedule.status == "Cancelled":
            frappe.logger().info(f"Dues schedule {dues_schedule_name} already cancelled")
            return True

        # Handle edge case: docstatus=2 but status=Active (data inconsistency)
        if dues_schedule.docstatus == 2:
            frappe.logger().warning(
                f"Dues schedule {dues_schedule_name} has docstatus=2 but status={dues_schedule.status}, updating status"
            )
            # Direct update to fix inconsistency. No explicit commit: this function
            # is invoked from within TerminationExecutionService's savepoint block,
            # and a commit here would release that savepoint, causing
            # "SAVEPOINT does not exist" on context-manager exit.
            frappe.db.set_value("Membership Dues Schedule", dues_schedule_name, "status", "Cancelled")
            return True

        # Normal cancellation process
        dues_schedule.flags.ignore_validate_update_after_submit = True

        try:
            # Update dues schedule status directly
            dues_schedule.status = "Cancelled"

            # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
            # Skip the active membership check during termination (server context, not a document attribute)
            with server_context(DUES_SCHEDULE_SKIP_MEMBERSHIP_VALIDATION, subject=dues_schedule_name):
                dues_result = secure_document_operation(
                    operation="save",
                    doc=dues_schedule,
                    justification=f"Cancel dues schedule {dues_schedule_name} during membership termination",
                    required_permissions=["Membership Dues Schedule:write"],
                )

            if not dues_result.success:
                frappe.log_error(
                    f"Failed to cancel dues schedule: {'; '.join(dues_result.errors)}",
                    "Dues Schedule Termination Security",
                )
                return False
            frappe.logger().info(f"Cancelled dues schedule {dues_schedule_name} using standard method")
            return True

        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception as cancel_error:
            reraise_if_job_timeout(cancel_error)
            frappe.logger().warning(
                f"Standard cancellation failed for {dues_schedule_name}: {str(cancel_error)}"
            )

            # Fallback: manual status update (safer approach)
            try:
                # Update status directly through database to avoid validation issues.
                # No explicit commit here either — see the docstatus==2 branch above.
                frappe.db.set_value(
                    "Membership Dues Schedule",
                    dues_schedule_name,
                    {"status": "Cancelled", "end_date": frappe.utils.today()},
                )
                frappe.logger().info(f"Cancelled dues schedule {dues_schedule_name} using fallback method")
                return True

            except NON_RESUMABLE_DB_ERRORS:
                raise
            except Exception as fallback_error:
                reraise_if_job_timeout(fallback_error)
                frappe.logger().error(
                    f"Fallback cancellation also failed for {dues_schedule_name}: {str(fallback_error)}"
                )
                return False

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to cancel dues schedule {dues_schedule_name}: {str(e)}")
        return False


def cancel_member_dues_schedules_safe(member_name):
    """Cancel every live schedule of a member who leaves, whatever membership it names (#4864).

    Returns the names that were cancelled and the names that were not.
    """
    from verenigingen.services.billing.dues_schedule_lifecycle_service import LIVE_SCHEDULE_STATUSES

    cancelled, failed = [], []
    for name in frappe.get_all(
        "Membership Dues Schedule",
        filters={"member": member_name, "is_template": 0, "status": ["in", LIVE_SCHEDULE_STATUSES]},
        pluck="name",
        order_by="status asc",  # Active first: while one is Active, no other of the member can be saved
    ):
        (cancelled if cancel_dues_schedule_safe(name) else failed).append(name)
    return cancelled, failed


def cancel_sepa_mandate_safe(mandate_id, reason=None, cancellation_date=None):
    """
    Cancel SEPA mandate safely
    """
    try:
        if not cancellation_date:
            cancellation_date = today()

        mandate = frappe.get_doc("SEPA Mandate", mandate_id)
        mandate.flags[LIFECYCLE_WRITE_FLAG] = True  # termination, not a direct edit (#3699)

        # Update mandate status
        mandate.status = "Cancelled"
        mandate.is_active = 0
        mandate.cancelled_date = cancellation_date
        mandate.cancellation_reason = reason or "Mandate cancelled"

        # Add cancellation note
        cancellation_note = f"Cancelled on {cancellation_date}"
        if reason:
            cancellation_note += f" - Reason: {reason}"

        append_to_text_field(mandate, "notes", cancellation_note)

        # Save the mandate
        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        mandate_result = secure_document_operation(
            operation="save",
            doc=mandate,
            justification=f"Cancel SEPA mandate {mandate_id} during member termination - {reason or 'Standard termination'}",
            required_permissions=["SEPA Mandate:write"],
        )

        if not mandate_result.success:
            frappe.log_error(
                f"Failed to cancel SEPA mandate: {'; '.join(mandate_result.errors)}",
                "SEPA Mandate Termination Security",
            )
            return False

        frappe.logger().info(f"Cancelled SEPA mandate {mandate.mandate_id}")
        return True

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to cancel SEPA mandate {mandate_id}: {str(e)}")
        return False


def update_customer_safe(customer_name, termination_note, disable_for_disciplinary=False):
    """
    Update customer record safely without modifying ERPNext core
    """
    try:
        customer = frappe.get_doc("Customer", customer_name)

        # Add to customer details field (standard ERPNext field)
        if hasattr(customer, "customer_details"):
            if customer.customer_details:
                customer.customer_details += f"\n\n{termination_note}"
            else:
                customer.customer_details = termination_note

        # For disciplinary terminations, disable the customer
        if disable_for_disciplinary:
            customer.disabled = 1

        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        result = secure_document_operation(
            operation="save",
            doc=customer,
            justification=f"Update customer {customer_name} during member termination process - member lifecycle management",
            required_permissions=["Customer:write"],
        )

        if not result.success:
            frappe.log_error(
                f"Failed to update customer {customer_name} during termination: {'; '.join(result.errors)}"
            )
            return False

        frappe.logger().info(f"Updated customer {customer_name}")
        return True

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to update customer {customer_name}: {str(e)}")
        return False


def update_invoice_safe(invoice_name, termination_note):
    """
    Update invoice with termination note safely
    """
    try:
        invoice = frappe.get_doc("Sales Invoice", invoice_name)

        # Add to invoice remarks (standard ERPNext field)
        append_to_text_field(invoice, "remarks", termination_note)

        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        # Note: preserve ignore_validate_update_after_submit for business requirement
        invoice.flags.ignore_validate_update_after_submit = True
        result = secure_document_operation(
            operation="save",
            doc=invoice,
            justification=f"Update invoice {invoice_name} with termination note - member termination documentation",
            required_permissions=["Sales Invoice:write"],
        )

        if not result.success:
            frappe.log_error(
                f"Failed to update invoice {invoice_name} during termination: {'; '.join(result.errors)}"
            )
            return False

        frappe.logger().info(f"Updated invoice {invoice_name}")
        return True

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to update invoice {invoice_name}: {str(e)}")
        return False


_OPEN_INVOICE_STATUSES = ["Unpaid", "Overdue", "Partly Paid", "Partially Paid"]
_INVOICE_FIELDS = [
    "name",
    "docstatus",
    "grand_total",
    "outstanding_amount",
    "is_return",
    "member",
    "membership_dues_schedule_display",
    "custom_coverage_start_date",
    "custom_paying_for_member",
]


def cancel_outstanding_invoices_safe(customer_name, termination_reason=None, member_name=None):
    """
    Cancel a terminated member's OPEN DUES invoices (#4648).
    WARNING: this operation cannot be undone

    The ruling (2026-12-22) settles one case: a submitted dues invoice nobody has touched is
    cancelled. Everything else is LEFT ALONE and reported in ``results["left_alone"]`` as
    ``{"invoice", "reason"}`` so the caller can say why on the termination request. See
    ``_reason_to_leave_invoice_alone`` for the cases; the OWNER of the dues is the dues schedule's
    member, because ``Member.customer`` is not unique and a customer can carry two members' invoices.

    Nothing here raises for one bad invoice: a termination never fails halfway on an invoice.
    """
    try:
        plan = plan_invoice_cancellation(customer_name, member_name)
        results = {
            "invoices_cancelled": 0,
            "invoices_deleted": 0,
            "errors": [],
            "left_alone": list(plan["left_alone"]),
        }
        frappe.logger().info(f"{len(plan['cancel'])} invoice(s) to cancel for {customer_name}")
        for name in plan["cancel"]:
            _cancel_and_record(name, termination_reason, results)
        return results

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to cancel outstanding invoices for {customer_name}: {str(e)}")
        return {"invoices_cancelled": 0, "invoices_deleted": 0, "errors": [str(e)], "left_alone": []}


def plan_invoice_cancellation(customer_name, member_name=None):
    """What a termination of ``member_name`` would do to ``customer_name``'s open invoices.

    ``{"cancel": [invoice names], "left_alone": [{"invoice", "reason"}]}``. The ONE place the rule lives:
    the cancel itself and the staff dialog's count both read it.
    """
    rows = _open_invoice_rows(customer_name)
    return _partition_invoices(rows, _terminating_member(customer_name, member_name))


def _terminating_member(customer_name, member_name):
    return member_name or frappe.db.get_value("Customer", customer_name, "member")


def _open_invoice_rows(customer_name, extra_filters=None):
    """Submitted open invoices and drafts of the customer, each with its ``dues_owner``."""
    base = {"customer": customer_name, **(extra_filters or {})}
    rows = frappe.get_all(
        "Sales Invoice",
        filters={**base, "docstatus": 1, "status": ["in", _OPEN_INVOICE_STATUSES]},
        fields=_INVOICE_FIELDS,
    ) + frappe.get_all("Sales Invoice", filters={**base, "docstatus": 0}, fields=_INVOICE_FIELDS)
    _set_dues_owners(rows)
    return rows


def _set_dues_owners(rows):
    """The member whose dues an invoice bills: its dues schedule's member, else the invoice's member.

    ``custom_paying_for_member`` names the PAYER and nothing in the app writes it, so it never decides.
    """
    schedules = {r.membership_dues_schedule_display for r in rows if r.membership_dues_schedule_display}
    owners = {}
    if schedules:
        owners = {
            row.name: row.member
            for row in frappe.get_all(
                "Membership Dues Schedule",
                filters={"name": ["in", list(schedules)]},
                fields=["name", "member"],
            )
        }
    for row in rows:
        row.dues_owner = owners.get(row.membership_dues_schedule_display) or row.member or None


def _partition_invoices(rows, member_name):
    plan = {"cancel": [], "left_alone": []}
    for row in rows:
        reason = _reason_to_leave_invoice_alone(row, member_name)
        if reason:
            plan["left_alone"].append({"invoice": row.name, "reason": reason})
        else:
            plan["cancel"].append(row.name)
    return plan


def _cancel_and_record(invoice_name, termination_reason, results):
    try:
        _cancel_one_invoice(invoice_name, termination_reason)
    except _InvoiceNotCancelled as not_cancelled:
        results["left_alone"].append({"invoice": invoice_name, "reason": str(not_cancelled)})
        return
    results["invoices_cancelled"] += 1
    frappe.logger().info(f"Cancelled invoice {invoice_name}")


def _reason_to_leave_invoice_alone(invoice_data, member_name):
    """Why a candidate invoice must NOT be cancelled by a termination; None when it may be."""
    if not (invoice_data.membership_dues_schedule_display or invoice_data.custom_coverage_start_date):
        return "not a membership dues invoice"
    owner = invoice_data.dues_owner
    if not owner or not member_name:
        return "nothing says whose dues these are (no dues schedule and no member on the invoice)"
    if owner != member_name:
        payer = invoice_data.custom_paying_for_member
        billed = f" (billed to {payer})" if payer and payer != owner else ""
        return f"dues of {owner}, not of {member_name}{billed}"
    if invoice_data.docstatus == 0:
        return "a draft invoice, submit or delete it by hand"
    if invoice_data.is_return:
        return "a credit note or return"
    if flt(invoice_data.outstanding_amount) <= 0:
        return "already paid"
    if flt(invoice_data.outstanding_amount) != flt(invoice_data.grand_total):
        return "partly paid"
    if frappe.db.exists(
        "Payment Entry Reference",
        {"reference_doctype": "Sales Invoice", "reference_name": invoice_data.name, "docstatus": ["<", 2]},
    ):
        return "a Payment Entry references it"
    return _batch_reason(invoice_data.name)


def _batch_reason(invoice_name):
    try:
        from verenigingen.services.termination.refund_task import batch_the_bank_may_collect
        from verenigingen.verenigingen_payments.api.sepa_batch_ui import get_open_batch_invoice_names

        if get_open_batch_invoice_names(invoice=invoice_name):
            batch = batch_the_bank_may_collect(invoice_name)
            if batch:
                return (
                    f"it is in Direct Debit Batch {batch}, and the bank may still collect it; it stays in that "
                    "batch, and staff get a task about it"
                )
            return (
                "it is in an open Direct Debit Batch; remove it from the batch if the batch is still a "
                "draft, then cancel it by hand"
            )
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        # Fail safe: when the batch check itself errors, the invoice is left alone
        return f"could not check for an open Direct Debit Batch ({_plain(e)})"
    return None


def _plain(error, limit=200):
    """An error message as short plain text: ERPNext's refusals carry HTML links."""
    text = " ".join(strip_html_tags(str(error)).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class _InvoiceNotCancelled(Exception):
    """One invoice could not be cancelled; its message is the reason shown on the termination request."""


def _cancel_one_invoice(invoice_name, termination_reason):
    """Cancel one submitted invoice under its own savepoint.

    When ERPNext refuses, the invoice is rolled back to how it was and ``_InvoiceNotCancelled`` is raised
    for the caller to record: one bad invoice never fails the termination.
    """
    savepoint_name = "termination_cancel_invoice"
    frappe.db.savepoint(savepoint_name)
    try:
        invoice = frappe.get_doc("Sales Invoice", invoice_name)
        if termination_reason:
            append_to_text_field(
                invoice, "remarks", f"Cancelled due to membership termination: {termination_reason}"
            )
        invoice.cancel()
        frappe.db.release_savepoint(savepoint_name)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        rollback_to_savepoint(savepoint_name)
        frappe.log_error(
            title="Termination: invoice not cancelled",
            message=f"Invoice {invoice_name}: {e}\n{frappe.get_traceback()}",
        )
        raise _InvoiceNotCancelled(f"it could not be cancelled: {_plain(e)}") from e


def cancel_future_invoices_safe(customer_name, termination_date, member_name=None):
    """
    Cancel the member's dues invoices whose coverage period starts after the termination date
    (a member shouldn't be invoiced for periods they won't be a member).

    Goes through the same rule as ``cancel_outstanding_invoices_safe`` (#4648): another member's dues, a
    paid or partly paid invoice, one holding a Payment Entry or sitting in an open batch, and drafts
    are left alone and reported in ``left_alone``. Drafts are no longer deleted here.
    """
    try:
        from frappe.utils import getdate

        # Validate required custom fields exist (per CLAUDE.md guidelines)
        if not frappe.db.exists(
            "Custom Field", {"dt": "Sales Invoice", "fieldname": "custom_coverage_start_date"}
        ):
            frappe.logger().warning(
                "Custom field 'custom_coverage_start_date' not found on Sales Invoice - skipping future invoice cancellation"
            )
            return {
                "invoices_cancelled": 0,
                "invoices_deleted": 0,
                "errors": ["Custom coverage fields not configured"],
            }

        termination_date = getdate(termination_date or today())
        results = {"invoices_cancelled": 0, "invoices_deleted": 0, "errors": [], "left_alone": []}

        rows = _future_invoice_rows(customer_name, termination_date)
        plan = _partition_invoices(rows, _terminating_member(customer_name, member_name))
        results["left_alone"] = list(plan["left_alone"])
        frappe.logger().info(f"Found {len(rows)} invoice(s) with coverage starting after {termination_date}")
        for name in plan["cancel"]:
            _cancel_and_record(name, "future coverage period", results)

        return results

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to cancel future invoices for {customer_name}: {str(e)}")
        return {"invoices_cancelled": 0, "invoices_deleted": 0, "errors": [str(e)], "left_alone": []}


def _future_invoice_rows(customer_name, termination_date):
    """Every non-cancelled invoice of the customer whose coverage starts after ``termination_date``
    (paid ones too: the rule, not the status filter, decides what is left alone)."""
    rows = frappe.get_all(
        "Sales Invoice",
        filters={
            "customer": customer_name,
            "custom_coverage_start_date": [">", termination_date],
            "docstatus": ["!=", 2],
        },
        fields=_INVOICE_FIELDS,
    )
    _set_dues_owners(rows)
    return rows


@owned_by_status_flow("member_termination")
def update_member_status_safe(
    member_name, termination_type, termination_date, termination_request=None, failures=None
):
    """
    Update member status safely using standard fields

    Returns False when the member could not be saved. ``failures``, when given, receives the
    reason, so a caller that must refuse to go on can say why (#4681).
    """
    try:
        member = frappe.get_doc("Member", member_name)

        # Map termination types to valid member status values
        # Note: Suspension has its own separate workflow - this is TERMINATION
        status_mapping = {
            "Voluntary": "Quit",  # Member chose to leave
            "Non-payment": "Quit",  # Termination for non-payment
            "Deceased": "Deceased",  # Special status for deceased members
            "Policy Violation": "Quit",  # Terminated for policy violation
            "Disciplinary Action": "Quit",  # Terminated for disciplinary reasons
            "Expulsion": "Banned",  # Permanent ban from organization
            "Administrative": "Quit",  # Administrative termination
        }

        target_status = status_mapping.get(termination_type, "Quit")

        # Update member status
        if hasattr(member, "status"):
            member.status = target_status

        # Set member end date
        if hasattr(member, "member_end_date"):
            member.member_end_date = termination_date

        # Clear next_invoice_date - terminated members shouldn't be invoiced
        if hasattr(member, "next_invoice_date"):
            member.next_invoice_date = None

        # Add termination information to notes (standard field)
        termination_note = f"Membership terminated on {termination_date} - Type: {termination_type}"
        if termination_request:
            termination_note += f" - Request: {termination_request}"

        append_to_text_field(member, "notes", termination_note)

        # CRITICAL: Pin the final status while the member is saved, to prevent it being overridden
        # by Membership hooks. When Membership.cancel() triggers member.save(), this keeps the
        # status from being changed from "Deceased" to "Quit" by membership validation logic.
        # A server-side validation context, not an attribute of the document (a request can put
        # any attribute on the document it saves).
        with server_context(MEMBER_TERMINATION_FINAL_STATUS, subject=member_name, value=target_status):
            # Save the member with concurrency handling
            # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
            member_result = secure_document_operation(
                operation="save",
                doc=member,
                justification=f"Update member {member_name} termination status to {status_mapping.get(termination_type, 'Quit')}",
                required_permissions=["Member:write"],
            )

            if not member_result.success:
                # Handle concurrency - reload and retry once
                try:
                    member.reload()
                    target_status = status_mapping.get(termination_type, "Quit")

                    # Only update if status not already set (may have succeeded despite error)
                    if member.status != target_status:
                        member.status = target_status

                    # Only add note if not already present
                    if termination_note not in (member.notes or ""):
                        append_to_text_field(member, "notes", termination_note)

                    retry_result = secure_document_operation(
                        operation="save",
                        doc=member,
                        justification=f"Retry member {member_name} termination status update after reload",
                        required_permissions=["Member:write"],
                    )

                    if not retry_result.success:
                        frappe.log_error(
                            f"Failed to update member termination status (retry): {'; '.join(retry_result.errors)}",
                            "Member Termination Security",
                        )
                        _note_status_update_failure(failures, "; ".join(str(e) for e in retry_result.errors))
                        return False
                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception as e:
                    reraise_if_job_timeout(e)
                    frappe.log_error(
                        f"Failed member termination status update: {str(e)}", "Member Termination Security"
                    )
                    _note_status_update_failure(failures, str(e))
                    return False

        frappe.logger().info(f"Updated member {member_name} status to {member.status}")
        return True

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to update member {member_name}: {str(e)}")
        _note_status_update_failure(failures, str(e))
        return False


def _note_status_update_failure(failures, reason):
    if failures is not None:
        failures.append(reason)


PROTECTED_USERS_FLAG = "termination_protected_users"


def _live_staff_check(user_email):
    """(protected, cause) from a fresh staff check; an erroring check protects (fail closed)."""
    from verenigingen.services.member.account.member_role_service import MemberRoleService

    try:
        return bool(MemberRoleService._is_staff_account(user_email)), None
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        return True, e


def classify_termination_user(member_name):
    """#3219: classify the member's User ONCE, before any termination step runs.

    A board-seat end re-derives the user's roles from role profiles and so can strip System
    Manager BEFORE the deactivate step looks, which would then see an ordinary user. Returns
    {user_email: None | cause}; a user in it is protected (staff, or unclassifiable and so
    failed closed). "*" stands for every user when even the lookup failed.
    """
    try:
        user_email = frappe.db.get_value("Member", member_name, "user")
        if not user_email or not frappe.db.exists("User", user_email):
            return {}
        protected, cause = _live_staff_check(user_email)
        return {user_email: cause} if protected else {}
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        return {"*": e}


def user_protection(user_email):
    """(protected, cause) for a termination step about to touch `user_email`.

    Reads the classification taken at the start of the termination (PROTECTED_USERS_FLAG);
    with none in force (a direct call such as a suspension) it checks live.
    """
    classified = frappe.flags.get(PROTECTED_USERS_FLAG)
    if classified is None:
        return _live_staff_check(user_email)
    for key in (user_email, "*"):
        if key in classified:
            return True, classified[key]
    return False, None


@contextmanager
def termination_user_protection(member_name):
    """#3219: classify the member's User once and hold it for every step run inside the block.

    Every entry point that runs termination steps (TerminationExecutor, execute_safe_termination)
    wraps them in this, so a board-seat end cannot strip System Manager before the deactivate
    step looks. The previous flag value is restored on exit, including on an exception.
    """
    had_flag = PROTECTED_USERS_FLAG in frappe.flags
    previous = frappe.flags.get(PROTECTED_USERS_FLAG)
    frappe.flags[PROTECTED_USERS_FLAG] = classify_termination_user(member_name)
    try:
        yield
    finally:
        if had_flag:
            frappe.flags[PROTECTED_USERS_FLAG] = previous
        else:
            frappe.flags.pop(PROTECTED_USERS_FLAG, None)


def _record_termination_failure(failures, title, message, user_message):
    """Leave a durable trace of a termination step that was not done (#832, #2517).

    frappe.logger() writes only to a rotating file nobody reads, so the failure also
    goes to the Error Log, and `user_message` is handed to the caller's `failures` list
    so the termination's own audit trail can name what is still in its old state.
    """
    frappe.log_error(title=title, message=message)
    if failures is not None:
        failures.append(user_message)


def _record_board_position_failure(failures, title, message, user_message):
    """Board-seat spelling of `_record_termination_failure` (#832)."""
    _record_termination_failure(failures, title, message, user_message)


def end_board_positions_safe(member_name, end_date, reason, failures=None, ignore_permissions=False):
    """
    End board positions safely by updating through parent Chapter document
    Child table records must be saved through their parent, not directly

    Returns the number of board positions that actually persisted (#476): a
    position is only counted once the Chapter document holding it has been
    saved successfully, never at mark time. A chapter whose save fails
    contributes nothing, and other chapters are unaffected -- each chapter
    save is independent, not all-or-nothing.

    `failures` (#832): an optional list the caller passes in. Every seat that could
    NOT be ended appends one operator-readable line to it (and an Error Log row is
    written), so the caller can record the shortfall instead of reading a bare count.
    A non-resumable DB error still propagates and never reaches `failures`.

    `ignore_permissions` (#2471): save the Chapter with permissions ignored. A delete-triggered
    seat-end must not depend on the deleting user's Chapter write right (a System Manager can
    delete a Member but may not write Chapter). Termination keeps the default (False).
    """
    try:
        # Get volunteer records for this member
        volunteer_records = frappe.get_all("Volunteer", filters={"member": member_name}, fields=["name"])

        positions_marked_by_chapter = {}  # chapter_name -> count of positions marked in it
        chapters_to_save = {}  # Track chapters that need saving

        for volunteer_record in volunteer_records:
            # Get active board positions
            board_positions = frappe.get_all(
                "Chapter Board Member",
                filters={"volunteer": volunteer_record.name, "is_active": 1},
                fields=["name", "parent", "chapter_role", "from_date"],
            )

            for position in board_positions:
                try:
                    # Get the parent Chapter document (child tables must be saved through parent)
                    chapter_name = position.parent

                    # Load chapter only once per chapter
                    if chapter_name not in chapters_to_save:
                        chapters_to_save[chapter_name] = frappe.get_doc("Chapter", chapter_name)

                    chapter_doc = chapters_to_save[chapter_name]

                    # Find the board member in the child table
                    for board_member in chapter_doc.board_members:
                        if board_member.name == position.name:
                            board_member.is_active = 0
                            board_member.to_date = end_date

                            # Add reason to notes if field exists
                            append_to_text_field(board_member, "notes", f"Ended: {reason}")

                            positions_marked_by_chapter[chapter_name] = (
                                positions_marked_by_chapter.get(chapter_name, 0) + 1
                            )
                            frappe.logger().info(
                                f"Marked board position {position.chapter_role} at {chapter_name} for ending"
                            )
                            break

                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception as e:
                    reraise_if_job_timeout(e)
                    frappe.logger().error(f"Failed to end board position {position.name}: {str(e)}")
                    _record_board_position_failure(
                        failures,
                        "Termination: board position not ended",
                        f"Board position {position.name} at {position.parent} for member "
                        f"{member_name}: {e}\n{frappe.get_traceback()}",
                        f"Failed to end board position {position.chapter_role} at {position.parent}",
                    )

        # Save all modified chapters. Only count positions belonging to a chapter that
        # actually persisted -- a position marked in memory but never saved must not be
        # reported to the caller as ended (#476).
        positions_ended = 0
        for chapter_name, chapter_doc in chapters_to_save.items():
            # Per-chapter savepoint (#832): a save that fails AFTER the board rows were
            # written (e.g. in on_update) must not leave them half-ended in the transaction
            # the termination commits, while the failure message says they were not ended.
            savepoint_name = "end_board_positions_chapter"
            frappe.db.savepoint(savepoint_name)
            try:
                if ignore_permissions:
                    # Security: only the #2471 delete/disable triggers pass this; termination keeps False
                    chapter_doc.flags.ignore_permissions = True
                    # Ended rows stay, and the delete is forced, so an earlier leaver's row can point
                    # at a Volunteer/Role that is gone. Ending THIS seat must not be refused over it.
                    chapter_doc.flags.ignore_links = True
                chapter_doc.save()
                frappe.db.release_savepoint(savepoint_name)
                frappe.logger().info(f"Saved Chapter {chapter_name} with ended board positions")
                positions_ended += positions_marked_by_chapter.get(chapter_name, 0)
            except frappe.PermissionError as pe:
                rollback_to_savepoint(savepoint_name)
                frappe.logger().error(f"Permission denied saving Chapter {chapter_name}: {str(pe)}")
                _record_board_position_failure(
                    failures,
                    "Termination: board positions not saved (permission)",
                    f"Chapter {chapter_name} for member {member_name}: {pe}\n{frappe.get_traceback()}",
                    f"Board position(s) at {chapter_name} were NOT ended: permission denied saving the chapter",
                )
            except NON_RESUMABLE_DB_ERRORS:
                # Ahead of the rollback: a 1213 has already destroyed the savepoint.
                raise
            except Exception as e:
                reraise_if_job_timeout(e)
                rollback_to_savepoint(savepoint_name)
                frappe.logger().error(f"Failed to save Chapter {chapter_name}: {str(e)}")
                _record_board_position_failure(
                    failures,
                    "Termination: board positions not saved",
                    f"Chapter {chapter_name} for member {member_name}: {e}\n{frappe.get_traceback()}",
                    f"Board position(s) at {chapter_name} were NOT ended: the chapter could not be saved",
                )

        return positions_ended

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to end board positions for {member_name}: {str(e)}")
        _record_board_position_failure(
            failures,
            "Termination: board positions not ended",
            f"Member {member_name}: {e}\n{frappe.get_traceback()}",
            "Board positions could not be ended: unexpected error (see Error Log)",
        )
        return 0


def disable_chapter_memberships_safe(member_name, leave_date, reason, failures=None):
    """
    Disable all chapter memberships for terminated member.

    Updates both:
    1. Chapter Member child table (on Chapter doc) - sets enabled=0, status='Inactive'
    2. Member.chapter_membership_history (via ChapterMembershipHistoryManager) - sets end_date, status='Quit'

    Note: Chapter Member doesn't have a chapter_leave_date field - leave tracking is handled
    via Member.chapter_membership_history.end_date instead.

    Transaction Safety (#2517):
    - Each chapter is saved under its OWN savepoint, so a save that fails after the row was
      written (e.g. in on_update) is rolled back instead of leaving the membership
      half-disabled while the failure says it was not done. Chapters are independent: one
      failing chapter does not undo or block the others.
    - History updates run only for chapters that actually saved, and
      Chapter.handle_member_changes() hook also updates history during save, providing
      redundant protection

    `failures` (#2517): an optional list the caller passes in. Everything that was NOT done
    appends one operator-readable line to it (and an Error Log row is written), so the
    caller can record the shortfall instead of reading a bare count. A non-resumable DB
    error still propagates and never reaches `failures`.

    Idempotency:
    - Safe to call multiple times - both Chapter Member and history updates are idempotent
    """
    from verenigingen.utils.chapter_membership_history_manager import ChapterMembershipHistoryManager

    try:
        # Get all active chapter memberships for this member
        chapter_memberships = frappe.get_all(
            "Chapter Member",
            filters={"member": member_name, "enabled": 1},
            fields=["name", "parent", "chapter_join_date"],
        )

        if not chapter_memberships:
            frappe.logger().info(f"No active chapter memberships found for {member_name}")
            return 0

        marked_by_chapter = {}  # memberships marked per chapter; counted only once it saves
        chapters_to_save = {}  # Track chapters that need saving
        history_updates = []  # Track history updates for explicit backup call

        for membership in chapter_memberships:
            try:
                chapter_name = membership.parent

                # Load chapter only once per chapter
                if chapter_name not in chapters_to_save:
                    chapters_to_save[chapter_name] = frappe.get_doc("Chapter", chapter_name)

                chapter_doc = chapters_to_save[chapter_name]

                # Find the member in the chapter's members child table
                for chapter_member in chapter_doc.members:
                    if chapter_member.name == membership.name:
                        # Validate field exists before setting (defensive coding)
                        if not hasattr(chapter_member, "status"):
                            frappe.logger().warning(
                                f"Chapter Member {chapter_member.name} missing status field - skipping status update"
                            )
                        else:
                            chapter_member.status = "Inactive"

                        chapter_member.enabled = 0
                        chapter_member.leave_reason = reason

                        # Queue history update as backup (Chapter.handle_member_changes hook
                        # will also update history during save, but this provides redundancy)
                        history_updates.append(
                            {
                                "chapter_name": chapter_name,
                                "assignment_type": "Member",
                            }
                        )

                        marked_by_chapter[chapter_name] = marked_by_chapter.get(chapter_name, 0) + 1
                        frappe.logger().info(
                            f"Marked chapter membership at {chapter_name} for {member_name} as disabled (status=Inactive)"
                        )
                        break

            except NON_RESUMABLE_DB_ERRORS:
                raise
            except Exception as e:
                reraise_if_job_timeout(e)
                frappe.logger().error(f"Failed to disable chapter membership {membership.name}: {str(e)}")
                _record_termination_failure(
                    failures,
                    "Termination: chapter membership not disabled",
                    f"Chapter Member {membership.name} at {membership.parent} for member "
                    f"{member_name}: {e}\n{frappe.get_traceback()}",
                    f"Failed to disable chapter membership at {membership.parent}: unexpected error "
                    "(see Error Log)",
                )

        memberships_disabled = 0
        saved_chapters = set()
        for chapter_name, chapter_doc in chapters_to_save.items():
            # Per-chapter savepoint (#2517), as #832's board seats: a save that fails AFTER
            # the Chapter Member rows were written must not leave them disabled in the
            # transaction the termination commits.
            savepoint_name = "disable_chapter_memberships_chapter"
            frappe.db.savepoint(savepoint_name)
            try:
                chapter_doc.save()
                frappe.db.release_savepoint(savepoint_name)
                frappe.logger().info(f"Saved Chapter {chapter_name} with disabled memberships")
                memberships_disabled += marked_by_chapter.get(chapter_name, 0)
                saved_chapters.add(chapter_name)
            except frappe.PermissionError as pe:
                rollback_to_savepoint(savepoint_name)
                frappe.logger().error(f"Permission denied saving Chapter {chapter_name}: {str(pe)}")
                _record_termination_failure(
                    failures,
                    "Termination: chapter memberships not disabled (permission)",
                    f"Chapter {chapter_name} for member {member_name}: {pe}\n{frappe.get_traceback()}",
                    f"Chapter membership at {chapter_name} was NOT disabled: permission denied saving "
                    "the chapter",
                )
            except NON_RESUMABLE_DB_ERRORS:
                # Ahead of the rollback, not just ahead of the return: a 1213 has already
                # discarded this savepoint along with the rest of the transaction, so
                # rollback_to_savepoint raises 1305 on top of the real error -- and the outer
                # catch-all then swallows THAT, losing both. There is nothing left to undo.
                raise
            except Exception as e:  # failed-write-ok: reported-elsewhere
                reraise_if_job_timeout(e)
                rollback_to_savepoint(savepoint_name)
                frappe.logger().error(f"Failed to save Chapter {chapter_name}: {str(e)}")
                _record_termination_failure(
                    failures,
                    "Termination: chapter memberships not disabled",
                    f"Chapter {chapter_name} for member {member_name}: {e}\n{frappe.get_traceback()}",
                    f"Chapter membership at {chapter_name} was NOT disabled: the chapter could not be saved",
                )

        # Explicit history update as backup - Chapter.handle_member_changes() hook should have
        # already updated history during save, but this call is idempotent and provides redundancy
        # in case the hook was bypassed or failed silently. Only for chapters that saved: for
        # the others the membership is still enabled, so its history must stay open.
        for update in history_updates:
            if update["chapter_name"] not in saved_chapters:
                continue
            try:
                success = ChapterMembershipHistoryManager.terminate_chapter_membership(
                    member_id=member_name,
                    chapter_name=update["chapter_name"],
                    assignment_type=update["assignment_type"],
                    end_date=leave_date,
                    reason=reason,
                )
                if success:
                    frappe.logger().debug(
                        f"Verified/updated chapter membership history for {member_name} in {update['chapter_name']}"
                    )
                # Note: success=False is expected if hook already terminated it - not an error
            except NON_RESUMABLE_DB_ERRORS:
                raise
            except Exception as e:
                reraise_if_job_timeout(e)
                frappe.logger().error(
                    f"Failed to update chapter membership history for {member_name} in {update['chapter_name']}: {str(e)}"
                )
                _record_termination_failure(
                    failures,
                    "Termination: chapter membership history not updated",
                    f"Member {member_name}, chapter {update['chapter_name']}: {e}\n{frappe.get_traceback()}",
                    f"Chapter membership at {update['chapter_name']} was disabled, but its membership "
                    "history was NOT updated (see Error Log)",
                )

        return memberships_disabled

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to disable chapter memberships for {member_name}: {str(e)}")
        _record_termination_failure(
            failures,
            "Termination: chapter memberships not disabled",
            f"Member {member_name}: {e}\n{frappe.get_traceback()}",
            "Chapter memberships could not be disabled: unexpected error (see Error Log)",
        )
        return 0


def _mark_team_changed(team_name, marked):
    """Update Team.modified before one of its member rows is written directly (#4812).

    Without it a team form that was opened before still saves, and puts the old row back: a
    suspended member would be active again. Now that save gets Frappe's TimestampMismatchError.
    The Team is written first because Team.save locks it before its rows. ``marked`` holds the
    teams this run has done.
    """
    if team_name in marked:
        return
    frappe.db.set_value(
        "Team", team_name, {"modified": now(), "modified_by": frappe.session.user}, update_modified=False
    )
    marked.add(team_name)


def _save_team_or_undo(team_doc):
    """Savepoint (#2517): a save that fails AFTER team_lead was written (e.g. in on_update) must
    not leave the lead changed while the failure says it was not. The error is raised again."""
    savepoint_name = "team_lead_change"
    frappe.db.savepoint(savepoint_name)
    try:
        team_doc.save()
        frappe.db.release_savepoint(savepoint_name)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        rollback_to_savepoint(savepoint_name)
        raise


def _restore_team_lead(member_name, team_name, failures):
    """Save a team without a lead, so that Team.validate takes the restored leader as its lead (#4821).

    The suspension cleared team_lead. While it is empty, the restored leader misses the "Team Lead"
    role, and also the leader profile if the team has no profile of its own.
    """
    from verenigingen.utils.team_role_profile_hooks import lead_access_handled_by_caller

    if frappe.db.get_value("Team", team_name, "team_lead"):
        return
    try:
        with lead_access_handled_by_caller(frappe.db.get_value("Member", member_name, "user")):
            _save_team_or_undo(frappe.get_doc("Team", team_name))
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        _record_termination_failure(
            failures,
            "Termination: team lead not restored",
            f"Team {team_name} for member {member_name}: {e}\n{frappe.get_traceback()}",
            f"Team lead was NOT restored in {team_name} (see Error Log)",
        )


def _suspended_by_a_suspension(notes):
    """Whether the last suspension marker in a row's notes still holds (#4821).

    The notes keep every marker. A row that was restored since then and is inactive again was ended
    by staff, and one whose last marker came from a termination was ended for good.
    """
    _before, marker, after = (notes or "").rpartition(SUSPENSION_TEAM_MARKER)
    return bool(marker) and not _TEAM_SUSPENSION_IS_OVER.search(after)


def note_active_team_place(member_row):
    """Close the suspension marker of a Team Member row that is active: that suspension is over."""
    if member_row.is_active and _suspended_by_a_suspension(member_row.notes):
        append_to_text_field(member_row, "notes", f"{TEAM_RESTORED_NOTE} {today()}")


def _note_ended_team_place(row_name, team_name, marked_teams):
    """Close the marker of a row that is inactive when a new suspension starts: it stays ended."""
    notes = frappe.db.get_value("Team Member", row_name, "notes")
    if not _suspended_by_a_suspension(notes):
        return
    _mark_team_changed(team_name, marked_teams)
    frappe.db.set_value(
        "Team Member", row_name, "notes", f"{notes}\n{TEAM_ENDED_NOTE} {today()}", update_modified=False
    )


def _all_board_seats_ended(user):
    """Whether the member of ``user`` is a volunteer without a live board seat."""
    member = frappe.db.get_value("Member", {"user": user}, "name")
    volunteers = frappe.get_all("Volunteer", filters={"member": member}, pluck="name") if member else []
    return bool(volunteers) and not any(count_live_seats(volunteer) for volunteer in volunteers)


def _save_user_keeping_direct_roles(user_doc):
    """Save a User; saving drops every role that is in none of the user's role profiles (#4821).

    Disabling a user also ends their board seats (#2471). The board role goes with the last seat, so
    it is not put back then. It must be left out here: withdrawing it afterwards saves the user
    again, which drops the other roles. The same for "Team Lead" when no team has the person as lead.
    """
    from verenigingen.services.member.account.user_role_profile_calculator import (
        _direct_roles,
        _restore_direct_roles,
        get_user_role_profiles,
    )

    direct_roles = _direct_roles(user_doc.name, get_user_role_profiles(user_doc.name))
    if "Team Lead" in direct_roles and not frappe.db.exists("Team", {"team_lead": user_doc.name}):
        direct_roles.remove("Team Lead")  # a stale one: no team has this person as lead
    user_doc.save()
    if Roles.CHAPTER_BOARD_MEMBER in direct_roles and _all_board_seats_ended(user_doc.name):
        direct_roles.remove(Roles.CHAPTER_BOARD_MEMBER)
    _restore_direct_roles(user_doc.name, direct_roles)


def _recalculate_team_access(member_name, failures, withdrawing, lead_changed, unwithdrawn=None, teams=()):
    """Recalculate a member's role profile and "Team Lead" role after their team rows changed (#4821).

    The rows are written directly, so Team.on_update does not do it. The same functions are used
    here, so profiles and roles from elsewhere stay.

    ``withdrawing`` (suspension, termination): a disabled account is included, because the
    suspension disables it first, and a staff account is left alone and reported (#3219).
    What was not done goes to ``failures``; it does not undo the change of the team rows.

    ``unwithdrawn`` (a TERMINATION passes a list): a failure to take the roles away is also appended there as
    ``(user, error, teams)``, for ``report_unwithdrawn_access`` to judge once the account is final (a
    disabled account has nothing to protect, so only an account that stays enabled gets a ToDo).
    """
    from verenigingen.services.member.account.user_role_profile_calculator import (
        read_sync_granted_profiles,
        sync_user_role_profile,
        tolerate_failed_withdrawal,
    )
    from verenigingen.utils.team_role_profile_hooks import _sync_team_lead_role, team_lead_role_is_right

    user_email = frappe.db.get_value("Member", member_name, "user")
    if not user_email or not frappe.db.exists("User", user_email):
        return

    protected, cause = user_protection(user_email) if withdrawing else (False, None)
    origin_unknown = read_sync_granted_profiles(user_email) is None
    # Strict: a team or seat that cannot be read must not count as "none"
    result = sync_user_role_profile(
        user_email, dry_run=protected, allow_disabled=withdrawing, strict_reads=True
    )
    problem = None
    staff_note = False  # a staff account left alone is reported by the termination's own ToDo
    if not result.get("success"):
        problem = f"{result.get('error')} (see Error Log)"
    elif protected:
        if result.get("changed") or (lead_changed and not team_lead_role_is_right(user_email)):
            problem = "staff account, left untouched" if cause is None else f"staff check failed: {cause}"
            staff_note = True
    elif lead_changed:
        # Not refused (the person is leaving whatever happens): the failure is judged below
        with tolerate_failed_withdrawal(user_email):
            _sync_team_lead_role(user_email)
        if not team_lead_role_is_right(user_email):
            problem = "the Team Lead role could not be changed (see Error Log)"

    if problem:
        _record_termination_failure(
            failures,
            "Termination: role profile not recalculated after a team change",
            f"User {user_email} (member {member_name}): {problem}",
            f"Roles of {user_email} were NOT recalculated after the change in their teams: {problem}. "
            "Check the roles on the user account by hand.",
        )
        if unwithdrawn is not None and not staff_note:
            unwithdrawn.append((user_email, problem, ", ".join(teams)))
    elif withdrawing and origin_unknown and not protected and failures is not None:
        failures.extend(_profiles_of_unknown_origin(user_email))


def _profiles_of_unknown_origin(user_email):
    """One line per profile that a user without a sync record keeps although nothing gives it now."""
    from verenigingen.services.member.account.user_role_profile_calculator import (
        BUILTIN_PROFILES,
        calculate_user_role_profile_set,
        get_user_role_profiles,
    )

    known = BUILTIN_PROFILES.union(calculate_user_role_profile_set(user_email))
    return [
        f"User {user_email} keeps role profile {profile}. It is not known whether a team gave it: check by hand."
        for profile in get_user_role_profiles(user_email)
        if profile not in known
    ]


def suspend_team_memberships_safe(member_name, termination_date, reason, failures=None, unwithdrawn=None):
    """
    Soft-disable all active team memberships for a suspended/terminated member.

    `unwithdrawn`: only a TERMINATION passes a list. The person is taken off every team and the lead
    field is cleared whatever happens to their rights; when their roles cannot be recalculated, each
    `(user, error, teams)` is appended to it, for `report_unwithdrawn_access` to judge once the account is
    final. Without it (a suspension) the failure goes to `failures`.

    Rows are marked inactive (and stamped with a suspension marker in `notes`)
    rather than deleted, so `restore_team_memberships_safe` can re-enable them on
    unsuspension. Returns the number of memberships affected.

    `failures` (#2517): an optional list the caller passes in. Every membership that was
    NOT suspended, and every team lead that was NOT removed, appends one operator-readable
    line to it (and an Error Log row is written). A non-resumable DB error still
    propagates and never reaches `failures`. The Team Member write is one UPDATE, so a
    failure leaves the row untouched; the Team save (lead removal) runs under a savepoint.
    """
    try:
        if not termination_date:
            termination_date = today()

        teams_affected = 0

        # Get all active team memberships for this member
        # First get the volunteer linked to this member
        volunteer_name = frappe.db.get_value("Volunteer", {"member": member_name}, "name")

        team_memberships = []
        if volunteer_name:
            team_memberships = frappe.get_all(
                "Team Member",
                filters={
                    "volunteer": volunteer_name,
                    "docstatus": ["!=", 2],  # Not cancelled
                },
                fields=["name", "parent", "volunteer", "role"],
                order_by="parent asc",  # one order for everyone: two suspensions can share teams
            )

        marked_teams = set()
        for team_membership in team_memberships:
            try:
                # Team Member is a child table (istable=1, never submittable) so rows are
                # always docstatus=0. We SOFT-disable (not delete) the row so that an
                # unsuspension can restore it — mirroring how user-account suspension
                # toggles `enabled` rather than deleting the User. Already-inactive rows
                # are skipped so we never count or re-stamp them; an old marker is closed.
                if not frappe.db.get_value("Team Member", team_membership.name, "is_active"):
                    _note_ended_team_place(team_membership.name, team_membership.parent, marked_teams)
                    continue

                try:
                    existing_notes = frappe.db.get_value("Team Member", team_membership.name, "notes")
                    suspension_note = f"{SUSPENSION_TEAM_MARKER} Suspended on {termination_date} - {reason}"
                    new_notes = f"{existing_notes}\n{suspension_note}" if existing_notes else suspension_note
                    _mark_team_changed(team_membership.parent, marked_teams)
                    frappe.db.set_value(
                        "Team Member",
                        team_membership.name,
                        {
                            "is_active": 0,
                            "status": "Inactive",
                            "to_date": termination_date,
                            "notes": new_notes,
                        },
                        update_modified=False,
                    )
                    teams_affected += 1
                    frappe.logger().info(
                        f"Suspended team membership for {team_membership.volunteer} in team {team_membership.parent}"
                    )
                except frappe.PermissionError as pe:
                    frappe.logger().error(
                        f"Permission denied for team membership suspension {team_membership.name}: {str(pe)}"
                    )
                    _record_termination_failure(
                        failures,
                        "Termination: team membership not suspended (permission)",
                        f"Team Member {team_membership.name} in {team_membership.parent} for member "
                        f"{member_name}: {pe}\n{frappe.get_traceback()}",
                        f"Team membership in {team_membership.parent} was NOT suspended: permission denied",
                    )
                    continue

            except NON_RESUMABLE_DB_ERRORS:
                raise
            except Exception as e:
                reraise_if_job_timeout(e)
                frappe.logger().error(f"Failed to suspend team membership {team_membership.name}: {str(e)}")
                _record_termination_failure(
                    failures,
                    "Termination: team membership not suspended",
                    f"Team Member {team_membership.name} in {team_membership.parent} for member "
                    f"{member_name}: {e}\n{frappe.get_traceback()}",
                    f"Team membership in {team_membership.parent} was NOT suspended (see Error Log)",
                )

        # Also check if member has any team leadership roles and remove those
        teams_led = []
        from verenigingen.utils.team_role_profile_hooks import lead_access_handled_by_caller

        user_email = frappe.db.get_value("Member", member_name, "user")
        if user_email:
            teams_led = frappe.get_all(
                "Team", filters={"team_lead": user_email}, fields=["name", "team_lead"]
            )

            for team in teams_led:
                try:
                    team_doc = frappe.get_doc("Team", team.name)
                    team_doc.team_lead = None

                    # Add note about leadership change
                    termination_note = f"Team lead removed on {termination_date} - {reason}"
                    if hasattr(team_doc, "description"):
                        if team_doc.description:
                            team_doc.description += f"\n\n{termination_note}"
                        else:
                            team_doc.description = termination_note

                    with lead_access_handled_by_caller(user_email):
                        _save_team_or_undo(team_doc)

                    frappe.logger().info(f"Removed team leadership from team {team.name}")

                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except frappe.PermissionError as pe:
                    frappe.logger().error(
                        f"Permission denied for team leadership update {team.name}: {str(pe)}"
                    )
                    _record_termination_failure(
                        failures,
                        "Termination: team lead not removed (permission)",
                        f"Team {team.name} for member {member_name}: {pe}\n{frappe.get_traceback()}",
                        f"Team lead was NOT removed from {team.name}: permission denied",
                    )
                except Exception as e:
                    reraise_if_job_timeout(e)
                    frappe.logger().error(f"Failed to remove team leadership from {team.name}: {str(e)}")
                    _record_termination_failure(
                        failures,
                        "Termination: team lead not removed",
                        f"Team {team.name} for member {member_name}: {e}\n{frappe.get_traceback()}",
                        f"Team lead was NOT removed from {team.name} (see Error Log)",
                    )

        if teams_affected or teams_led:
            _recalculate_team_access(
                member_name,
                failures,
                withdrawing=True,
                lead_changed=bool(teams_led),
                unwithdrawn=unwithdrawn,
                teams=sorted({m.parent for m in team_memberships} | {t.name for t in teams_led}),
            )

        return teams_affected

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to suspend team memberships for {member_name}: {str(e)}")
        _record_termination_failure(
            failures,
            "Termination: team memberships not suspended",
            f"Member {member_name}: {e}\n{frappe.get_traceback()}",
            "Team memberships could not be suspended: unexpected error (see Error Log)",
        )
        return 0


def _unwithdrawn_detail(user, teams):
    """The sentences a staff ToDo carries for a person whose roles could not be taken away.

    No error text: the exception is in the Error Log. Every value is escaped, the ToDo renders as HTML.
    """
    from frappe.utils import escape_html

    person = f"{escape_html(frappe.db.get_value('User', user, 'full_name') or user)} ({escape_html(user)})"
    where = f" and taken off the team {escape_html(teams)}" if teams else ""
    return (
        f"{person} was terminated{where}, but the roles of their account could not be taken away "
        "and the account is still active. Repair the account, or remove its roles by hand. "
        "The details are in the Error Log."
    )


def _roles_are_still_there(user):
    """Whether the roles of `user` still differ from what their live teams and seats give.

    Judged on the final state: a later step may have taken them away. A recalculation or a check that
    cannot run counts as "still there" (nothing is known to be repaired), and so does a failure to write the
    Error Log for it: staff must get the ToDo. A deadlock, lock wait or job timeout passes through.
    """
    try:
        return _judge_roles_still_there(user)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        return True


def _judge_roles_still_there(user):
    from verenigingen.services.member.account.user_role_profile_calculator import sync_user_role_profile
    from verenigingen.utils.team_role_profile_hooks import team_lead_role_is_right

    result = sync_user_role_profile(user, dry_run=True, allow_disabled=True, strict_reads=True)
    return not result.get("success") or bool(result.get("changed")) or not team_lead_role_is_right(user)


def _take_unwithdrawn_detail(unwithdrawn, user):
    """Remove `user`'s entries from `unwithdrawn` and return their text, for a ToDo that is made anyway."""
    mine = [entry for entry in unwithdrawn or [] if entry[0] == user]
    for entry in mine:
        unwithdrawn.remove(entry)
    return " ".join(_unwithdrawn_detail(entry[0], entry[2]) for entry in mine)


def report_unwithdrawn_access(unwithdrawn, member_name):
    """Tell staff about each person a termination could not take the roles away from, on the FINAL state.

    Called once, after every termination step: the teams are handled before the account is disabled,
    so only now is it known whether the person can still log in, and whether a later step took the
    roles away after all. A ToDo is made only for an account that is still enabled AND still holds
    them (`_roles_are_still_there`); the one a refused staff account already got is not repeated, see
    `_take_unwithdrawn_detail`. A disabled account has nothing to protect: the error line of the
    termination is enough. The ToDo is written in the termination's own transaction, so it exists
    only if the termination does.
    """
    for user in dict.fromkeys(entry[0] for entry in unwithdrawn):
        if frappe.db.get_value("User", user, "enabled") and _roles_are_still_there(user):
            teams = ", ".join(dict.fromkeys(e[2] for e in unwithdrawn if e[0] == user and e[2]))
            _create_staff_todos(member_name, user, _unwithdrawn_detail(user, teams), "Termination")


def restore_team_memberships_safe(member_name, restoration_reason, failures=None):
    """
    Restore team memberships that were soft-disabled by a prior suspension.

    Counterpart to `suspend_team_memberships_safe`. Only re-enables rows that
    carry a suspension marker in their `notes` that still holds (see
    `_suspended_by_a_suspension`), so team rows that were already inactive before
    suspension are left untouched. A row that staff gave another status since then
    (Completed, On Leave) stays as it is, and `failures` says so.
    Returns the number of memberships restored.

    `failures` (#2517): as for `suspend_team_memberships_safe`; a membership that stays
    suspended appends one line to it. The row write is one UPDATE, so a failed row is untouched.
    """
    try:
        volunteer_name = frappe.db.get_value("Volunteer", {"member": member_name}, "name")
        if not volunteer_name:
            return 0

        teams_restored = 0

        suspended_memberships = frappe.get_all(
            "Team Member",
            filters={
                "volunteer": volunteer_name,
                "is_active": 0,
                "notes": ["like", f"%{SUSPENSION_TEAM_MARKER}%"],
                "docstatus": ["!=", 2],
            },
            fields=["name", "parent", "notes", "team_role", "status"],
            order_by="parent asc",  # as in suspend_team_memberships_safe
        )

        marked_teams = set()
        teams_with_restored_leader = []
        for membership in suspended_memberships:
            try:
                if not _suspended_by_a_suspension(membership.notes):
                    continue
                if membership.status != "Inactive":  # the suspension wrote Inactive; staff changed it
                    if failures is not None:
                        failures.append(
                            f"The place in team {membership.parent} was NOT restored: its status is "
                            f"{membership.status}. Change it in the team if it should be active."
                        )
                    continue
                restoration_note = f"{TEAM_RESTORED_NOTE} {today()} - {restoration_reason}"
                new_notes = (
                    f"{membership.notes}\n{restoration_note}" if membership.notes else restoration_note
                )
                _mark_team_changed(membership.parent, marked_teams)
                frappe.db.set_value(
                    "Team Member",
                    membership.name,
                    {
                        "is_active": 1,
                        "status": "Active",
                        "to_date": None,
                        "notes": new_notes,
                    },
                    update_modified=False,
                )
                teams_restored += 1
                if membership.team_role and frappe.db.get_value(
                    "Team Role", membership.team_role, "is_team_leader"
                ):
                    teams_with_restored_leader.append(membership.parent)
                frappe.logger().info(
                    f"Restored team membership for volunteer {volunteer_name} in team {membership.parent}"
                )
            except frappe.PermissionError as pe:
                frappe.logger().error(
                    f"Permission denied for team membership restoration {membership.name}: {str(pe)}"
                )
                _record_termination_failure(
                    failures,
                    "Termination: team membership not restored (permission)",
                    f"Team Member {membership.name} in {membership.parent} for member "
                    f"{member_name}: {pe}\n{frappe.get_traceback()}",
                    f"Team membership in {membership.parent} was NOT restored: permission denied",
                )
                continue
            except NON_RESUMABLE_DB_ERRORS:
                raise
            except Exception as e:
                reraise_if_job_timeout(e)
                frappe.logger().error(f"Failed to restore team membership {membership.name}: {str(e)}")
                _record_termination_failure(
                    failures,
                    "Termination: team membership not restored",
                    f"Team Member {membership.name} in {membership.parent} for member "
                    f"{member_name}: {e}\n{frappe.get_traceback()}",
                    f"Team membership in {membership.parent} was NOT restored (see Error Log)",
                )

        for team_name in teams_with_restored_leader:
            _restore_team_lead(member_name, team_name, failures)

        if teams_restored:
            _recalculate_team_access(
                member_name, failures, withdrawing=False, lead_changed=bool(teams_with_restored_leader)
            )

        return teams_restored

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to restore team memberships for {member_name}: {str(e)}")
        _record_termination_failure(
            failures,
            "Termination: team memberships not restored",
            f"Member {member_name}: {e}\n{frappe.get_traceback()}",
            "Team memberships could not be restored: unexpected error (see Error Log)",
        )
        return 0


def _staff_alert_recipients(excluded_user):
    """Enabled System Users holding Verenigingen Administrator (maintainer ruling, #3219 part 4;
    not System Manager holders), minus the terminated user. A ToDo's ``role`` gates nothing (see held_reversals.treasurer_users), so each
    recipient gets their own allocated ToDo."""
    holders = frappe.get_all(
        "Has Role", filters={"role": Roles.VERENIGINGEN_ADMIN, "parenttype": "User"}, pluck="parent"
    )
    holders = [user for user in holders if user != excluded_user]
    if not holders:
        return []
    return frappe.get_all(
        "User",
        filters={"name": ["in", holders], "enabled": 1, "user_type": "System User"},
        pluck="name",
    )


def _create_staff_todos(member_name, user_email, detail, step):
    """One ToDo per staff recipient, in the caller's transaction. Best effort: a failure to raise it is
    logged, never allowed to undo what the caller decided."""
    try:
        for recipient in _staff_alert_recipients(user_email) or ["Administrator"]:
            todo = frappe.get_doc(
                {
                    "doctype": "ToDo",
                    "description": detail,
                    "priority": "High",
                    "status": "Open",
                    "allocated_to": recipient,
                    "reference_type": "Member",
                    "reference_name": member_name,
                }
            )
            # Security: ignore_permissions is safe here: a system-generated alert for staff, its
            # text built from ids above; the actor is a termination executor who may lack ToDo rights.
            todo.insert(ignore_permissions=True)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.log_error(
            title=f"{step}: staff-account ToDo not created",
            message=f"Member {member_name}, user {user_email}: {e}\n{frappe.get_traceback()}",
        )


def _refuse_staff_deactivation(
    member_name, user_email, failures, cause=None, step="Termination", verb="deactivated", extra_detail=""
):
    """#3219: record a refused (or unclassifiable) user deactivation where a human sees it.

    #3436: a suspension records its refusal the same way, with `step`/`verb` worded for it.

    An Error Log row plus one ToDo per staff recipient; `failures` carries the operator line
    into the termination's own audit trail. The ToDo is best effort: the refusal itself is
    already in force, so a failure to raise it is logged, never allowed to undo the refusal.
    """
    if cause is None:
        title = f"{step}: staff user account NOT {verb}"
        detail = (
            f"User {user_email} (linked to member {member_name}) is a staff account "
            "(Administrator or System Manager). Its roles, role profiles and enabled flag were "
            "left untouched; decide by hand whether the account should be changed."
        )
    else:
        title = f"{step}: user account NOT {verb}, staff check failed"
        detail = (
            f"Could not tell whether {user_email} (linked to member {member_name}) is a staff "
            f"account: {cause}. Failing closed: roles, role profiles and enabled flag were left "
            "untouched; decide by hand whether the account should be changed."
        )
    if extra_detail:
        detail = f"{detail} {extra_detail}"
    _record_termination_failure(
        failures,
        title,
        detail,
        f"User account {user_email} was NOT {verb}: staff account, left untouched (see ToDo)",
    )
    _create_staff_todos(member_name, user_email, detail, step)


def deactivate_user_account_safe(
    member_name, termination_type, reason, suspend_only=False, failures=None, unwithdrawn=None
):
    """
    Deactivate or suspend backend user account for terminated member

    #3219: a staff user (Administrator, or holding System Manager) is NEVER touched -- no
    roles, role profiles or enabled change. The refusal is recorded (Error Log, ToDo for
    staff, a line in `failures`) and False is returned. The same happens, failing closed,
    when the staff check itself errors.
    """
    try:
        # Get the user associated with this member
        user_email = frappe.db.get_value("Member", member_name, "user")
        if not user_email:
            frappe.logger().info(f"No user account found for member {member_name}")
            return True

        # Check if user exists
        if not frappe.db.exists("User", user_email):
            frappe.logger().info(f"User {user_email} does not exist")
            return True

        is_staff, check_error = user_protection(user_email)
        if is_staff:
            # `unwithdrawn` (a termination): the roles that could not be taken away go in THIS ToDo
            _refuse_staff_deactivation(
                member_name,
                user_email,
                failures,
                cause=check_error,
                extra_detail=_take_unwithdrawn_detail(unwithdrawn, user_email),
            )
            return False

        user_doc = frappe.get_doc("User", user_email)

        # Determine action based on termination type and parameter
        disciplinary_types = ["Policy Violation", "Disciplinary Action", "Expulsion"]
        should_disable = termination_type in disciplinary_types and not suspend_only

        if should_disable:
            # Permanent disable for disciplinary actions
            user_doc.enabled = 0
            action_taken = "disabled"
            frappe.logger().info(f"Disabled user account {user_email} due to disciplinary termination")
        else:
            # For voluntary/non-payment, just disable to prevent login but preserve data
            user_doc.enabled = 0
            action_taken = "suspended"
            frappe.logger().info(f"Suspended user account {user_email}")

        # Add termination note to user bio/about
        termination_note = f"Account {action_taken} on {today()} - {reason}"
        append_to_text_field(user_doc, "bio", termination_note)

        # Clear user roles except basic ones for audit trail
        if should_disable and hasattr(user_doc, "roles"):
            # Keep only essential roles for audit purposes
            essential_roles = ["Guest"]
            user_doc.roles = [role for role in user_doc.roles if role.role in essential_roles]

            # #925: the strip above is not enough. User.validate() unconditionally
            # calls populate_role_profile_roles(), which re-derives `roles` from
            # `role_profiles` whenever role_profiles is non-empty -- silently
            # undoing the strip on this very save. Clear the profile too, so the
            # re-derivation has nothing left to restore from (mirrors PR #924's
            # fix shape for the adjacent path: correct the derivation's source,
            # not just its output).
            user_doc.role_profiles = []
            user_doc.role_profile_name = None

        # Save user changes
        # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
        user_result = secure_document_operation(
            operation="save",
            doc=user_doc,
            justification=f"{action_taken.capitalize()} user account {user_email} for member {member_name} - {reason}",
            required_permissions=["User:write"],
        )

        if not user_result.success:
            frappe.log_error(
                f"Failed to {action_taken} user account: {'; '.join(user_result.errors)}",
                "User Account Termination Security",
            )
            return False

        frappe.logger().info(f"Successfully {action_taken} user account {user_email}")
        return True

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to deactivate user account for {member_name}: {str(e)}")
        return False


def reactivate_user_account_safe(member_name, reason):
    """
    Reactivate user account (for appeal reversals)
    """
    try:
        user_email = frappe.db.get_value("Member", member_name, "user")
        if not user_email or not frappe.db.exists("User", user_email):
            return True

        user_doc = frappe.get_doc("User", user_email)
        user_doc.enabled = 1

        # Add reactivation note
        reactivation_note = f"Account reactivated on {today()} - {reason}"
        append_to_text_field(user_doc, "bio", reactivation_note)

        try:
            user_doc.save()
        except frappe.PermissionError as pe:
            frappe.logger().error(f"Permission denied for user reactivation {user_email}: {str(pe)}")
            return False

        # #925 follow-up: a disciplinary deactivation clears role_profiles (see
        # deactivate_user_account_safe), so re-enabling the account alone would
        # restore nothing -- User.populate_role_profile_roles() only re-derives
        # `roles` when role_profiles is non-empty, and it is now empty. Restore
        # the profile the member is CURRENTLY entitled to -- deliberately, NOT
        # the one they held before termination -- because calculate_user_role_profile()
        # reads live organizational state (membership, active volunteer status,
        # board seats), so if e.g. the volunteer record was also terminated in
        # the meantime, this correctly does not hand the volunteer profile back.
        #
        # sync_user_role_profile() REPLACES role_profiles wholesale, same as every
        # other call site: a role granted directly to this account while it was
        # disabled (e.g. an admin hand-appending "Support Team") does not survive
        # this call -- populate_role_profile_roles() drops anything outside the
        # recalculated profile on the same save. Low severity and consistent with
        # the rest of the codebase, but worth knowing before touching this again.
        from verenigingen.services.member.account.user_role_profile_calculator import (
            sync_user_role_profile,
        )

        # No local failure handling here: sync_user_role_profile() already
        # records its own failure via frappe.log_error(title="Role Profile Sync
        # Failed", ...) internally, so logging it again here would only create a
        # second Error Log entry for the same event.
        sync_user_role_profile(user_email)

        frappe.logger().info(f"Reactivated user account {user_email}")
        return True

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to reactivate user account for {member_name}: {str(e)}")
        return False


@owned_by_status_flow("member_suspension")
def suspend_member_safe(
    member_name, suspension_reason, suspension_date=None, suspend_user=True, suspend_teams=True
):
    """
    Suspend a member (temporary, reversible action)
    """
    try:
        if not suspension_date:
            suspension_date = today()

        member = frappe.get_doc("Member", member_name)

        results = {
            "success": True,
            "actions_taken": [],
            "errors": [],
            "member_suspended": False,
            "user_suspended": False,
            "teams_suspended": 0,
        }

        # Check if member is already suspended
        if member.status == "Suspended":
            results["actions_taken"].append(f"Member {member_name} is already suspended")
            return results

        # 1. Update member status to Suspended
        original_status = member.status
        member.status = "Suspended"

        # Add suspension note (include original status for unsuspension reference)
        suspension_note = f"Member suspended on {suspension_date} - Reason: {suspension_reason}\n(Pre-suspension status: {original_status})"
        append_to_text_field(member, "notes", suspension_note)

        try:
            member.save()
        except frappe.TimestampMismatchError:
            # Reload member and retry save once
            member.reload()
            member.status = "Suspended"
            append_to_text_field(member, "notes", suspension_note)
            member.save()
        except frappe.PermissionError as pe:
            results["success"] = False
            results["errors"].append(f"Permission denied for member suspension: {str(pe)}")
            return results

        results["member_suspended"] = True
        results["actions_taken"].append(f"Member status changed from {original_status} to Suspended")

        # 2. Suspend user account if requested
        if suspend_user:
            # Check both the linked user field and for a user with the same email address
            user_from_link = frappe.db.get_value("Member", member_name, "user")
            member_email = frappe.db.get_value("Member", member_name, "email")

            # Try to find user by link field first, then by email
            user_email = None
            if user_from_link and frappe.db.exists("User", user_from_link):
                user_email = user_from_link
            elif member_email and frappe.db.exists("User", member_email):
                user_email = member_email

            # #3436: a staff user is never disabled by a suspension (same guard as #3219);
            # the member and team suspension still proceed.
            is_staff, check_error = user_protection(user_email) if user_email else (False, None)
            if is_staff:
                _refuse_staff_deactivation(
                    member_name,
                    user_email,
                    results["errors"],
                    cause=check_error,
                    step="Suspension",
                    verb="disabled",
                )
            elif user_email:
                user_doc = frappe.get_doc("User", user_email)
                user_doc.enabled = 0

                # Add suspension note to user
                user_suspension_note = f"Account suspended on {suspension_date} - {suspension_reason}"
                append_to_text_field(user_doc, "bio", user_suspension_note)

                try:
                    _save_user_keeping_direct_roles(user_doc)
                except frappe.PermissionError as pe:
                    results["errors"].append(f"Permission denied for user suspension: {str(pe)}")
                    # Continue with other operations even if user suspension fails
                else:
                    # #3564: only a save that went through is a suspension
                    results["user_suspended"] = True
                    results["actions_taken"].append(f"User account suspended ({user_email})")

        # 3. Suspend team memberships if requested
        if suspend_teams:
            teams_suspended = suspend_team_memberships_safe(
                member_name,
                suspension_date,
                f"Member suspended - {suspension_reason}",
                failures=results["errors"],
            )
            results["teams_suspended"] = teams_suspended
            if teams_suspended > 0:
                results["actions_taken"].append(f"Suspended {teams_suspended} team membership(s)")

        frappe.logger().info(f"Successfully suspended member {member_name}")
        return results

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to suspend member {member_name}: {str(e)}")
        return {"success": False, "error": str(e), "actions_taken": [], "errors": [str(e)]}


def partial_failure_errors(results):
    """The lines naming steps NOT done, when `results` is a success that is not the whole job.

    suspend_member_safe / unsuspend_member_safe return success=True with a non-empty
    `errors` when the member changed but a team row (or the user account) did not (#2517).
    Callers must not answer a plain "success" then (#2597). A failed result has its own
    `error`, so it yields [].
    """
    if not results.get("success"):
        return []
    return [str(e) for e in results.get("errors") or []]


@owned_by_status_flow("member_suspension")
def unsuspend_member_safe(member_name, unsuspension_reason, restore_teams=True):
    """
    Unsuspend a member (restore from suspension)
    """
    try:
        member = frappe.get_doc("Member", member_name)

        results = {
            "success": True,
            "actions_taken": [],
            "errors": [],
            "member_unsuspended": False,
            "user_unsuspended": False,
            "teams_restored": 0,
        }

        # Check if member is actually suspended
        if member.status != "Suspended":
            return {
                "success": False,
                "error": f"Member {member_name} is not suspended (current status: {member.status})",
                "actions_taken": [],
                "errors": ["Member is not suspended"],
            }

        # 1. Restore member status
        # Try to extract pre-suspension status from notes (stored during suspension)
        restore_status = "Active"  # Default fallback
        if member.notes and "(Pre-suspension status:" in member.notes:
            import re

            match = re.search(r"\(Pre-suspension status: (\w+)\)", member.notes)
            if match:
                restore_status = match.group(1)
        member.status = restore_status

        # Add unsuspension note
        unsuspension_note = f"Member unsuspended on {today()} - Reason: {unsuspension_reason}"
        append_to_text_field(member, "notes", unsuspension_note)

        try:
            member.save()
        except frappe.TimestampMismatchError:
            # Reload member and retry save once
            member.reload()
            member.status = restore_status
            append_to_text_field(member, "notes", unsuspension_note)
            member.save()
        except frappe.PermissionError as pe:
            results["success"] = False
            results["errors"].append(f"Permission denied for member unsuspension: {str(pe)}")
            return results

        results["member_unsuspended"] = True
        results["actions_taken"].append(f"Member status restored to {restore_status}")

        # 2. Reactivate user account
        # Check both the linked user field and for a user with the same email address
        user_from_link = frappe.db.get_value("Member", member_name, "user")
        member_email = frappe.db.get_value("Member", member_name, "email")

        # Try to find user by link field first, then by email
        user_email = None
        if user_from_link and frappe.db.exists("User", user_from_link):
            user_email = user_from_link
        elif member_email and frappe.db.exists("User", member_email):
            user_email = member_email

        if user_email:
            user_doc = frappe.get_doc("User", user_email)

            # Only reactivate if it was disabled (not if it was disabled for other reasons)
            if not user_doc.enabled:
                user_doc.enabled = 1

                # Add unsuspension note
                user_unsuspension_note = f"Account unsuspended on {today()} - {unsuspension_reason}"
                append_to_text_field(user_doc, "bio", user_unsuspension_note)

                try:
                    _save_user_keeping_direct_roles(user_doc)
                except frappe.PermissionError as pe:
                    results["errors"].append(f"Permission denied for user reactivation: {str(pe)}")
                    # Continue with other operations even if user reactivation fails
                else:
                    # #3564: only a save that went through is a reactivation
                    results["user_unsuspended"] = True
                    results["actions_taken"].append(f"User account reactivated ({user_email})")

        # 3. Restore team memberships that suspension soft-disabled. Suspension
        # records each disabled row with a marker in its `notes`, so this only
        # re-enables rows that suspension itself disabled (not ones that were
        # already inactive beforehand).
        if restore_teams:
            teams_restored = restore_team_memberships_safe(
                member_name, unsuspension_reason, failures=results["errors"]
            )
            results["teams_restored"] = teams_restored
            if teams_restored > 0:
                results["actions_taken"].append(f"Restored {teams_restored} team membership(s)")

        frappe.logger().info(f"Successfully unsuspended member {member_name}")
        return results

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to unsuspend member {member_name}: {str(e)}")
        return {"success": False, "error": str(e), "actions_taken": [], "errors": [str(e)]}


def terminate_volunteer_records_safe(
    member_name, termination_type, termination_date, reason, unwithdrawn=None
):
    """
    Terminate or update volunteer records associated with a member
    """
    try:
        if not termination_date:
            termination_date = today()

        results = {
            "volunteers_terminated": 0,
            "expense_claims_flagged": 0,
            "actions_taken": [],
            "errors": [],
        }

        # Get all volunteer records for this member
        volunteer_records = frappe.get_all(
            "Volunteer",
            filters={"member": member_name},
            fields=["name", "volunteer_name", "status"],
        )

        frappe.logger().info(f"Found {len(volunteer_records)} volunteer record(s) for member {member_name}")

        for volunteer_data in volunteer_records:
            try:
                volunteer_doc = frappe.get_doc("Volunteer", volunteer_data.name)

                # Update volunteer status based on termination type
                disciplinary_types = ["Policy Violation", "Disciplinary Action", "Expulsion"]

                # Close any still-open assignment BEFORE setting the status (#705).
                #
                # Since #705 Volunteer.status is derived from assignments, and the
                # derivation runs in before_save -- so if a terminated volunteer were
                # left holding an assignment row in Active/Paused/On Hold, the save
                # below would compute them straight back to "Active" and quietly undo
                # the termination. Closing the rows first makes the derived value and
                # the value set here agree, which is why no carve-out is needed.
                #
                # EndBoardPositionsOperation and SuspendTeamMembershipsOperation do run
                # earlier in the operation list (termination_execution_service.py), but
                # neither is GUARANTEED to have cleared the seat by the time this runs:
                # end_board_positions is a user-facing checkbox, and
                # end_board_positions_safe() swallows a failure on any single position
                # into a logger call (see its except Exception below). So a Chapter Board
                # Member row can still read is_active=1 here.
                #
                # That does not matter, and the reason is structural rather than
                # incidental: update_status() -- which the save below invokes -- never
                # promotes a volunteer OUT of Inactive, whatever the board/team rows say.
                # See status_derivation_service.py. Do not weaken that rule on the
                # assumption that the earlier operations have already run cleanly.
                for assignment in volunteer_doc.assignment_history or []:
                    if assignment.status in CURRENT_ASSIGNMENT_STATUSES:
                        assignment.status = "Completed"
                        if not assignment.end_date:
                            assignment.end_date = termination_date

                # Update volunteer status (inactive_reason field doesn't exist,
                # so we store the reason in the note field instead)
                volunteer_doc.status = "Inactive"

                # Build termination note with reason
                if termination_type == "Deceased":
                    inactive_reason = "Deceased"
                elif termination_type in disciplinary_types:
                    inactive_reason = f"Member terminated - {termination_type}"
                else:
                    inactive_reason = f"Member terminated - {termination_type}"

                # Add termination note to the note field (not notes - that field doesn't exist)
                # Note: Volunteer DocType only has start_date, not end_date - termination date is recorded in note
                termination_note = f"Volunteer record updated on {termination_date} - {reason}\nInactive reason: {inactive_reason}"
                if volunteer_doc.note:
                    volunteer_doc.note += f"\n\n{termination_note}"
                else:
                    volunteer_doc.note = termination_note

                # Savepoint (#2517): a save that fails AFTER the status row was written (e.g. in
                # on_update) must not leave the volunteer Inactive while the error says it was not.
                savepoint_name = "terminate_volunteer_record"
                frappe.db.savepoint(savepoint_name)
                try:
                    volunteer_doc.save()
                    frappe.db.release_savepoint(savepoint_name)
                except frappe.PermissionError as pe:
                    rollback_to_savepoint(savepoint_name)
                    frappe.logger().error(
                        f"Permission denied for volunteer record termination {volunteer_doc.name}: {str(pe)}"
                    )
                    _record_termination_failure(
                        results["errors"],
                        "Termination: volunteer record not terminated (permission)",
                        f"Volunteer {volunteer_doc.name} for member {member_name}: {pe}\n"
                        f"{frappe.get_traceback()}",
                        f"Volunteer record {volunteer_doc.name} was NOT terminated: permission denied",
                    )
                    continue
                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception as save_error:  # failed-write-ok: reported-elsewhere
                    reraise_if_job_timeout(save_error)
                    rollback_to_savepoint(savepoint_name)
                    _record_termination_failure(
                        results["errors"],
                        "Termination: volunteer record not terminated",
                        f"Volunteer {volunteer_doc.name} for member {member_name}: {save_error}\n"
                        f"{frappe.get_traceback()}",
                        f"Volunteer record {volunteer_doc.name} was NOT terminated: {save_error}",
                    )
                    continue

                results["volunteers_terminated"] += 1
                results["actions_taken"].append(f"Updated volunteer record {volunteer_data.volunteer_name}")

                # Handle pending expense claims via HRMS Expense Claim (linked through employee_id)
                # Note: Volunteer Expense DocType was deprecated in favor of HRMS Expense Claim
                if volunteer_doc.employee_id:
                    # get_all on purpose (#1819): a termination pipeline step that flags the
                    # TERMINATED volunteer's drafts for HR review; the acting staff member's own
                    # claim visibility must not decide which drafts get flagged.
                    pending_claims = frappe.get_all(
                        "Expense Claim",
                        filters={
                            "employee": volunteer_doc.employee_id,
                            "docstatus": 0,  # Draft status
                            "status": ["in", ["Draft", "Unpaid"]],
                        },
                        fields=["name"],
                    )

                    for claim in pending_claims:
                        try:
                            claim_doc = frappe.get_doc("Expense Claim", claim.name)
                            # Add note about volunteer termination - don't auto-reject as this needs HR review
                            termination_note = (
                                f"Note: Associated volunteer terminated on {termination_date} - {reason}"
                            )
                            if claim_doc.remark:
                                claim_doc.remark += f"\n\n{termination_note}"
                            else:
                                claim_doc.remark = termination_note
                            try:
                                claim_doc.save()
                                results["expense_claims_flagged"] += 1
                                results["actions_taken"].append(
                                    f"Flagged expense claim {claim.name} for review"
                                )
                            except frappe.PermissionError as pe:
                                results["errors"].append(
                                    f"Permission denied for expense claim update {claim.name}: {str(pe)}"
                                )
                        except NON_RESUMABLE_DB_ERRORS:
                            raise
                        except Exception as claim_error:
                            reraise_if_job_timeout(claim_error)
                            results["errors"].append(
                                f"Failed to flag expense claim {claim.name}: {str(claim_error)}"
                            )

            except NON_RESUMABLE_DB_ERRORS:
                raise
            except Exception as volunteer_error:
                reraise_if_job_timeout(volunteer_error)
                results["errors"].append(
                    f"Failed to update volunteer record {volunteer_data.name}: {str(volunteer_error)}"
                )

        frappe.logger().info(
            f"Terminated {results['volunteers_terminated']} volunteer record(s) for member {member_name}"
        )

        # #692: withdraw the now-stale "Verenigingen Volunteer" role profile.
        #
        # termination_execution_service.py runs DeactivateUserAccountOperation
        # BEFORE this operation, so by the time the volunteer record above went
        # Inactive, the user is already disabled. sync_user_role_profile()
        # normally refuses to touch a disabled user (deliberately -- see its
        # docstring), which left every terminated volunteer holding the
        # "Verenigingen Volunteer" profile indefinitely, regardless of
        # termination_type. allow_disabled=True opts into the sync here
        # specifically: it can only downgrade the profile (the volunteer
        # record is Inactive, so calculate_user_role_profile() can no longer
        # return PROFILE_VOLUNTEER for this user), and it never provisions the
        # Employee record that would force the account back on.
        if results["volunteers_terminated"] > 0:
            user_email = frappe.db.get_value("Member", member_name, "user")
            if user_email:
                from verenigingen.services.member.account.user_role_profile_calculator import (
                    sync_user_role_profile,
                )

                # #3219: the sync REPLACES role_profiles and User.validate re-derives roles from
                # them, so it must not run for a staff user (whose deactivation was refused), nor
                # when the staff check itself errors (fail closed).
                skip_sync, skip_cause = user_protection(user_email)
                if skip_sync:
                    _record_termination_failure(
                        results["errors"],
                        "Termination: staff user role profile NOT recalculated",
                        f"User {user_email} (member {member_name}): role profile sync skipped, "
                        f"{'staff account' if skip_cause is None else f'staff check failed: {skip_cause}'}.",
                        f"Role profile of {user_email} was NOT recalculated: staff account, left untouched",
                    )
                    return results

                # #2597: a RAISE here used to reach the outer handler, which discards `results`
                # and returns volunteers_terminated=0 although the volunteers above were already
                # saved Inactive. Report it like a success=False return and keep the count.
                try:
                    sync_result = sync_user_role_profile(user_email, allow_disabled=True)
                except NON_RESUMABLE_DB_ERRORS:
                    raise
                except Exception as sync_error:
                    reraise_if_job_timeout(sync_error)
                    sync_result = {"success": False, "error": str(sync_error)}
                if sync_result.get("changed"):
                    results["actions_taken"].append(
                        f"Updated role profile for {user_email}: "
                        f"{sync_result.get('old_profile')} -> {sync_result.get('new_profile')}"
                    )
                elif not sync_result.get("success"):
                    results["errors"].append(
                        f"Failed to recalculate role profile for {user_email}: {sync_result.get('error')}"
                    )
                    if unwithdrawn is not None:  # a termination: judged with the others at the end
                        unwithdrawn.append((user_email, sync_result.get("error"), ""))

        return results

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to terminate volunteer records for {member_name}: {str(e)}")
        return {
            "volunteers_terminated": 0,
            "expense_claims_flagged": 0,
            "actions_taken": [],
            "errors": [str(e)],
        }


def terminate_employee_records_safe(member_name, termination_type, termination_date, reason):
    """
    Terminate or update employee records associated with a member
    """
    try:
        if not termination_date:
            termination_date = today()

        results = {"employees_terminated": 0, "actions_taken": [], "errors": []}

        # Get user email to find employee records
        user_email = frappe.db.get_value("Member", member_name, "user")

        # #3219 (ruling part 3): ERPNext's Employee.update_user_status disables the linked User
        # when the Employee leaves, so a protected user's Employee is left as it is.
        if user_email:
            protected, check_error = user_protection(user_email)
            if protected:
                _record_termination_failure(
                    results["errors"],
                    "Termination: staff user's Employee record NOT updated",
                    f"User {user_email} (member {member_name}): Employee step skipped, "
                    f"{'staff account' if check_error is None else f'staff check failed: {check_error}'}.",
                    f"Employee record of {user_email} was NOT updated: staff account, left untouched",
                )
                return results

        # Method 1: Find employee records linked via user_id - enhanced detection
        employee_records = []
        if user_email:
            # Try user_id field first
            employee_records = frappe.get_all(
                "Employee",
                filters={"user_id": user_email, "status": ["in", ["Active", "On Leave"]]},
                fields=["name", "employee_name", "status", "relieving_date"],
            )

            # If no results with user_id, try alternative field names
            if not employee_records:
                # Try with personal_email field
                employee_records = frappe.get_all(
                    "Employee",
                    filters={"personal_email": user_email, "status": ["in", ["Active", "On Leave"]]},
                    fields=["name", "employee_name", "status", "relieving_date"],
                )

                # Try with company_email field
                if not employee_records:
                    employee_records = frappe.get_all(
                        "Employee",
                        filters={"company_email": user_email, "status": ["in", ["Active", "On Leave"]]},
                        fields=["name", "employee_name", "status", "relieving_date"],
                    )

        # Method 2: Check direct employee link from Member doctype
        direct_employee_link = frappe.db.get_value("Member", member_name, "employee")
        if direct_employee_link and frappe.db.exists("Employee", direct_employee_link):
            employee_status = frappe.db.get_value("Employee", direct_employee_link, "status")
            if employee_status in ["Active", "On Leave"]:
                # Check if this employee is already in the list to avoid duplicates
                already_included = any(emp.name == direct_employee_link for emp in employee_records)
                if not already_included:
                    direct_employee = frappe.get_doc("Employee", direct_employee_link)
                    # Must be a frappe._dict (not a plain dict): the rows from
                    # frappe.get_all above are _dicts and the loop below uses
                    # attribute access (employee_data.name). A plain dict would
                    # raise "'dict' object has no attribute 'name'", silently
                    # leaving a directly-linked employee un-terminated.
                    employee_records.append(
                        frappe._dict(
                            {
                                "name": direct_employee.name,
                                "employee_name": direct_employee.employee_name,
                                "status": direct_employee.status,
                                "relieving_date": getattr(direct_employee, "relieving_date", None),
                            }
                        )
                    )

        frappe.logger().info(
            f"Found {len(employee_records)} active employee record(s) for member {member_name}"
        )

        for employee_data in employee_records:
            try:
                employee_doc = frappe.get_doc("Employee", employee_data.name)

                # Update employee status based on termination type
                if termination_type == "Deceased":
                    employee_doc.status = "Left"
                    employee_doc.relieving_date = termination_date
                    employee_doc.reason_for_leaving = "Deceased"
                elif termination_type in ["Policy Violation", "Disciplinary Action", "Expulsion"]:
                    employee_doc.status = "Left"
                    employee_doc.relieving_date = termination_date
                    employee_doc.reason_for_leaving = "Quit"
                else:
                    employee_doc.status = "Left"
                    employee_doc.relieving_date = termination_date
                    employee_doc.reason_for_leaving = "Resignation"

                # Add termination note to remarks
                termination_note = (
                    f"Employee record updated on {termination_date} due to member termination - {reason}"
                )
                append_to_text_field(employee_doc, "remarks", termination_note)

                try:
                    employee_doc.save()
                except frappe.PermissionError as pe:
                    results["errors"].append(
                        f"Permission denied for employee record termination {employee_doc.name}: {str(pe)}"
                    )
                    continue

                results["employees_terminated"] += 1
                results["actions_taken"].append(f"Updated employee record {employee_data.employee_name}")

            except NON_RESUMABLE_DB_ERRORS:
                raise
            except Exception as employee_error:
                reraise_if_job_timeout(employee_error)
                results["errors"].append(
                    f"Failed to update employee record {employee_data.name}: {str(employee_error)}"
                )

        frappe.logger().info(
            f"Terminated {results['employees_terminated']} employee record(s) for member {member_name}"
        )
        return results

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"Failed to terminate employee records for {member_name}: {str(e)}")
        return {"employees_terminated": 0, "actions_taken": [], "errors": [str(e)]}


def get_member_suspension_status(member_name):
    """
    Get current suspension status of a member
    """
    try:
        member = frappe.get_doc("Member", member_name)

        is_suspended = member.status == "Suspended"

        # Get user account status
        user_suspended = False
        user_email = frappe.db.get_value("Member", member_name, "user")
        if user_email and frappe.db.exists("User", user_email):
            user_doc = frappe.get_doc("User", user_email)
            user_suspended = not user_doc.enabled

        # Check for active team memberships
        active_teams = 0
        if user_email:
            # Get volunteer linked to the user/member
            volunteer_name = frappe.db.get_value("Volunteer", {"user": user_email}, "name")
            if volunteer_name:
                active_teams = frappe.db.count("Team Member", {"volunteer": volunteer_name, "docstatus": 1})

        # Extract pre-suspension status from notes if available
        pre_suspension_status = None
        if is_suspended and member.notes and "(Pre-suspension status:" in member.notes:
            import re

            match = re.search(r"\(Pre-suspension status: (\w+)\)", member.notes)
            if match:
                pre_suspension_status = match.group(1)

        return {
            "is_suspended": is_suspended,
            "member_status": member.status,
            "user_suspended": user_suspended,
            "active_teams": active_teams,
            "pre_suspension_status": pre_suspension_status,
            "can_unsuspend": is_suspended,
        }

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.logger().error(f"Failed to get suspension status for {member_name}: {str(e)}")
        return {"error": str(e), "is_suspended": False, "can_unsuspend": False}
