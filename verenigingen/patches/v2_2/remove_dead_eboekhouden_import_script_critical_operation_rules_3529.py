# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rules for the deleted eBoekhouden import repair script (#3529).

`scripts/api_maintenance/fix_eboekhouden_import_comprehensive.py` patched a module path that no
longer exists and is deleted. Its three functions were the only definitions of these rule names.
Their fixture rows are deleted too; COR is excluded from the `fixtures` hook, so `bench migrate`
never prunes rows already imported into existing sites and this patch does. The rule name equals
the bare function name (autoname `field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "fix_existing_records",
    "fix_import_code_comprehensive",
    "restart_required",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
