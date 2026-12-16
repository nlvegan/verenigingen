"""Seed the parental-consent and warning age bands in Verenigingen Settings (#4032).

AgeValidator used to carry 16 and 18 as literals; they are now settings. A Single's JSON default is never
consulted on a site whose Settings row exists, so an existing site only keeps today's behaviour if the
values are stored. The stored value is read from `tabSingles`, since the document would read back the
field default (or 0) and hide an unset field. A value an admin has already set is never touched.
"""

import frappe

DOCTYPE = "Verenigingen Settings"
SEEDS = {"parental_consent_below_age": 16, "warn_below_age": 18}


def execute():
    for field, seed in SEEDS.items():
        # order_by=None: `tabSingles` has no `creation` column, which get_value orders by by default.
        stored = frappe.db.get_value("Singles", {"doctype": DOCTYPE, "field": field}, "value", order_by=None)
        if not stored or int(stored) <= 0:
            frappe.db.set_single_value(DOCTYPE, field, seed)
