# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rules whose only defining function lived in a standalone script
deleted for #3883 (scripts/debug/debug_*.py, scripts/setup/add_*/create_chapter_dashboard.py,
scripts/migration/manual_employee_creation.py, scripts/monitoring|performance baselines,
scripts/performance_benchmark.py). Nothing under verenigingen/ defines these names any more.

COR is excluded from the `fixtures` hook, so `bench migrate` never prunes rows already imported
into existing sites; removing the rows from the fixture file alone deletes nothing, so this
patch does. The rule name equals the bare function name (autoname `field:operation_name`).

No explicit commit: the patch runner commits, and a commit here would escape the test
transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "add_chapter_specific_chart",
    "add_expense_number_cards",
    "check_volunteer_employee_status",
    "create_chapter_dashboard",
    "create_employees_for_all_volunteers",
    "debug_current_user_volunteer_lookup",
    "debug_dashboard_access",
    "debug_jantje_chapter_assignment",
    "establish_performance_baseline",
    "establish_performance_baselines",
    "get_member_list",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
