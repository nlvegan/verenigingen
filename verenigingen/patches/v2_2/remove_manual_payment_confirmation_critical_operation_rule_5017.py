# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule of `manual_payment_confirmation`. That function
marked a donation as paid without a booking, nothing called it, and #5017 deleted it.

COR is excluded from the `fixtures` hook, so `bench migrate` never prunes rows
already imported into existing sites; the rule name equals the bare function
name (autoname `field:operation_name`). Exact-name delete only: no LIKE.

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULE = "manual_payment_confirmation"


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    if frappe.db.exists("Critical Operation Rule", DEAD_RULE):
        frappe.delete_doc("Critical Operation Rule", DEAD_RULE, ignore_permissions=True, force=True)
