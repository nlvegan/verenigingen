"""Seed Verenigingen Settings.home_country with "Netherlands" where it is empty (#3438).

/word-lid used to hardcode "Netherlands" as the country that can receive paper delivery. The country is now a
setting, so an existing site keeps today's behaviour only if the field holds it. A value an admin has
already set is never touched.

The stored value is read from `tabSingles` rather than through the document: a Single with no stored row
reads back the field's JSON default, which would hide exactly the case this patch exists for.
"""

import frappe

DOCTYPE = "Verenigingen Settings"
FIELD = "home_country"
SEED = "Netherlands"


def execute():
    # order_by=None: `tabSingles` has no `creation` column, which get_value orders by by default.
    if frappe.db.get_value("Singles", {"doctype": DOCTYPE, "field": FIELD}, "value", order_by=None):
        return
    if not frappe.db.exists("Country", SEED):
        return
    frappe.db.set_single_value(DOCTYPE, FIELD, SEED)
