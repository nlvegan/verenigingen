"""The currency a dues invoice is made in (#5009)."""

import frappe


def dues_invoice_currency():
    """The default currency of the company in Verenigingen Settings, or None when there is none.

    The dues invoice is booked on that company's own receivable account, so it is always made in this
    currency (see InvoiceGenerator._create_invoice_document). A schedule naming another currency would
    be billed the same number in this one.
    """
    company = frappe.db.get_single_value("Verenigingen Settings", "company")
    if not company:
        return None
    return frappe.get_cached_value("Company", company, "default_currency") or None
