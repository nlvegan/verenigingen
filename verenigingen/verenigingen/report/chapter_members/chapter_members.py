from typing import Optional

import frappe

from verenigingen.utils.constants import Roles


def execute(filters=None):
    if not filters:
        filters = {}

    chapter = filters.get("chapter")
    if not chapter:
        frappe.throw("Chapter parameter is required")

    status_filter = filters.get("status")

    # Security check: Only allow board members to see their own chapter
    # or administrators to see any chapter
    if not (
        frappe.session.user == "Administrator"
        or Roles.SYSTEM_MANAGER in frappe.get_roles()
        or Roles.VERENIGINGEN_ADMIN in frappe.get_roles()
    ):
        # Check if user is a board member of this chapter
        user_email = frappe.session.user
        member = frappe.db.get_value("Member", {"user": user_email}, "name")

        if member:
            # Check via volunteer relationship
            volunteer = frappe.db.get_value("Volunteer", {"member": member}, "name")

            if volunteer:
                if not _has_active_board_seat(chapter, volunteer):
                    frappe.throw("You can only view members of chapters where you are a board member")
            else:
                frappe.throw("You must be registered as a volunteer to access this report")
        else:
            frappe.throw("You must be a member to access this report")

    columns = [
        {"fieldname": "member", "label": "Member", "fieldtype": "Link", "options": "Member", "width": 150},
        {"fieldname": "full_name", "label": "Full Name", "fieldtype": "Data", "width": 180},
        {"fieldname": "email", "label": "Email", "fieldtype": "Data", "width": 180},
        {"fieldname": "status", "label": "Status", "fieldtype": "Data", "width": 100},
        {"fieldname": "grace_period_status", "label": "Grace Period", "fieldtype": "Data", "width": 120},
        {
            "fieldname": "grace_period_expiry",
            "label": "Grace Period Expiry",
            "fieldtype": "Date",
            "width": 120,
        },
        {"fieldname": "chapter_join_date", "label": "Join Date", "fieldtype": "Date", "width": 120},
        {"fieldname": "enabled", "label": "Active", "fieldtype": "Check", "width": 80},
        {"fieldname": "leave_reason", "label": "Leave Reason", "fieldtype": "Data", "width": 150},
    ]

    # Determine filtering based on user roles
    user_roles = frappe.get_roles()
    can_view_pending = (
        Roles.SYSTEM_MANAGER in user_roles
        or Roles.VERENIGINGEN_ADMIN in user_roles
        or frappe.session.user == "Administrator"
    )

    # Check if user is a board member of this chapter (can also view pending members)
    if not can_view_pending:
        user_email = frappe.session.user
        member = frappe.db.get_value("Member", {"user": user_email}, "name")
        if member:
            volunteer = frappe.db.get_value("Volunteer", {"member": member}, "name")
            if volunteer:
                can_view_pending = _has_active_board_seat(chapter, volunteer)

    # Build SQL query with appropriate filtering
    where_conditions = ["cm.parent = %(chapter)s"]
    query_params = {"chapter": chapter}

    # If user cannot view pending members, only show active and enabled members
    if not can_view_pending:
        where_conditions.append("cm.enabled = 1")
        where_conditions.append("(cm.status IS NULL OR cm.status = 'Active')")

    # Add status filter if provided (only if user can view pending members)
    if status_filter and can_view_pending:
        if status_filter == "Pending":
            where_conditions.append("cm.status = %(status)s")
        elif status_filter == "Active":
            where_conditions.append("(cm.status IS NULL OR cm.status = %(status)s)")
        elif status_filter == "Inactive":
            where_conditions.append("cm.status = %(status)s")
        query_params["status"] = status_filter

    where_clause = " AND ".join(where_conditions)

    data = frappe.db.sql(
        f"""
        SELECT
            cm.member,
            m.full_name,
            m.email,
            COALESCE(cm.status, 'Active') as status,
            mem.grace_period_status,
            mem.grace_period_expiry_date as grace_period_expiry,
            cm.chapter_join_date,
            cm.enabled,
            cm.leave_reason
        FROM
            `tabChapter Member` cm
        INNER JOIN
            `tabMember` m ON cm.member = m.name
        LEFT JOIN
            `tabMembership` mem ON m.name = mem.member AND mem.status = 'Active'
        WHERE
            {where_clause}
        ORDER BY
            CASE
                WHEN COALESCE(cm.status, 'Active') = 'Pending' THEN 1
                WHEN COALESCE(cm.status, 'Active') = 'Active' THEN 2
                ELSE 3
            END,
            cm.chapter_join_date DESC
    """,
        query_params,
        as_dict=True,
    )

    return columns, data


@frappe.whitelist(methods=["POST"])
def get_filterable_chapters(
    doctype: str, txt, searchfield, start, page_len, filters: Optional[dict | list] = None, **kwargs
):
    """Link query for the report's Chapter filter: only chapters `execute` would let the user open.

    Same gate as `execute`: Administrator / System Manager / Verenigingen Administrator
    see every chapter; anyone else sees the chapters where their volunteer holds an
    active board seat, and nothing if they have no member or volunteer record (#3789;
    the filter used to name `verenigingen.api.member_portal.get_user_chapters`, which
    does not exist). Whitelisted because `frappe.desk.search` refuses any other method.
    """
    chapter_filters = [["name", "like", f"%{txt}%"]]
    if not _can_see_every_chapter():
        seated_chapters = _chapters_with_active_seat(frappe.session.user)
        if not seated_chapters:
            return []
        chapter_filters.append(["name", "in", seated_chapters])

    return frappe.get_all(
        "Chapter",
        filters=chapter_filters,
        fields=["name"],
        order_by="name",
        limit_start=start,
        limit_page_length=page_len,
        as_list=True,
    )


def _can_see_every_chapter():
    roles = frappe.get_roles()
    return (
        frappe.session.user == "Administrator"
        or Roles.SYSTEM_MANAGER in roles
        or Roles.VERENIGINGEN_ADMIN in roles
    )


def _chapters_with_active_seat(user):
    member = frappe.db.get_value("Member", {"user": user}, "name")
    volunteer = member and frappe.db.get_value("Volunteer", {"member": member}, "name")
    if not volunteer:
        return []
    return frappe.get_all(
        "Chapter Board Member",
        filters={"parenttype": "Chapter", "volunteer": volunteer, "is_active": 1},
        pluck="parent",
        parent_doctype="Chapter",
    )


def _has_active_board_seat(chapter, volunteer):
    """Does `volunteer` hold an active seat on `chapter`'s board?

    The doctype is `Chapter Board Member`. `Verenigingen Chapter Board Member`,
    which both call sites above used to name, is the *Role* granted by this
    report's own JSON -- not a DocType. `frappe.db.exists` resolves an unknown
    doctype through `frappe.db.sql(..., ignore=True)`, which swallows the
    MariaDB 1146 for the missing table and returns None: indistinguishable from
    "no such row". So the access gate was answered `False` for everybody and no
    board member could open this report at all (#677).

    One function rather than the same expression at two call sites 44 lines
    apart, which is how the name came to be wrong in both.

    Named `_has_active_board_seat`, not `is_active_board_member`: that name is
    already taken by
    `services/member/account/user_role_profile_calculator.py:548`, whose
    predicate is deliberately NOT chapter-scoped ("on ANY active chapter
    board"). Two functions with one name and opposite scoping is how the wrong
    one gets called.
    """
    return bool(
        frappe.db.exists(
            "Chapter Board Member",
            {
                "parent": chapter,
                "parenttype": "Chapter",
                "volunteer": volunteer,
                "is_active": 1,
            },
        )
    )
