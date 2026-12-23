"""Gate for global maintenance and bulk operations: staff and administrators only.

The HIGH security tier also admits chapter board seats (it exists so a board can read its own chapter's
member data). A global operation has no chapter to scope to, so the operations that act on every user,
member, schedule or claim carry this explicit check on top of the tier. It uses ``Roles.ADMIN_ROLES``
(System Manager, Verenigingen Administrator, Verenigingen Staff); the Administrator user holds all roles.
"""

import functools

import frappe
from frappe import _

from verenigingen.utils.constants import Roles


def require_staff_for_global_operation() -> None:
    """Refuse (PermissionError) unless the caller holds a staff or administrator role."""
    if not Roles.ADMIN_ROLES.intersection(frappe.get_roles()):
        frappe.throw(_("You are not permitted to run this operation"), frappe.PermissionError)


def staff_only_global_operation(func):
    """Decorator form of the gate. Put it directly under the tier decorator, above any response wrapper
    (a response wrapper would turn the refusal into a normal-looking reply instead of an error)."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        require_staff_for_global_operation()
        return func(*args, **kwargs)

    return wrapper
