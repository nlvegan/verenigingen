# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule for the deleted robust_cleanup_all_imported_data (#4279).

Deleting scripts/cleanup/robust_cleanup_all_data.py removed the only definition of that
function. Its fixture row is deleted too; Critical Operation Rule is excluded from the
`fixtures` hook, so `bench migrate` never prunes rows already imported into existing
sites and this patch does. The rule name equals the bare function name (autoname
`field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the test
transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "robust_cleanup_all_imported_data",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
