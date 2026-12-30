"""Who may give or take the roles Verenigingen Staff and Verenigingen Administrator.

The rule: a holder of Verenigingen Staff may give and take the Staff role; only a System Manager
or a Verenigingen Administrator may give or take Verenigingen Administrator. The Administrator
account is always allowed.

It is judged in one place, the User save (`judge_user_roles`, a validate hook), on the roles the
document ends up with after Frappe has applied its role profiles, compared with the roles stored
for that user. So it does not matter which route wrote them: the User form, the resource and
client routes, the bulk role endpoints, a role profile edit that re-saves its holders, or
application code. Roles written as a standalone Has Role row and edits of a Role Profile's own role
table are judged by the two small hooks below.

System flows that derive roles from data that was guarded when it was saved (the role profile
sync, account creation, termination, board seat withdrawal, the MijnRood sync) run inside
`system_role_flow()` and are not refused; they are still recorded. Frappe itself lets only a
System Manager write a User, so Staff give and take the Staff role through `staff_role_actions`.

Every change of either role is recorded in the audit log (`record_role_changes`, from
User.on_update), in the caller's transaction.
"""

import functools
import json
from contextlib import contextmanager

import frappe
from frappe import _

from verenigingen.utils.constants import Roles

STAFF = Roles.VERENIGINGEN_STAFF
ADMIN = Roles.VERENIGINGEN_ADMIN
SYSTEM_MANAGER = Roles.SYSTEM_MANAGER
# System Manager is given and taken at administrator level too: nobody below an administrator grants it.
GUARDED_ROLES = frozenset({STAFF, ADMIN, SYSTEM_MANAGER})

_ADMIN_LEVEL = frozenset({SYSTEM_MANAGER, ADMIN})
_STAFF_LEVEL = _ADMIN_LEVEL | {STAFF}


@contextmanager
def system_role_flow():
    """Mark code that writes roles it derived itself (not on a person's say-so); not refused, still recorded."""
    previous = frappe.flags.get("in_system_role_flow")
    frappe.flags.in_system_role_flow = True
    try:
        yield
    finally:
        frappe.flags.in_system_role_flow = previous


def in_system_role_flow(fn):
    """Decorator form of `system_role_flow` for a function that is a system flow from end to end."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with system_role_flow():
            return fn(*args, **kwargs)

    return wrapper


def may_change_role(role, user=None) -> bool:
    user = user or frappe.session.user
    if user == "Administrator":
        return True
    return bool(set(frappe.get_roles(user)) & (_STAFF_LEVEL if role == STAFF else _ADMIN_LEVEL))


def _refuse_unless_allowed(roles) -> None:
    for role in sorted(roles):
        if not may_change_role(role):
            _refuse(role)


def _refuse(role) -> None:
    who = (
        _("a System Manager or a Verenigingen Administrator")
        if role != STAFF
        else _("Verenigingen Staff, a Verenigingen Administrator or a System Manager")
    )
    frappe.throw(
        _("Only {0} may give or take the role {1}.").format(who, role),
        frappe.PermissionError,
    )


def _guarded_changes(stored, new):
    return (new - stored) & GUARDED_ROLES, (stored - new) & GUARDED_ROLES


def _stored_roles(parent, parenttype):
    return set(frappe.get_all("Has Role", filters={"parent": parent, "parenttype": parenttype}, pluck="role"))


_LEFTOVER_FLAG = "leftover_role_withdrawals"


def allow_withdrawal(doc, roles) -> None:
    """Mark roles that the enabling step itself takes off the User document being saved.

    The mark sits on the document (``doc.flags``, like the direct roles the same step keeps), so it cannot
    reach another document or a later save, and nothing a request sends can set it. It is for removals only
    and is used up by the judgment of that save, so an enabler who may not change administrator or staff roles
    still enables an account from which a leftover profile is taken, and nothing else.
    """
    doc.flags[_LEFTOVER_FLAG] = frozenset(roles) & GUARDED_ROLES


def judge_user_roles(doc, method=None) -> None:
    """User validate hook: refuse a save whose roles change either guarded role beyond the caller's authority."""
    exempt = doc.flags.pop(_LEFTOVER_FLAG, frozenset())
    stored = set() if doc.is_new() else _stored_roles(doc.name, "User")
    added, removed = _guarded_changes(stored, {row.role for row in doc.get("roles") or []})
    if not (added or removed):
        return
    doc.flags.guarded_role_changes = [(role, "added") for role in sorted(added)] + [
        (role, "removed") for role in sorted(removed)
    ]
    if not frappe.flags.get("in_system_role_flow"):
        _refuse_unless_allowed(added | (removed - exempt))


def judge_role_profile(doc, method=None) -> None:
    """Role Profile validate hook: a profile's own role table is changed by administrators only."""
    stored = set() if doc.is_new() else _stored_roles(doc.name, "Role Profile")
    added, removed = _guarded_changes(stored, {row.role for row in doc.get("roles") or []})
    if (added or removed) and not (frappe.flags.get("in_system_role_flow") or may_change_role(ADMIN)):
        _refuse(ADMIN)
    for role in sorted(added | removed):
        _record_role_change(
            {"role_profile": doc.name, "role": role, "change": "added" if role in added else "removed"}
        )


def judge_has_role_row(doc, method=None) -> None:
    """Has Role validate / on_trash hook: a User's role row written or deleted on its own.

    Rows saved with their User never reach this hook (child rows run no hooks of their own); the
    User hook judges those.
    """
    if doc.get("parenttype") != "User":
        return
    if method == "on_trash":
        changes = {doc.role: "removed"}
    elif doc.is_new():
        changes = {doc.role: "added"}
    else:
        stored = frappe.db.get_value("Has Role", doc.name, "role")
        if stored == doc.role:
            return
        changes = {stored: "removed", doc.role: "added"}
    changes = {role: change for role, change in changes.items() if role in GUARDED_ROLES}
    if not frappe.flags.get("in_system_role_flow"):
        _refuse_unless_allowed(set(changes))
    for role, change in sorted(changes.items()):
        _record_role_change({"target_user": doc.parent, "role": role, "change": change})


def record_role_changes(doc, method=None) -> None:
    """User on_update hook: one audit record per change of a guarded role (the change is refused if it cannot be stored)."""
    changes = doc.flags.get("guarded_role_changes") or []
    doc.flags.guarded_role_changes = None
    for role, change in changes:
        _record_role_change({"target_user": doc.name, "role": role, "change": change})


def _record_role_change(details) -> None:
    """Write one audit record, without the live session id (a long-kept, widely read record)."""
    from verenigingen.utils.security.audit_logging import get_audit_logger

    details = {
        "operation": "staff_admin_role_change",
        **details,
        "system_flow": bool(frappe.flags.get("in_system_role_flow")),
    }
    event_id = get_audit_logger().log_event(
        "data_modification", "critical", details=details, include_session_id=False
    )
    if frappe.db.exists("API Audit Log", event_id):
        return
    if not (frappe.flags.get("in_system_role_flow") or frappe.session.user == "Administrator"):
        frappe.throw(_("The role change could not be recorded in the audit log, so it was not made."))
    frappe.log_error(title="Role change could not be recorded", message=json.dumps(details, indent=1))
