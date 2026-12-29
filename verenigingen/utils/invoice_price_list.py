"""Selling price list for production-built Sales Invoices (#2810).

`frappe.new_doc("Sales Invoice")` fills the site's global default selling price
list. When that list's currency differs from the company currency, erpnext's
`set_price_list_currency` fetches a live exchange rate, which it refuses unless
the session user is a System User (webhook and guest flows are not).
Builders therefore pin a list in the company currency with this helper.
"""

import frappe
from frappe import _
from frappe.utils import flt


def get_selling_price_list_for_currency(currency, customer=None):
    """Return an enabled selling Price List name in `currency`.

    Order (maintainer ruling on #2810): (1) the customer's `default_price_list`
    when it is an enabled selling list in `currency`; (2) the first enabled
    selling list in `currency` by name; (3) a created "Standard Selling <currency>".
    """
    if customer:
        default = frappe.db.get_value("Customer", customer, "default_price_list")
        if default and _is_usable_selling_list(default, currency):
            return default

    existing = frappe.db.get_value(
        "Price List",
        {"currency": currency, "selling": 1, "enabled": 1},
        "name",
        order_by="name asc",
    )
    return existing or _create_selling_price_list(currency)


def get_selling_price_list_for_company(company, customer=None):
    return get_selling_price_list_for_currency(
        frappe.get_cached_value("Company", company, "default_currency"), customer
    )


def _is_usable_selling_list(name, currency):
    return bool(
        frappe.db.exists("Price List", {"name": name, "currency": currency, "selling": 1, "enabled": 1})
    )


def _create_selling_price_list(currency):
    """Return a usable "Standard Selling <currency>", creating it when absent.

    A row of that name that is disabled, buying-only or in another currency is not
    usable and is never returned: a distinct name is used instead. Two concurrent
    callers can both pass the exists-check; the loser's insert raises
    DuplicateEntryError and it adopts the winner's row if that is usable.
    """
    for name in (f"Standard Selling {currency}", f"Standard Selling {currency} (verenigingen)"):
        if _is_usable_selling_list(name, currency):
            return name
        if not frappe.db.exists("Price List", name) and _insert_selling_price_list(name, currency):
            return name
        if _is_usable_selling_list(name, currency):
            return name
    frappe.throw(_("No usable selling Price List in {0} could be found or created").format(currency))


def _insert_selling_price_list(name, currency):
    """Insert the list; False when another caller created it first."""
    # Security: the caller may be a webhook/guest user; this is shared master data the
    # invoice builder needs in order to price in the company currency.
    try:
        frappe.get_doc(
            {
                "doctype": "Price List",
                "price_list_name": name,
                "currency": currency,
                "selling": 1,
                "enabled": 1,
            }
        ).insert(ignore_permissions=True)
    except frappe.DuplicateEntryError:
        return False
    return True


def zero_rate_row_fields(rate) -> dict:
    """Item row fields that keep ERPNext from billing the list price for a rate of 0 (#4728).

    ERPNext reads a rate of 0 as "not filled in" and takes the item's Item Price into the row; a list price
    of 0 on the row stops that. Empty for any other rate, so a paying member keeps the normal flow.
    """
    if flt(rate) != 0:
        return {}
    return {"price_list_rate": 0, "base_price_list_rate": 0}


def free_invoice_refusal(invoice, rate, schedule_name) -> str | None:
    """The error when the draft ``invoice`` of a schedule with dues of 0 still has an amount, else None.

    Something other than the Item Price can still price a row of 0 (a Pricing Rule, say). Such an invoice is
    never submitted: the draft is deleted here, so it reaches no batch, reminder or overdue list (#4728).
    """
    if flt(rate) != 0 or not flt(invoice.grand_total):
        return None
    total = flt(invoice.grand_total)
    # Security: only the draft the caller has just inserted for this schedule is deleted; the caller may be a
    # scheduler or background user without delete rights on Sales Invoice.
    frappe.delete_doc("Sales Invoice", invoice.name, force=True, ignore_permissions=True)
    return f"Invoice not created: schedule {schedule_name} has dues of 0 but the invoice came to {total:.2f}"
