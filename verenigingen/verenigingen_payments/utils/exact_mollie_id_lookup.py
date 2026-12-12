# Copyright (c) 2026, Verenigingen
# License: MIT

"""
Exact-match lookups of a row by a Mollie id (#4084).

Mollie ids are case-sensitive, but the columns that carry them (``Payment Entry.reference_no``
and ``custom_mollie_payment_id``, ``Journal Entry.cheque_no``, ``Bank Transaction.reference_number``)
are ``utf8mb4_unicode_ci``. Under that collation ``'tr_x' = 'TR_X '`` is 1, so a plain
``frappe.db.get_value(doctype, {field: id})`` answers "already processed" for a different id that
differs only in case or trailing spaces (measured on test_site_17, 2026-12-09).

Use these instead of an SQL equality filter for any "is this Mollie id already booked?" question:
the SQL filter narrows the candidates (it is a superset of the exact matches, so no exact row is
lost), and the Python ``==`` on the returned value decides.
"""

import frappe


def find_by_exact_mollie_id(doctype, id_field, mollie_id, filters=None, fields=None):
    """The first row (oldest first) of ``doctype`` whose ``id_field`` equals ``mollie_id`` EXACTLY.

    Returns a ``frappe._dict`` with ``name``, ``id_field`` and any extra ``fields``, or None.
    An empty id matches nothing (a ``{field: None}`` filter would otherwise match rows with NO id).
    """
    if not mollie_id:
        return None

    wanted = list(dict.fromkeys(["name", id_field, *(fields or [])]))
    candidates = frappe.get_all(
        doctype,
        filters={**(filters or {}), id_field: mollie_id},
        fields=wanted,
        order_by="creation asc, name asc",
        limit_page_length=0,
    )
    return next((row for row in candidates if row.get(id_field) == mollie_id), None)


def get_name_by_exact_mollie_id(doctype, id_field, mollie_id, filters=None):
    """Name of the first row whose ``id_field`` equals ``mollie_id`` exactly, else None."""
    row = find_by_exact_mollie_id(doctype, id_field, mollie_id, filters)
    return row.name if row else None
