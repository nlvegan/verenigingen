# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule row of ``get_recent_error_logs``: the endpoint was deleted and its
row dropped from the fixture file.

COR is excluded from the `fixtures` hook, so `bench migrate` never prunes rows already imported into
existing sites; the rule name equals the bare function name (autoname `field:operation_name`).
Exact-name delete only, so a live rule can never be matched.

No explicit commit: the patch runner commits, and a commit here would escape the test transaction.
"""

import frappe

DEAD_RULES = ["get_recent_error_logs"]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
