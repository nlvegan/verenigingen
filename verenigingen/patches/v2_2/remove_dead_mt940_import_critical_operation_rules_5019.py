# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule rows that older sites still carry for the own import of the page
/mt940_import and for its debug functions. They no longer exist (#5019; rules match on the bare function name).

COR is excluded from the `fixtures` hook, so `bench migrate` never prunes rows already
imported into existing sites. Exact-name delete only: no LIKE.

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = (
    "import_mt940_improved",
    "debug_mt940_import",
    "debug_mt940_import_detailed",
    "debug_mt940_import_improved",
    "debug_mt940_transaction_creation",
    "test_mt940_extraction",
)


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return
    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
