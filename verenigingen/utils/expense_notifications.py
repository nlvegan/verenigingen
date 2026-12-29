"""Expense-related notifications.

Backs the "Send Overdue Reminders" action on the Chapter Expense Report.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, escape_html, flt, fmt_money, formatdate, today

from verenigingen.permissions import _get_board_chapters_for_member
from verenigingen.services.communication.email_service import get_email_service
from verenigingen.utils.constants import Roles
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.utils.security.staff_operation_gate import holds_global_operation_scope

# Mirrors the roles allowed on the Chapter Expense Report (its ref_doctype is
# Volunteer Expense, so board members run the report without direct Expense
# Claim permissions — gate on the same roles rather than Expense Claim perms to
# avoid locking those users out of the report's own action button).
_REMINDER_ROLES = Roles.ADMIN_ROLES | {Roles.CHAPTER_BOARD_MEMBER}
# Staff/admin run the reminder org-wide (the shared global-operation predicate); a board member only for
# their own chapter(s) (#1809).


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def send_overdue_reminders(days_overdue: int = 7):
    """Email reminders to expense approvers about overdue pending Expense Claims.

    "Overdue" = a non-cancelled ERPNext Expense Claim still in approval_status
    "Draft" (awaiting the approver) whose posting_date is older than the cutoff.
    One email is sent per approver, summarising their outstanding claims.

    Args:
        days_overdue: Minimum age (days, by posting_date) for a pending claim to
            be considered overdue. Defaults to 7.

    Returns:
        dict: {success, claims_found, approvers_notified, not_notified, unassigned, message}.
        ``not_notified`` lists each approver no mail was queued for; the reason is in the Error Log only,
        because the caller may not read that a named person opted out. ``success`` is False when there were
        approvers to remind and none was.
    """
    if not any(role in frappe.get_roles() for role in _REMINDER_ROLES):
        frappe.throw(_("You are not permitted to send expense reminders"))

    days_overdue = cint(days_overdue) or 7
    cutoff = add_days(today(), -days_overdue)

    filters = {
        "approval_status": "Draft",
        "docstatus": ["<", 2],
        "posting_date": ["<=", cutoff],
    }
    or_filters = None
    if not holds_global_operation_scope():
        # A board member answers for their own chapter(s) only: the counts and the mails must
        # not reach other chapters' claims. Claims with no chapter are national claims, covered
        # only by a seat on the national board chapter (as permissions.py attributes them).
        chapters = _own_board_chapters_or_refuse()
        or_filters = [["custom_chapter", "in", chapters]]
        if (
            chapters
            and frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter") in chapters
        ):
            or_filters.append(["custom_chapter", "is", "not set"])

    claims = frappe.get_all(
        "Expense Claim",
        filters=filters,
        or_filters=or_filters,
        fields=[
            "name",
            "posting_date",
            "total_claimed_amount",
            "employee_name",
            "expense_approver",
        ],
        order_by="posting_date asc",
    )

    # Group overdue claims by their approver; claims without an approver can't be
    # reminded and are reported back separately.
    claims_by_approver = {}
    unassigned = 0
    for claim in claims:
        approver = claim.get("expense_approver")
        if not approver:
            unassigned += 1
            continue
        claims_by_approver.setdefault(approver, []).append(claim)

    approvers_notified = 0
    claims_covered = 0
    not_notified = []
    reasons = []
    for approver, approver_claims in claims_by_approver.items():
        result = _send_reminder_email(approver, approver_claims, days_overdue)
        if result.success and not result.skip_reason:
            approvers_notified += 1
            claims_covered += len(approver_claims)
        else:
            not_notified.append(approver)
            reasons.append(f"{approver}: {result.skip_reason or result.error_message}")

    message = _("Sent {0} reminder(s) covering {1} overdue expense claim(s)").format(
        approvers_notified, claims_covered
    )
    if not_notified:
        frappe.log_error(title="Expense reminder not mailed", message="\n".join(reasons))
        message += ". " + _("Not mailed: {0}. Please contact them another way.").format(
            ", ".join(not_notified)
        )
    return {
        "success": bool(approvers_notified or not not_notified),
        "claims_found": len(claims),
        "approvers_notified": approvers_notified,
        "not_notified": not_notified,
        "unassigned": unassigned,
        "message": message,
    }


def _own_board_chapters_or_refuse() -> list:
    """Chapters where the caller holds an `is_active=1` board seat (identity: Member.user only, #1546).

    No seat means nothing to remind about: refuse with the same message as the role gate.
    """
    member = frappe.db.get_value("Member", {"user": frappe.session.user}, "name")
    chapters = _get_board_chapters_for_member(member)
    if not chapters:
        frappe.throw(_("You are not permitted to send expense reminders"))
    return chapters


def _send_reminder_email(approver: str, claims: list, days_overdue: int) -> OperationResult:
    """Send a single approver a summary of their overdue pending claims."""
    rows = "".join(
        "<tr><td>{name}</td><td>{date}</td><td>{amount}</td><td>{claimant}</td></tr>".format(
            name=escape_html(claim["name"]),
            date=formatdate(claim["posting_date"]),
            amount=fmt_money(flt(claim.get("total_claimed_amount"))),
            claimant=escape_html(claim.get("employee_name") or ""),
        )
        for claim in claims
    )
    message = _(
        "<p>The following expense claim(s) have been awaiting your approval for" " more than {0} day(s):</p>"
    ).format(days_overdue) + (
        "<table border='1' cellpadding='6' cellspacing='0'>"
        "<tr><th>Expense Claim</th><th>Date</th><th>Amount</th><th>Claimant</th></tr>"
        f"{rows}</table>"
    )
    return get_email_service().send_simple_email(
        recipients=[approver],
        subject=_("Reminder: {0} expense claim(s) awaiting your approval").format(len(claims)),
        message=message,
    )
