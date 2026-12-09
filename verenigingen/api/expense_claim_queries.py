#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Expense Claim Query Filters for Chapter Board Members

Provides custom query functions for filtering expense approvers based on
chapter and team organizational structures. Ensures expense claims are
approved by appropriate chapter board members with financial authority.

Business Rules:
- Expense approvers must be board members of the relevant chapter
- Approvers must hold a seat whose Chapter Role has permissions_level Financial
- Approvers must have the "Expense Approver" role enabled
- Team expenses use the team's parent chapter for approver selection

Integration Points:
- VolunteerExpenseApproverService: Automatic approver determination logic
- Chapter Board Member: Board position tracking
- Chapter Role: Permission level definitions
- Expense Claim: ERPNext expense management
"""

from typing import Optional

import frappe
from frappe import _

from verenigingen.utils.security.api_security_framework import OperationType, standard_api


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_user_accessible_chapters_for_expenses(
    doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: Optional[dict] = None
):
    """
    Get chapters accessible to the current user for expense claim assignment.

    Returns:
    - Admins/Staff: All active chapters
    - National board members: All active chapters
    - Chapter board members: Only their chapters

    Args:
        doctype: Target doctype (Chapter)
        txt: Search text for filtering
        searchfield: Field to search in (name)
        start: Pagination start
        page_len: Page length
        filters: Additional filters (not used)

    Returns:
        List of tuples: [(chapter_name,), ...]
    """
    from verenigingen.services.chapter.chapter_utils import get_user_accessible_chapters
    from verenigingen.services.volunteer.expense_approval_limits import has_national_financial_seat

    if filters is None:
        filters = {}

    user = frappe.session.user

    # Get accessible chapters using existing utility
    accessible_chapters = get_user_accessible_chapters(user)

    # None means admin access - return all active chapters; so does a national Financial seat (#1715)
    if accessible_chapters is None or has_national_financial_seat(user):
        query = """
            SELECT name
            FROM `tabChapter`
            WHERE status = 'Active'
                AND name LIKE %(txt)s
            ORDER BY name
            LIMIT %(start)s, %(page_len)s
        """
        return frappe.db.sql(
            query,
            {"txt": f"%{txt}%", "start": start, "page_len": page_len},
            as_list=True,
        )

    # Empty list means no access
    if not accessible_chapters:
        return []

    # Build search condition
    search_condition = ""
    if txt:
        search_condition = "AND name LIKE %(txt)s"

    # Return only accessible chapters
    chapter_names = [frappe.db.escape(ch) for ch in accessible_chapters]
    query = f"""
        SELECT name
        FROM `tabChapter`
        WHERE status = 'Active'
            AND name IN ({','.join(chapter_names)})
            {search_condition}
        ORDER BY name
        LIMIT %(start)s, %(page_len)s
    """  # nosec B608  # Safe: chapter_names escaped, search_condition static, user input parameterized

    return frappe.db.sql(
        query,
        {"txt": f"%{txt}%", "start": start, "page_len": page_len},
        as_list=True,
    )


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_chapter_expense_approvers(
    doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: Optional[dict] = None
):
    """
    Get expense approvers for a specific chapter.

    Returns users who are:
    - Board members of the specified chapter
    - Hold a seat whose Chapter Role has the Financial permission level (Admin does not imply it)
    - Have the "Expense Approver" role
    - Are enabled users

    Args:
        doctype: Target doctype (User)
        txt: Search text for filtering
        searchfield: Field to search in (email or full_name)
        start: Pagination start
        page_len: Page length
        filters: Dict with 'chapter' key

    Returns:
        List of tuples: [(user_email, user_full_name), ...]
    """
    if filters is None:
        filters = {}

    chapter = filters.get("chapter")
    if not chapter:
        return []

    # Build search condition
    search_condition = ""
    if txt:
        search_condition = """
            AND (u.email LIKE %(txt)s OR u.full_name LIKE %(txt)s)
        """
    # The claimant never approves their own claim (#3228); see get_expense_claim_approvers.
    # A caller that names the claim's employee gets the same exclusion (#3491), Treasurer role excepted.
    exclude_user = filters.get("exclude_user") or _claimant_without_self_approval(filters.get("employee"))
    if exclude_user:
        search_condition += " AND u.email != %(exclude_user)s"

    # Query for chapter board members with the Financial permission level and Expense Approver role
    query = f"""
        SELECT DISTINCT
            u.email,
            u.full_name,
            cr.name as role_name
        FROM `tabUser` u
        JOIN `tabHas Role` hr ON hr.parent = u.name
        JOIN `tabVolunteer` v ON v.user = u.email
        JOIN `tabChapter Board Member` cbm ON cbm.volunteer = v.name
        JOIN `tabChapter Role` cr ON cr.name = cbm.chapter_role
        WHERE u.enabled = 1
            AND u.name != 'Administrator'
            AND hr.role = 'Expense Approver'
            AND cbm.parent = %(chapter)s
            AND cbm.is_active = 1
            AND cr.permissions_level = 'Financial'
            {search_condition}
        ORDER BY u.full_name
        LIMIT %(start)s, %(page_len)s
    """  # nosec B608  # Safe: search_condition is static string, all user input parameterized

    return frappe.db.sql(
        query,
        {
            "chapter": chapter,
            "exclude_user": exclude_user,
            "txt": f"%{txt}%",
            "start": start,
            "page_len": page_len,
        },
        as_list=True,
    )


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_team_expense_approvers(
    doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: Optional[dict] = None
):
    """
    Get expense approvers for a team (uses team's chapter).

    Returns users who are:
    - Board members of the team's parent chapter
    - Have financial roles
    - Have the "Expense Approver" role
    - Are enabled users

    Args:
        doctype: Target doctype (User)
        txt: Search text for filtering
        searchfield: Field to search in (email or full_name)
        start: Pagination start
        page_len: Page length
        filters: Dict with 'team' key

    Returns:
        List of tuples: [(user_email, user_full_name), ...]
    """
    if filters is None:
        filters = {}

    team = filters.get("team")
    if not team:
        return []

    # Get the team's chapter
    team_chapter = frappe.db.get_value("Team", team, "chapter")
    if not team_chapter:
        frappe.log_error(
            message=f"Team {team} has no chapter assigned",
            title="Team Expense Approver Query Error",
        )
        return []

    # Reuse chapter query with team's chapter
    return get_chapter_expense_approvers(
        doctype=doctype,
        txt=txt,
        searchfield=searchfield,
        start=start,
        page_len=page_len,
        filters={
            "chapter": team_chapter,
            "employee": filters.get("employee"),
            "exclude_user": filters.get("exclude_user"),
        },
    )


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_expense_claim_approvers(
    doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: Optional[dict] = None
):
    """
    Approver list for an Expense Claim that never offers the claimant as their own approver (#3228).

    The Department Approver list HRMS builds is per department, so a chapter treasurer who sits in
    the chapter's Board department is offered themselves. Ruling (#1650): a chapter treasurer's own
    claim goes to the national treasurer. Same exemption as the decision guard (#1606): a holder of
    the Verenigingen Treasurer role may still approve their own claim, so they stay in the list.

    Filters: ``employee`` (the claimant), ``doctype``, optionally ``chapter`` or ``team``. With a
    chapter (or the team's chapter) the chapter's Financial seats are listed, else HRMS's department
    list. Whenever nothing is left for the claimant the national board's Financial seats are listed.
    """
    filters = filters or {}
    employee = filters.get("employee")
    chapter = filters.get("chapter") or _team_chapter(filters.get("team"))
    claimant = _claimant_without_self_approval(employee)

    if chapter:
        allowed = _chapter_candidates(chapter, txt, start, page_len, claimant)
    else:
        allowed = _department_candidates(doctype, txt, searchfield, employee, claimant)[
            start : start + page_len
        ]

    if not allowed and start == 0:
        # #1650 (2026-10-14): a claim whose chapter/team has no Financial approver for this
        # claimant goes to the national board's Financial seat; none there leaves it unassigned.
        national = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
        if national:
            allowed = _chapter_candidates(national, txt, 0, page_len, claimant)

    return [list(row) for row in allowed]


def national_financial_approver(employee):
    """The national board's first Financial seat holder who is not the claimant, else None (#3491).

    Where a claim goes when its approver may not be the claimant (#1650); the same list
    ``get_expense_claim_approvers`` falls back to.
    """
    national = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
    if not national:
        return None
    rows = _chapter_candidates(national, "", 0, 1, _claimant_without_self_approval(employee))
    return rows[0][0] if rows else None


def _team_chapter(team):
    return frappe.db.get_value("Team", team, "chapter") if team else None


def _chapter_candidates(chapter, txt, start, page_len, claimant):
    rows = get_chapter_expense_approvers(
        "User", txt, "name", start, page_len, {"chapter": chapter, "exclude_user": claimant}
    )
    return [(row[0], row[1]) for row in rows]


def _department_candidates(doctype, txt, searchfield, employee, claimant):
    from hrms.hr.doctype.department_approver.department_approver import get_approvers

    rows = get_approvers(
        doctype, txt, searchfield, 0, 1000, {"employee": employee, "doctype": "Expense Claim"}
    )
    # HRMS returns a set: sort so paging is stable.
    return sorted((row[0], " ".join(n for n in row[1:] if n)) for row in rows if row[0] != claimant)


def _claimant_without_self_approval(employee):
    """The claimant's user, or None when they may approve their own claim (Treasurer role, #1606)."""
    from verenigingen.utils.constants import Roles

    user = frappe.db.get_value("Employee", employee, "user_id") if employee else None
    if user and Roles.TREASURER in frappe.get_roles(user):
        return None
    return user
