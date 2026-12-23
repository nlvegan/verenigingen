"""Expense-related notifications.

Backs the "Send Overdue Reminders" action on the Chapter Expense Report.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, escape_html, flt, fmt_money, formatdate, today

from verenigingen.permissions import _get_board_chapters_for_member
from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api

# Mirrors the roles allowed on the Chapter Expense Report (its ref_doctype is
# Volunteer Expense, so board members run the report without direct Expense
# Claim permissions — gate on the same roles rather than Expense Claim perms to
# avoid locking those users out of the report's own action button).
_REMINDER_ROLES = Roles.ADMIN_ROLES | {Roles.CHAPTER_BOARD_MEMBER}
# Staff/admin roles run the reminder org-wide; a board member only for their own chapter(s) (#1809).
_ORG_WIDE_REMINDER_ROLES = Roles.ADMIN_PAIR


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
        dict: {success, claims_found, approvers_notified, unassigned, message}.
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
    if not _runs_org_wide():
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

    for approver, approver_claims in claims_by_approver.items():
        _send_reminder_email(approver, approver_claims, days_overdue)

    approvers_notified = len(claims_by_approver)
    return {
        "success": True,
        "claims_found": len(claims),
        "approvers_notified": approvers_notified,
        "unassigned": unassigned,
        "message": _("Sent {0} reminder(s) covering {1} overdue expense claim(s)").format(
            approvers_notified, len(claims) - unassigned
        ),
    }


def _runs_org_wide() -> bool:
    """Admins, and staff registered through the Staff profile (a staff Team), run the reminder org-wide.

    The Staff *profile* is checked, not the Staff role: the National Board Member profile also carries the
    Staff role, and a national seat keeps the #1809 scope (own chapter plus chapter-less claims).
    """
    if any(role in frappe.get_roles() for role in _ORG_WIDE_REMINDER_ROLES):
        return True
    from verenigingen.services.member.account.user_role_profile_calculator import get_user_role_profiles

    return Roles.VERENIGINGEN_STAFF in get_user_role_profiles(frappe.session.user)


def _own_board_chapters_or_refuse() -> list:
    """Chapters where the caller holds an `is_active=1` board seat (identity: Member.user only, #1546).

    No seat means nothing to remind about: refuse with the same message as the role gate.
    """
    member = frappe.db.get_value("Member", {"user": frappe.session.user}, "name")
    chapters = _get_board_chapters_for_member(member)
    if not chapters:
        frappe.throw(_("You are not permitted to send expense reminders"))
    return chapters


def _send_reminder_email(approver: str, claims: list, days_overdue: int) -> None:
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
    frappe.sendmail(
        recipients=[approver],
        subject=_("Reminder: {0} expense claim(s) awaiting your approval").format(len(claims)),
        message=message,
    )
