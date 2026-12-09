# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rules of the deleted e-Boekhouden workspace scripts (#3621).

`scripts/fix_eboekhouden_workspace.py`, `scripts/api_maintenance/fix_workspace.py` and
`scripts/debug/check_eboekhouden_workspace.py` read a workspace JSON that no longer exists;
the maintainer ruled them deleted (2026-12-02).

Because COR is deliberately excluded from the `fixtures` hook, `bench migrate`
never prunes rows already imported into existing sites; removing the rule from
the fixture file alone does not delete the imported record, so this patch does.
The rule name equals the bare function name (autoname `field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the
test transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "install_eboekhouden_workspace",
    "verify_workspace_links",
    "fix_eboekhouden_workspace",
    "check_eboekhouden_workspace",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
