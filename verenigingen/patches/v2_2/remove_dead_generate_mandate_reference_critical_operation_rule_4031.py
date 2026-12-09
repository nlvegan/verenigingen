# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule for `generate_mandate_reference` (#4031).

The whitelisted `member_utils` copy went in #3913 and the manager method it resolved to
in #4031 (every new mandate_id now comes from the one locked allocator,
`sepa_mandate_identity_service.generate_mandate_id`), so no function carries the name.
COR is excluded from the `fixtures` hook, so `bench migrate` never prunes rows already
imported into existing sites; deleting the fixture row alone leaves them, so this patch
does. The rule name equals the bare function name (autoname `field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "generate_mandate_reference",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
