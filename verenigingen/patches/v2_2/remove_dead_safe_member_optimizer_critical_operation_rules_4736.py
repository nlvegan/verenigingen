# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule rows that older sites still carry for the three
endpoints of safe_member_optimizer.py, which was deleted in #4736. No other function
in the app has one of these names (rules match on the bare function name).

COR is excluded from the `fixtures` hook, so `bench migrate` never prunes rows already
imported into existing sites. Exact-name delete only: no LIKE.

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = ["clear_optimization_caches", "enable_safe_optimization", "get_optimization_stats"]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
