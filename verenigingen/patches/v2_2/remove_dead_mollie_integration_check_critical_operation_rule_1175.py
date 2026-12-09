# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule for the deleted Mollie integration check (#1175).

`verenigingen_payments/mollie/tests/mollie_integration_check.py` was deleted (it exercised the
wrong class and could not run). Its one function, `run_mollie_integration_test`, was the only
definition of this rule name. The fixture row is deleted too; COR is excluded from the `fixtures`
hook, so `bench migrate` never prunes rows already imported into existing sites and this patch
does. The rule name equals the bare function name (autoname `field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = ["run_mollie_integration_test"]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
