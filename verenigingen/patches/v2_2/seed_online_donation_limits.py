# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Give existing sites the default online donation limits (minimum EUR 1, maximum EUR 10,000).

A Single keeps no row for a field nobody has saved, so the JSON defaults of the two new
Verenigingen Settings fields are not visible on a site that already had settings. Only a field
with NO stored row is seeded: a value an administrator has saved, including an emptied one, stays.

No explicit commit: the patch runner commits.
"""

import frappe

DEFAULTS = {"online_donation_minimum_amount": 1, "online_donation_maximum_amount": 10000}


def execute():
    for fieldname, value in DEFAULTS.items():
        stored = frappe.db.sql(
            "select 1 from `tabSingles` where doctype = %s and field = %s",
            ("Verenigingen Settings", fieldname),
        )
        if not stored:
            frappe.db.set_single_value("Verenigingen Settings", fieldname, value)
