"""Gate for global maintenance and bulk operations: staff and administrators only.

The HIGH security tier also admits chapter board seats (it exists so a board can read its own chapter's
member data). A global operation has no chapter to scope to, so the operations that act on every user,
member, schedule or claim carry this explicit check on top of the tier.

Who passes (``holds_global_operation_scope``): System Manager or Verenigingen Administrator, or a user whose
role profiles include a profile in ``GLOBAL_OPERATION_PROFILES``. The Administrator user holds every role.
The Staff *role* is not enough: the National Board Member and Treasurer profiles carry it too, so a role
test cannot tell staff from a national board seat. A user who holds the bare Staff role without the Staff
profile is refused.

To admit another profile (for example the Treasurer), add its name to ``GLOBAL_OPERATION_PROFILES``; the
overdue expense reminder reads the same predicate.
"""

import functools

import frappe
from frappe import _

from verenigingen.utils.constants import Roles

# Profiles (not roles) that run global operations, in addition to the ADMIN_PAIR roles.
GLOBAL_OPERATION_PROFILES = frozenset({Roles.VERENIGINGEN_STAFF})


def holds_staff_profile(user: str | None = None) -> bool:
    """True for a holder of the Staff PROFILE, in either profile source. Not for the Staff role alone, and not
    for administrators: for what was decided for Staff only."""
    from verenigingen.services.member.account.user_role_profile_calculator import get_users_holding_profiles

    return bool(get_users_holding_profiles([Roles.VERENIGINGEN_STAFF], user=user or frappe.session.user))


def holds_global_operation_scope(user: str | None = None) -> bool:
    """True for administrators and for holders of a profile in ``GLOBAL_OPERATION_PROFILES``."""
    user = user or frappe.session.user
    if Roles.ADMIN_PAIR.intersection(frappe.get_roles(user)):
        return True
    from verenigingen.services.member.account.user_role_profile_calculator import get_users_holding_profiles

    # Both profile sources, read live: the User Role Profile table and the User.role_profile_name column.
    return bool(get_users_holding_profiles(sorted(GLOBAL_OPERATION_PROFILES), user=user))


def require_staff_for_global_operation() -> None:
    """Refuse (PermissionError) unless the caller may run global operations."""
    if not holds_global_operation_scope():
        frappe.throw(_("You are not permitted to run this operation"), frappe.PermissionError)


def staff_only_global_operation(func):
    """Decorator form of the gate. Put it directly under the tier decorator, above any response wrapper
    (a response wrapper would turn the refusal into a normal-looking reply instead of an error)."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        require_staff_for_global_operation()
        return func(*args, **kwargs)

    return wrapper
