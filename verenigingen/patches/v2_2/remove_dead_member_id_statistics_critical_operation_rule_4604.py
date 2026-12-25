# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule row that older sites still carry for
`get_member_id_statistics`, whose only function (member_id_manager.py, the
Member Counter page's statistics endpoint) was deleted in #4604.

Only that one row. The rows for `get_next_member_id_preview` and
`reset_member_id_counter` are matched by BARE function name and are SHARED with
the surviving copies in member_utils.py, so they must stay.

COR is excluded from the `fixtures` hook, so `bench migrate` never prunes rows
already imported into existing sites; the rule name equals the bare function
name (autoname `field:operation_name`). Exact-name delete only: no LIKE.

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = ["get_member_id_statistics"]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
