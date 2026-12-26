# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

import frappe
from frappe.utils import add_days, flt, getdate


def invoice_next_period(test, schedule):
    """Make the next invoice of a dues schedule. Returns (amount, months it covers), or None if it makes none."""
    invoice = schedule.generate_invoice()
    if not invoice:
        return None
    test.track_doc("Sales Invoice", invoice.name)
    start = getdate(invoice.custom_coverage_start_date)
    after = getdate(add_days(invoice.custom_coverage_end_date, 1))
    return flt(invoice.grand_total), (after.year - start.year) * 12 + after.month - start.month


def only_dues_schedule(member):
    """The one dues schedule of this member that is not cancelled."""
    doctype = "Membership Dues Schedule"
    filters = {"member": member, "is_template": 0, "status": ["!=", "Cancelled"]}
    (name,) = frappe.get_all(doctype, filters, pluck="name")
    return frappe.get_doc(doctype, name)
