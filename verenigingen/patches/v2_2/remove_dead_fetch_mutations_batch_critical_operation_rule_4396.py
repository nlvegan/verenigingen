# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule for `fetch_mutations_batch` (#4396).

The whitelisted endpoint, the `fetch_all_mutations_by_range` loop it drove and the
`fetch_mutation_by_id` probe under that were a testing aid with no caller outside their own
unit tests (no desk script, scheduler, doc or import used them), and the probe read every
failure as "not found" (#4396). All three are deleted. COR is excluded from the `fixtures`
hook, so `bench migrate` never prunes rows already imported into existing sites; deleting
the fixture row alone leaves them, so this patch does. The rule name equals the bare
function name (autoname `field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "fetch_mutations_batch",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
