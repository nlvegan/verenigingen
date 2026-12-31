"""Checks before a Mollie payment is booked: refuse before the first write, so nothing is left half booked.

Booking a payment is several documents in a row (Bank Transaction, then Payment Entry). A refusal at the second
one would leave the first, submitted. Each function here raises, and writes nothing itself (an Error Log row aside).
"""

import frappe
from frappe import _

from verenigingen.utils.secure_operations import follow_on_ignore_permissions
from verenigingen.utils.service_user import require_service_user

WEBHOOK_USER = ("Verenigingen Payments Settings", "webhook_user", "Mollie payments page")


def customer_of_payer(member_name: str) -> str:
    """The customer the payment is booked on; refuses a member without one."""
    customer = frappe.db.get_value("Member", member_name, "customer")
    if not customer:
        frappe.throw(_("Member {0} has no linked Customer record").format(member_name))
    return customer


def refuse_unless_payer_invoice(invoice_name, customer: str) -> None:
    """The invoice must be submitted and be billed to `customer`, the customer of the member who paid.

    It is the customer that is compared, not the member on the invoice: a customer can be shared (a parent or
    partner who pays for more than one member), and the payer may then pay each invoice of that customer.
    """
    # A name only: a dict or list would be read as a filter
    invoice = isinstance(invoice_name, str) and frappe.db.get_value(
        "Sales Invoice", invoice_name, ["customer", "docstatus"], as_dict=True
    )
    if not (invoice and invoice.docstatus == 1 and invoice.customer == customer):
        frappe.throw(
            _(
                "Invoice {0} cannot be used for this payment: it must be a submitted invoice of the payer"
            ).format(invoice_name)
        )


def refuse_unless_user_may_book(invoice_name: str | None = None) -> None:
    """The acting user must be able to finish the Payment Entry, on `invoice_name` if there is one."""
    from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

    may_create = frappe.has_permission("Payment Entry", "create")
    authorised = follow_on_ignore_permissions()  # True only inside authorised_follow_on_steps (#1930)
    if not authorised and not (may_create and frappe.has_permission("Payment Entry", "submit")):
        frappe.throw(_("You may not book this payment"), frappe.PermissionError)
    # Asks the right to read the Mollie settings, and that there is an account to book on
    get_mollie_config().get_clearing_account()
    if not invoice_name:
        return
    # ERPNext asks the acting user for read on the invoice, whatever ignore_permissions says
    if not frappe.has_permission("Sales Invoice", "read", invoice_name):
        frappe.throw(_("You may not read invoice {0}").format(invoice_name), frappe.PermissionError)
    if not may_create:
        # Then the webhook user makes the proposal (see payment_entry_creation_service)
        user = require_service_user(*WEBHOOK_USER)
        if not (
            frappe.has_permission("Payment Entry", "create", user=user)
            and frappe.has_permission("Sales Invoice", "read", invoice_name, user=user)
        ):
            frappe.throw(
                _("User {0} may not book on invoice {1}").format(user, invoice_name), frappe.PermissionError
            )


def refuse_unless_user_may_read_new_invoice(member_name: str, customer: str, company: str) -> None:
    """Before an invoice is MADE for the payment: would the acting user be able to read it afterwards?"""
    unsaved = frappe.get_doc(
        {"doctype": "Sales Invoice", "customer": customer, "company": company, "member": member_name}
    )
    if not frappe.has_permission("Sales Invoice", "read", unsaved):
        frappe.throw(_("You may not read the invoices of this member"), frappe.PermissionError)
