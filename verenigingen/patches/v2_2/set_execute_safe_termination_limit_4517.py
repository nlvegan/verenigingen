# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
`execute_safe_termination` is limited to 10 calls per hour on both enforcement paths (#4517).

Two shipped rules named it with different limits:
  * `verenigingen.api.termination_api.execute_safe_termination` was 10 calls / 300 s. The
    rate-limit engine reads it (it filters on the dotted `operation_name`).
  * `execute_safe_termination` (the bare function name) was 5 calls / 3600 s. The critical
    gate reads it (its candidate names are the bare function name, `<module>_<name>`, `api_<name>`).
Maintainer ruling on #4517: 10 per hour for both. The fixture carries the new values for fresh
installs; this patch moves existing sites, and ONLY a row still holding the old shipped value,
so a limit an operator tuned is left alone (and printed).

migrate's restore (#3782) would undo a bare `set_value`: it puts the pre-migrate snapshot back
on any row that differs from it. The new value is therefore also written into the snapshot.

No explicit commit: the patch runner commits, and a commit here would escape the test
transaction that exercises this module.
"""

import frappe

from verenigingen.setup.critical_operation_rules_setup import carry_patched_values_into_snapshot

NEW_CALLS = 10
NEW_PERIOD_SECONDS = 3600

# rule name -> (calls, period seconds) the row held when shipped
OLD_SHIPPED_LIMITS = {
    "verenigingen.api.termination_api.execute_safe_termination": (10, 300),
    "execute_safe_termination": (5, 3600),
}


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name, old in OLD_SHIPPED_LIMITS.items():
        row = frappe.db.get_value(
            "Critical Operation Rule", name, ["rate_limit_calls", "rate_limit_period_seconds"], as_dict=True
        )
        if not row:
            continue
        current = (row.rate_limit_calls, row.rate_limit_period_seconds)
        if current == (NEW_CALLS, NEW_PERIOD_SECONDS):
            continue
        if current != old:
            print(
                f"#4517: leaving {name!r} at operator-tuned {current}; shipped limit is now {NEW_CALLS}/{NEW_PERIOD_SECONDS}s"
            )
            continue
        values = {"rate_limit_calls": NEW_CALLS, "rate_limit_period_seconds": NEW_PERIOD_SECONDS}
        frappe.db.set_value("Critical Operation Rule", name, values, update_modified=False)
        carry_patched_values_into_snapshot(name, values)
        frappe.cache().delete_value("critical_operation_rules")
        frappe.cache().delete_value(f"critical_operation_rule:{name}")
