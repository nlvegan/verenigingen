"""Staff action: approve a standalone volunteer application and queue its account (#4245).

A guest volunteer application inserts a Volunteer with no account (account_deferral_service). Approval
is an explicit staff action, the Volunteer-form twin of "Activate Volunteer" on a Member: same security
tier, same User-create gate, same role choice, and the account is queued through the same Account
Creation Request path. A status change alone is not approval.
"""

import frappe
from frappe import _

from verenigingen.services.member.account.account_creation_api import (
    _find_blocking_request,
    get_requestable_volunteer_roles,
    insert_and_queue_volunteer_request,
)
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api

_PENDING_FIELDS = ["name", "email", "status", "member", "user", "employee_id", "volunteer_name"]


@frappe.whitelist(methods=["POST"])
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def approve_volunteer_application(volunteer: str, additional_roles=None) -> dict:
    """Queue the account of a pending standalone volunteer; returns the request name."""
    # Same gate as activating a volunteer on a Member (queue_account_creation_for_member). It runs
    # before any lookup so an unknown volunteer and a real one refuse a caller without it identically.
    if not frappe.has_permission("User", "create"):
        frappe.throw(_("You are not permitted to approve volunteer applications."), frappe.PermissionError)

    # Two simultaneous approvals serialise on the Volunteer row lock, but a lock alone does not make the
    # second one SEE the first's request: at REPEATABLE READ a plain read answers from the transaction's
    # first snapshot, taken long before this line. So the checks are locking (current) reads, which
    # return what the first approver committed.
    record = frappe.db.get_value("Volunteer", volunteer, _PENDING_FIELDS, as_dict=True, for_update=True)
    if not _awaits_approval(record) or _find_blocking_request(record.name, for_update=True):
        frappe.throw(_("This volunteer is not an application awaiting approval."))
    # Said only to a caller who passed the gate above (and so may see the volunteer). Nothing is linked and
    # no role is granted to that User: an administrator links it by hand (maintainer, 2026-12-13).
    if _email_has_user(record):
        frappe.throw(
            _(
                "This email address already has a user account. An administrator must link the "
                "account to this volunteer manually."
            )
        )

    roles = _validated_extra_roles(additional_roles)
    request, _queue_result = insert_and_queue_volunteer_request(record, extra_roles=roles)
    return {"request_name": request.name}


@frappe.whitelist(methods=["POST"])
def can_approve_volunteer_application(volunteer: str) -> dict:
    """What the Approve button needs: would approve_volunteer_application accept this volunteer from this
    caller, and is the only thing in the way that the email already has a User (so the form can say why).

    No security-tier decorator (maintainer, 2026-12-17, #4263): the tier refused a viewer who passes the
    form's User-create pre-check and popped a "Not permitted" dialog; the User-create test below is the
    gate and the answer is two booleans.

    Everything is False for a caller without the gate, and for an unknown or not-pending volunteer, so it
    is no existence oracle."""
    answer = {"can_approve": False, "email_has_user": False}
    if not frappe.has_permission("User", "create"):
        return answer
    record = frappe.db.get_value("Volunteer", volunteer, _PENDING_FIELDS, as_dict=True)
    if _awaits_approval(record) and not _find_blocking_request(record.name):
        answer["email_has_user"] = _email_has_user(record)
        answer["can_approve"] = not answer["email_has_user"]
    return answer


def _email_has_user(record):
    return bool(frappe.db.exists("User", record.email))


def _awaits_approval(record):
    """Pending approval, whatever the status (maintainer ruling, 2026-12-13): no Member (a member's
    volunteer follows the member's approval or Activate Volunteer), neither a User nor an Employee yet.
    An open request is checked by the caller."""
    return bool(record and record.email and not (record.member or record.user or record.employee_id))


def _validated_extra_roles(additional_roles):
    if isinstance(additional_roles, str):
        additional_roles = frappe.parse_json(additional_roles)
    roles = [role for role in dict.fromkeys(additional_roles or [])]
    offered = set(get_requestable_volunteer_roles())
    if not set(roles) <= offered:
        frappe.throw(_("One of the additional roles cannot be granted by you."), frappe.PermissionError)
    return roles
