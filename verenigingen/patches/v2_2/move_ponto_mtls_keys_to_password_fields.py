"""Move the Ponto client private keys into protected (Password) storage.

`ibanity_private_key` and `signature_private_key` used to be Code fields, so their value sat in
`tabSingles` and came back through every document read. They are Password fields now: the value
lives encrypted in `__Auth`, and `tabSingles` holds only the all-asterisk mask Frappe itself writes.

For each field whose old storage still holds a real value this copies it into `__Auth` (never over
a protected value that is already there) and replaces the old value with the mask. The mask, not an
empty string, is deliberate: a form save that finds an empty Password field REMOVES its `__Auth`
row. Idempotent: a masked or empty old value is left alone, so a second run changes nothing. The
values are never logged or printed.
"""

import frappe
from frappe.utils.password import set_encrypted_password

DOCTYPE = "Ponto Settings"
FIELDS = ("ibanity_private_key", "signature_private_key")
MASK = "*****"


def execute():
    if not frappe.db.exists("DocType", DOCTYPE):
        return
    for fieldname in FIELDS:
        _protect(fieldname)
    frappe.clear_document_cache(DOCTYPE, DOCTYPE)


def _protect(fieldname):
    rows = frappe.db.sql(
        "SELECT value FROM `tabSingles` WHERE doctype = %s AND field = %s", (DOCTYPE, fieldname)
    )
    value = rows[0][0] if rows else None
    if not value or set(value) == {"*"}:
        return
    if not _has_protected_value(fieldname):
        set_encrypted_password(DOCTYPE, DOCTYPE, value, fieldname)
    frappe.db.sql(
        "UPDATE `tabSingles` SET value = %s WHERE doctype = %s AND field = %s", (MASK, DOCTYPE, fieldname)
    )


def _has_protected_value(fieldname):
    # __Auth has no `tab` prefix, so frappe.db.exists cannot address it.
    return bool(
        frappe.db.sql(
            "SELECT 1 FROM `__Auth` WHERE doctype = %s AND name = %s AND fieldname = %s",
            (DOCTYPE, DOCTYPE, fieldname),
        )
    )
