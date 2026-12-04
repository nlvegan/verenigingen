"""Read a few scalar Member fields without loading the whole document (#1748).

``frappe.get_doc("Member", name)`` costs one select per child table on top of the
Member row (about 10 queries). A site that only reads a column or two should not
pay that. ``frappe.db.get_value`` returns ``None`` for a missing record where
``get_doc`` raised ``DoesNotExistError``; sites that relied on the raise use this
helper so the error behaviour does not change.
"""

import frappe
from frappe import _


def get_member_values(member_name, fields):
    """Return ``frappe._dict`` of ``fields`` for a Member, raising if it does not exist.

    Only for real DB columns. A property or computed attribute on the Member
    controller is not readable this way.
    """
    values = None
    if member_name:
        values = frappe.db.get_value("Member", member_name, list(fields), as_dict=True)
    if not values:
        raise frappe.DoesNotExistError(_("Member {0} not found").format(member_name))
    return values
