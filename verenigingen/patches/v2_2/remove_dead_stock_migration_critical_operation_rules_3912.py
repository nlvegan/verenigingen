# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rules for the two whitelisted functions of the deleted
`utils/migration/stock_migration.py` (#3912): `migrate_stock_transactions_standalone` and
`test_eboekhouden_product_data`. The live twin `stock_migration_fixed.py` defines neither.

Because COR is deliberately excluded from the `fixtures` hook, `bench migrate` never prunes
rows already imported into existing sites; removing the rules from the fixture file alone does
not delete the imported records, so this patch does. The rule name equals the bare function
name (autoname `field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the test
transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "migrate_stock_transactions_standalone",
    "test_eboekhouden_product_data",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
