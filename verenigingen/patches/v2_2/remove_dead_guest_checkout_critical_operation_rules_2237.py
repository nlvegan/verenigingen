# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rules of the deleted guest Mollie checkout endpoints (#2237).

The unrouted ``mollie_checkout`` page, its ``get_payment_status_only`` endpoint and the guest
``hooks.api.initiate_payment`` endpoint had no caller and were deleted (maintainer ruling
2026-12-01). ``initiate_payment`` survives only as ``PaymentHook.initiate_payment``, which is not
whitelisted and so never consults a rule.

Because COR is deliberately excluded from the `fixtures` hook, `bench migrate` never prunes rows
already imported into existing sites; removing the rules from the fixture file alone does not
delete the imported records, so this patch does. The rule name equals the bare function name
(autoname `field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the test
transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "get_payment_status_only",
    "initiate_payment",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
