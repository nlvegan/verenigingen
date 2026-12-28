import frappe
from frappe.utils import flt

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, reraise_if_connection_lost
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout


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
        reraise_if_connection_lost(e)
        # Log error but don't block payment submission
        frappe.log_error(f"Failed to send payment notification: {str(e)}", "Payment Notification Error")


def check_and_resolve_payment_retries(payment_entry, member):
    """Resolve the open retries of the invoices this payment settled in full.

    A partial payment leaves the retry as it is: the rest is still to be collected (#4741).
    """

    # Find open payment retries for this member
    open_retries = frappe.get_all(
        "SEPA Payment Retry",
        filters={"member": member, "status": ["in", ["Scheduled", "Failed", "Pending"]]},
        fields=["name", "invoice", "original_amount"],
    )

    for retry in open_retries:
        # Check if this payment is for the same invoice
        if payment_entry.references:
            for ref in payment_entry.references:
                if ref.reference_doctype == "Sales Invoice" and ref.reference_name == retry.invoice:
                    outstanding = frappe.db.get_value("Sales Invoice", retry.invoice, "outstanding_amount")
                    if flt(outstanding, 2) > 0:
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
