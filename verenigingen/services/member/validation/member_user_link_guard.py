"""
Who may change the login (`user`) a Member is linked to.

The link decides whose account acts as the member, so once it is set only staff
(`Roles.ADMIN_ROLES`) change or clear it. Judged on the STORED value, never on the
document sent. Filling an EMPTY link stays open to whoever may write the member: the
account-creation flows adopt a User that way. The app's own writers that re-point the
link after a User rename (`db_set`) or link an existing User (`db.set_value`) do not go
through `validate` and are not affected.
"""

import frappe
from frappe import _

from verenigingen.utils.constants import Roles


def validate_user_link_change(member):
    previous = member.get_doc_before_save()
    old_user = previous.get("user") if previous else None
    if not old_user or (member.get("user") or None) == old_user:
        return
    if Roles.ADMIN_ROLES.intersection(frappe.get_roles()):
        return
    frappe.throw(
        _("Only staff can change or clear the User linked to a member."),
        frappe.PermissionError,
    )
