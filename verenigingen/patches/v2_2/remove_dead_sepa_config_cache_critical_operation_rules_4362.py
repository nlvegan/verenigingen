# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rules for the deleted SEPA config cache endpoints (#4362).

`clear_sepa_config_cache` and `get_sepa_config_cache_info` were deleted together with the
SEPAConfigManager cache, so no function carries either name. COR is excluded from the
`fixtures` hook, so `bench migrate` never prunes rows already imported into existing
sites; deleting the fixture rows alone leaves them, so this patch does. The rule name
equals the bare function name (autoname `field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "clear_sepa_config_cache",
    "get_sepa_config_cache_info",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
