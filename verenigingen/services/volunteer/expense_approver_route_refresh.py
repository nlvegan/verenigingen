"""Refresh Employee expense approvers on the routes #1682's seat-change refresh missed (#2532).

#1682 re-points approvers when a board SEAT changes. The approver also depends on who is a
chapter member and who is on a team, so a chapter delete, a member leaving a chapter and a
Team member/chapter change left a departed approver in place. These entry points feed the
SAME refresh (``update_employee_approver`` with ``clear_if_approver_in``), which recomputes
the approver and clears one of the named users only when nobody is left (#1650); an approver
set by hand is never touched.

Nothing here commits: every caller is a document hook inside the writer's transaction.
"""

import frappe

from verenigingen.services.volunteer.native_expense_helpers import (
    _volunteer_users,
    _volunteers_fed_by_chapter,
    update_employee_approver,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


def remember_chapter_feed_before_delete(chapter_doc):
    """Chapter.on_trash: record who the chapter feeds, while its rows still exist (#2532).

    Returns ``(volunteers, stale_users)`` for ``refresh_after_chapter_delete``. After the
    delete the member, board and team rows that say who is fed are gone.
    """
    stale_users = sorted(_financial_seat_users(chapter_doc.name))
    volunteers = _volunteers_fed_by_chapter(chapter_doc.name, stale_users)
    return volunteers, stale_users


def refresh_after_chapter_delete(fed):
    """Chapter.after_delete: recompute the approvers of the volunteers the chapter fed."""
    volunteers, stale_users = fed
    _refresh_volunteers(volunteers, stale_users, "chapter delete")


def refresh_after_members_left_chapter(chapter_doc, old_doc):
    """Chapter.on_update: members who stopped being active in the chapter lose its approver."""
    left = _active_chapter_members(old_doc) - _active_chapter_members(chapter_doc)
    if not left:
        return
    volunteers = frappe.get_all("Volunteer", filters={"member": ["in", sorted(left)]}, pluck="name")
    stale_users = _financial_seat_users(chapter_doc.name)
    _refresh_volunteers(volunteers, stale_users, "chapter member left")


def refresh_after_team_change(team_doc, old_doc):
    """Team.on_update: volunteers who left the team, or all of them when the team's chapter changed."""
    before = _active_team_volunteers(old_doc)
    after = _active_team_volunteers(team_doc)
    chapter_changed = (old_doc.chapter or None) != (team_doc.chapter or None)
    affected = (before | after) if chapter_changed else (before - after)
    if not affected:
        return
    stale_users = _financial_seat_users(old_doc.chapter) if old_doc.chapter else set()
    _refresh_volunteers(sorted(affected), stale_users, "team change")


def _refresh_volunteers(volunteers, stale_users, route):
    """Same failure stance as #1682's board hook: a refresh problem never blocks the writer,
    a lost transaction (deadlock, lock timeout) does propagate."""
    try:
        for volunteer in volunteers:
            update_employee_approver(
                volunteer, clear_if_approver_in=tuple(stale_users), system_operation=True
            )
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(
            title="Expense approver refresh failed",
            message=f"{route}: {e}\n{frappe.get_traceback()}",
        )


def _financial_seat_users(chapter_name):
    """Users of the volunteers who hold an active Financial seat on the chapter now."""
    holders = frappe.db.sql(
        """
        SELECT DISTINCT cbm.volunteer
        FROM `tabChapter Board Member` cbm
        JOIN `tabChapter Role` cr ON cr.name = cbm.chapter_role
        WHERE cbm.parent = %(chapter)s AND cbm.is_active = 1
            AND cr.permissions_level = 'Financial' AND cr.is_active = 1
        """,
        {"chapter": chapter_name},
        pluck=True,
    )
    return _volunteer_users(holders)


def _active_chapter_members(chapter_doc):
    """Members the approver lookup counts as belonging to the chapter (enabled and Active)."""
    return {
        row.member
        for row in chapter_doc.get("members") or []
        if row.member and row.enabled and row.status == "Active"
    }


def _active_team_volunteers(team_doc):
    """Volunteers the approver lookup counts as on the team (Team Member status Active)."""
    return {
        row.volunteer
        for row in team_doc.get("team_members") or []
        if row.volunteer and row.status == "Active"
    }
