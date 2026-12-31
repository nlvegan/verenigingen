"""Give memberships that were cancelled with the form's Cancel button status Cancelled (#4855).

The button cancelled the document (docstatus 2) and left the status as it was, mostly Active. The rule is the
one of Membership.set_status: docstatus 2 is Cancelled. Only the status changes: `modified` stays, and no
cancellation date is made up. Idempotent.
"""

import frappe


def execute():
    # `<=>` also finds a row without a status.
    frappe.db.sql(
        "UPDATE `tabMembership` SET status = 'Cancelled' WHERE docstatus = 2 AND NOT status <=> 'Cancelled'"
    )
