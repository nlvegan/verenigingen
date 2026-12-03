# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Critical Operation Rules for the Mollie debug page endpoints that had none (#3730).

17 endpoints the page calls resolved to `_generic_api_fallback` (low, 100/h) by bare name. The fixture now
carries a staff-only, per-user rate-limited row for each. setup_critical_operation_rules runs in
after_install only, so this patch creates the missing rows on existing sites; it never overwrites a row,
so an operator-tuned one survives and a second run is a no-op.
"""

import frappe


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return
    from verenigingen.setup.critical_operation_rules_setup import add_missing_critical_operation_rules

    add_missing_critical_operation_rules()
