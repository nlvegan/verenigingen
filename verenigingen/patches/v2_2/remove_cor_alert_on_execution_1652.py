# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Drop the dead Critical Operation Rule alert fields (#1652).

`alert_on_execution` and `notification_recipients` were never read at runtime: nothing sent an
alert, yet 34 shipped rows enabled the flag with no recipients and a UI save of any of them was
refused. The maintainer ruled the flag out (2026-12-02), so both fields left the DocType and the
fixtures. `bench migrate` removes a field from the DocType but not its column, so installed sites
keep two orphan columns holding the old values; this patch drops them.

No explicit commit: MariaDB DDL commits implicitly, and the patch runner commits anyway.
"""

import frappe

DEAD_COLUMNS = ("alert_on_execution", "notification_recipients")


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for column in DEAD_COLUMNS:
        # IF EXISTS rather than has_column(): that reads Frappe's cached column list, which DDL does not refresh.
        frappe.db.sql_ddl(f"ALTER TABLE `tabCritical Operation Rule` DROP COLUMN IF EXISTS `{column}`")
