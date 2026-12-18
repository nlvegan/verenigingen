# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rules for the deleted manual debug test scripts (#1080).

Deleting 12 non-TestCase `test_*.py` scripts under scripts/ removed the only definitions of
five rule names. Their fixture rows are deleted too; COR is excluded from the `fixtures` hook, so
`bench migrate` never prunes rows already imported into existing sites and this patch does. The
rule name equals the bare function name (autoname `field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "run_integration_test",
    "test_expense_mixin_build_method",
    "test_invoice_auto_submit",
    "test_member_incremental_update",
    "test_member_payment_history",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
