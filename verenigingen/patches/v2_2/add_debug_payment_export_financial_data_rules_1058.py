# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Critical Operation Rules for `debug_payment` and `export_all_financial_data` (#1058).

Both are whitelisted, authenticated, security-decorated endpoints that no rule named, so the rate-limit
engine resolved them to `_generic_api_fallback` (low, 100/h) instead of a limit chosen for what they do.
The fixture now carries a row for each. setup_critical_operation_rules runs in after_install only, so
this patch creates the missing rows on existing sites; it never overwrites a row, so an operator-tuned
one survives and a second run is a no-op.
"""

import frappe


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return
    from verenigingen.setup.critical_operation_rules_setup import add_missing_critical_operation_rules

    add_missing_critical_operation_rules()
