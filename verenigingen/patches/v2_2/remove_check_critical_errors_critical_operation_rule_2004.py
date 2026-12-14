# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule for the deleted `check_critical_errors` endpoint (#2004).

The endpoint had no caller (no scheduler hook, no JS, no Scheduled Job Type); the maintainer
ruled it deleted (2026-12-03).

COR is deliberately excluded from the `fixtures` hook, so `bench migrate` never prunes rows
already imported into existing sites; removing the rule from the fixture file alone does not
delete the imported record, so this patch does. The rule name equals the bare function name.

No explicit commit: the patch runner commits.
"""

import frappe

DEAD_RULES = [
    "check_critical_errors",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
