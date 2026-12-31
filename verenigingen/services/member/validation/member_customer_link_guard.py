"""
Who may change the Customer (`customer`) a Member is linked to.

The link decides which Customer record stands for the member: its invoices, and which Customer the
people who may see the member can look up. A saved change of it (set, re-point or clear) is
therefore for users who read Customer records in full, which the Customer permission rows decide.
Judged on the STORED value, never on the document sent. For anyone else, a different Customer
or a Customer on an empty link is refused; an empty value over a stored link is the shape of a
form loaded before the link existed, so the stored link is kept and the save goes through.

Not affected: a new Member, a save that leaves the link as stored, a save the app itself makes
without permission checks, and the app's own writers that set the link directly (`db_set`) when
they create or adopt a Customer for a member.
"""

import frappe
from frappe import _


def validate_customer_link_change(member):
    previous = member.get_doc_before_save()
    if not previous or (member.get("customer") or None) == (previous.get("customer") or None):
        return
    if member.flags.ignore_permissions:
        return
    from verenigingen.permissions import _looks_up_by_select_only

    if not _looks_up_by_select_only("Customer", frappe.session.user):
        return
    if not member.get("customer"):
        # A form loaded before the Customer was linked sends an empty value; the user did not
        # ask for anything. Keep the stored link instead of refusing the whole save.
        member.customer = previous.get("customer")
        return
    frappe.throw(
        _("Only staff can change the Customer record linked to a member."),
        frappe.PermissionError,
    )
