import re

import frappe
from frappe import _
from frappe.utils import flt, formatdate

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.utils.payment_retry import batches_that_may_also_collect


def on_payment_submit(doc, method):
    """Handle payment submission and send notifications"""
    try:
        # Check if this is a member payment
        if doc.party_type == "Customer" and doc.paid_amount > 0:
            # Check if this payment is for a member
            member = frappe.db.get_value("Member", {"customer": doc.party}, "name")

            if member:
                # Send payment success notification
                from verenigingen.verenigingen_payments.utils.sepa_notifications import (
                    SEPAMandateNotificationManager,
                )

                notification_manager = SEPAMandateNotificationManager()
                notification_manager.send_payment_success_notification(doc)

                # Check if this resolves any failed payment retries
                check_and_resolve_payment_retries(doc, member)

    except NON_RESUMABLE_DB_ERRORS:
        # 1213/1205: the transaction is dead or half-applied; propagate (#4114)
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        # Log error but don't block payment submission
        frappe.log_error(f"Failed to send payment notification: {str(e)}", "Payment Notification Error")


def check_and_resolve_payment_retries(payment_entry, member):
    """Resolve the open retries of the invoices this payment settled in full.

    A partial payment leaves the retry as it is: the rest is still to be collected (#4741).
    A retry with status Error also stays open while a batch may collect the invoice as well (#4997).
    """

    # Find open payment retries for this member
    open_retries = frappe.get_all(
        "SEPA Payment Retry",
        filters={"member": member, "status": ["in", ["Scheduled", "Failed", "Pending", "Error"]]},
        fields=["name", "invoice", "original_amount", "status"],
    )

    for retry in open_retries:
        # Check if this payment is for the same invoice
        if payment_entry.references:
            for ref in payment_entry.references:
                if ref.reference_doctype == "Sales Invoice" and ref.reference_name == retry.invoice:
                    outstanding = frappe.db.get_value("Sales Invoice", retry.invoice, "outstanding_amount")
                    if flt(outstanding, 2) > 0:
                        break

                    if retry.status == "Error":
                        batches = batches_that_may_also_collect(retry.invoice, payment_entry.name)
                        if batches:
                            _tell_staff_of_a_possible_second_payment(retry.name, payment_entry, batches)
                            break

                    # Mark retry as resolved
                    retry_doc = frappe.get_doc("SEPA Payment Retry", retry.name)
                    retry_doc.status = "Resolved"

                    # Add resolution details to retry log (resolution fields don't exist on DocType)
                    retry_doc.append(
                        "retry_log",
                        {
                            "attempt_date": frappe.utils.now_datetime(),
                            "reason_code": "SUCCESS",
                            "reason_message": f"Payment received via {payment_entry.mode_of_payment} on {payment_entry.posting_date}",
                            "payment_reference": payment_entry.name,
                        },
                    )

                    # Security: Hook-triggered update from payment submission - system operation
                    retry_doc.save(ignore_permissions=True)

                    # Update the sales invoice status if needed
                    invoice = frappe.get_doc("Sales Invoice", retry.invoice)
                    if invoice.outstanding_amount == 0:
                        frappe.db.set_value("Sales Invoice", retry.invoice, "status", "Paid")

                    break


def _tell_staff_of_a_possible_second_payment(retry_name, payment_entry, batches):
    """Add one line to "Last Error" of a retry that stays open, once per payment (#4997)."""
    retry_doc = frappe.get_doc("SEPA Payment Retry", retry_name)
    known = retry_doc.last_error or ""
    if re.search(rf"(?<![\w-]){re.escape(payment_entry.name)}(?![\w-])", known):
        return
    line = _(
        "The invoice was paid on {0} with {1}. Direct Debit Batch {2} may collect it as well: check with the "
        "bank, and refund the member if both payments arrive."
    ).format(formatdate(payment_entry.posting_date), payment_entry.name, ", ".join(batches))
    retry_doc.last_error = f"{known}\n{line}".strip()
    # Hook-triggered update from payment submission, as in check_and_resolve_payment_retries
    retry_doc.save(ignore_permissions=True)
