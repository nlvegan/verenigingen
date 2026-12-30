"""Set the currency of every dues schedule and template to the company's (#5009).

The dues invoice is always made in the default currency of the company in Verenigingen Settings, so a
schedule naming another currency was billed the same number in the company's. The schedule now takes
that currency on every save; this does the same for the rows already stored. Only the currency
changes: `modified` stays and no document hook runs. Idempotent. Without a company in the settings
there is nothing to set it to, and nothing happens.
"""

import frappe

from verenigingen.services.billing.dues_currency import dues_invoice_currency


def execute():
    currency = dues_invoice_currency()
    if not currency:
        return
    # `<=>` also finds a row without a currency.
    frappe.db.sql(
        "UPDATE `tabMembership Dues Schedule` SET currency = %s WHERE NOT currency <=> %s",
        (currency, currency),
    )
