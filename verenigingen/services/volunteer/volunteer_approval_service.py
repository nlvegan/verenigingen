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

    # FOR UPDATE: two simultaneous approvals serialise here, so the second sees the first's request.
    record = frappe.db.get_value("Volunteer", volunteer, _PENDING_FIELDS, as_dict=True, for_update=True)
    if not _awaits_approval(record) or _find_blocking_request(record.name):
        frappe.throw(_("This volunteer is not an application awaiting approval."))

    roles = _validated_extra_roles(additional_roles)
    request, _queue_result = insert_and_queue_volunteer_request(record, extra_roles=roles)
    return {"request_name": request.name}


def _awaits_approval(record):
    """A standalone application: still New, no Member (a member's volunteer follows the member's
    approval or Activate Volunteer), and neither a User nor an Employee yet."""
    return bool(
        record
        and record.email
        and record.status == "New"
        and not (record.member or record.user or record.employee_id)
        and not frappe.db.exists("User", record.email)
    )


def _validated_extra_roles(additional_roles):
    if isinstance(additional_roles, str):
        additional_roles = frappe.parse_json(additional_roles)
    roles = [role for role in dict.fromkeys(additional_roles or [])]
    offered = set(get_requestable_volunteer_roles())
    if not set(roles) <= offered:
        frappe.throw(_("One of the additional roles cannot be granted by you."), frappe.PermissionError)
    return roles
