# Copyright (c) 2026, Verenigingen
# License: MIT

"""The one rule for what a payment gateway may charge against a Sales Invoice (#3075)."""

from frappe.utils import flt


def sales_invoice_charge_amount(doc):
    """What to collect for Sales Invoice ``doc``; None means refuse (nothing to collect).

    A Sales Invoice charges its ``outstanding_amount`` (maintainer ruling, #2225): never
    ``grand_total`` of a partly paid invoice, never a client-sent figure. A draft is refused
    because its outstanding mirrors grand_total (#209/#856), so the balance cannot tell
    "draft" from "settled" until docstatus == 1. Once submitted, outstanding <= 0 is settled or
    over-credited (#1066): nothing left, and no fallback to grand_total.
    """
    if getattr(doc, "docstatus", 0) != 1:
        return None
    outstanding = flt(getattr(doc, "outstanding_amount", 0))
    return outstanding if outstanding > 0 else None
