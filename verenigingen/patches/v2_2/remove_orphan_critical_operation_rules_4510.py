# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule rows that older sites still carry for functions that were
deleted from the app and dropped from the fixture file (#4510, found on test_site_17).

  - analyze_api_performance, generate_api_report, run_api_optimization: api_endpoint_optimizer
    deleted in #3056
  - create_sepa_audit_table, install_sepa_audit_log: install_sepa_audit_log.py deleted in #2920
  - fix_backend_member_statuses, migrate_active_application_status, sync_member_statuses: dead
    one-time member migration tools removed in 54e945e67

COR is excluded from the `fixtures` hook, so `bench migrate` never prunes rows already imported
into existing sites; the rule name equals the bare function name (autoname
`field:operation_name`). Exact-name deletes only: no LIKE, so a live rule can never be matched.

No explicit commit: the patch runner commits, and a commit here would escape the test
transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "analyze_api_performance",
    "create_sepa_audit_table",
    "fix_backend_member_statuses",
    "generate_api_report",
    "install_sepa_audit_log",
    "migrate_active_application_status",
    "run_api_optimization",
    "sync_member_statuses",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
