"""The two actions through which Verenigingen Staff give and take the Staff role.

Frappe lets only a System Manager write a User, so the rule in `staff_admin_role_rule` ("staff can
add other staff, only administrators set administrators") needs a narrow way in for Staff: these
actions attach or detach the Staff role profile and nothing else. The save is judged by the rule
like any other (and recorded in the audit log).
"""

import frappe
from frappe import _

from verenigingen.services.member.account.staff_admin_role_rule import (
    ADMIN,
    STAFF,
    _refuse,
    _refuse_unless_allowed,
    _stored_roles,
    may_change_role,
)
from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api

_ESCALATING_ROLES = frozenset({Roles.SYSTEM_MANAGER, ADMIN})

STAFF_PROFILE = "Verenigingen Staff"


@frappe.whitelist(methods=["POST"])
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def give_staff_role(user: str) -> dict:
    """Give another user the Staff profile (and with it the Staff role). Staff, administrators and System Managers only."""
    _refuse_unless_allowed({STAFF})
    user_doc = _target_user(user)
    if not user_doc.enabled:
        frappe.throw(_("{0} is disabled: enable the account before giving it Staff.").format(user_doc.name))
    if STAFF in _roles_of(user_doc):
        return {
            "user": user_doc.name,
            "changed": False,
            "message": _("{0} already holds Staff.").format(user_doc.name),
        }
    _refuse_if_profile_escalates()
    was_website_user = user_doc.user_type == "Website User"
    user_doc.append("role_profiles", {"role_profile": STAFF_PROFILE})
    _refuse_if_roles_would_be_lost(user_doc)
    # Security: the caller was checked above (Staff level), and the User save is judged again by the role rule;
    # Frappe lets only a System Manager write a User, so the permission check would refuse every Staff caller.
    user_doc.save(ignore_permissions=True)
    message = _("{0} is now Staff.").format(user_doc.name)
    if was_website_user:
        message += " " + _("They were a website user and now have access to the desk.")
    return {"user": user_doc.name, "changed": True, "message": message}


@frappe.whitelist(methods=["POST"])
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def take_staff_role(user: str) -> dict:
    """Take the Staff profile away from a user; refused while the user still holds Staff another way."""
    _refuse_unless_allowed({STAFF})
    user_doc = _target_user(user)
    if STAFF not in _roles_of(user_doc):
        return {"user": user_doc.name, "changed": False}
    user_doc.set(
        "role_profiles", [r for r in user_doc.get("role_profiles") or [] if r.role_profile != STAFF_PROFILE]
    )
    user_doc.set("roles", [r for r in user_doc.roles if r.role != STAFF])
    _refuse_if_roles_would_be_lost(user_doc, allowed=_stored_roles(STAFF_PROFILE, "Role Profile"))
    if STAFF in _roles_of(user_doc) or _derived_staff(user_doc.name):
        frappe.throw(
            _(
                "{0} still holds Verenigingen Staff through another role profile, a team or a board seat."
            ).format(user_doc.name),
            frappe.ValidationError,
        )
    # Security: same as in give_staff_role: Staff level checked above, the save judged again by the role rule.
    user_doc.save(ignore_permissions=True)
    return {"user": user_doc.name, "changed": True}


def _target_user(user):
    if not isinstance(user, str) or user in ("Administrator", "Guest") or not frappe.db.exists("User", user):
        frappe.throw(_("User not found."), frappe.DoesNotExistError)
    return frappe.get_doc("User", user)


def _roles_of(user_doc):
    """The roles the document will hold once saved: a role profile's roles replace the rows."""
    profiles = [r.role_profile for r in user_doc.get("role_profiles") or []]
    if not profiles:
        return {r.role for r in user_doc.get("roles") or []}
    return set(
        frappe.get_all(
            "Has Role", filters={"parenttype": "Role Profile", "parent": ["in", profiles]}, pluck="role"
        )
    )


def _refuse_if_roles_would_be_lost(user_doc, allowed=frozenset()):
    """Saving makes Frappe rebuild a profile holder's roles from the profiles, so a role held outside
    them would be dropped silently. Refuse instead of dropping it (``allowed``: roles the change means to take).
    """
    lost = _stored_roles(user_doc.name, "User") - _roles_of(user_doc) - set(allowed)
    if lost:
        frappe.throw(
            _(
                "{0} holds the role(s) {1} outside a role profile, and saving would remove them. "
                "Ask a System Manager to give them through a role profile first."
            ).format(user_doc.name, ", ".join(sorted(lost))),
            frappe.ValidationError,
        )


def _refuse_if_profile_escalates():
    """The Staff profile must stay free of the administrator roles; else the action would hand those out."""
    if _stored_roles(STAFF_PROFILE, "Role Profile") & _ESCALATING_ROLES and not may_change_role(ADMIN):
        _refuse(ADMIN)


def _derived_staff(user):
    """True when the profile sync would give the user Staff again (an association-wide team, a national seat)."""
    from verenigingen.services.member.account.user_role_profile_calculator import (
        calculate_user_role_profile_set,
    )

    profiles = calculate_user_role_profile_set(user)
    return bool(
        profiles
        and set(
            frappe.get_all(
                "Has Role", filters={"parenttype": "Role Profile", "parent": ["in", profiles]}, pluck="role"
            )
        )
        & {STAFF}
    )
