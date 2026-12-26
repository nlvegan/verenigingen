# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rules of `create_missing_sepa_mandates` and
`fix_specific_member_sepa_mandate`. Both made an active SEPA mandate without the
member's consent, nothing called them, and #4878 deleted them.

COR is excluded from the `fixtures` hook, so `bench migrate` never prunes rows
already imported into existing sites; the rule name equals the bare function
name (autoname `field:operation_name`). Exact-name delete only: no LIKE.

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = ["create_missing_sepa_mandates", "fix_specific_member_sepa_mandate"]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
