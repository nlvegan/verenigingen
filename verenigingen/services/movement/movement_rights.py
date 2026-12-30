"""Who may read, create or change a Movement and its member and tag rows.

* System Manager, Verenigingen Administrator and Verenigingen Staff (staff has no delete right
  on the DocType) may change every movement.
* A national movement may also be changed by a holder of a live seat on the national chapter's
  board, a chapter movement by a holder of a live seat on that chapter's board, at any seat level.
* A movement that is neither national nor attached to a chapter is for staff and administrators only.
* Reading: staff and administrators read every movement, whoever may change a movement reads it, and
  anyone else reads only the movements they belong to (an Active member row for their own Volunteer).
  ``_readable_movements_sql`` is that rule, once: the list conditions of Movement and of its two row
  tables embed it, and the document check runs it for the one stored movement.

The check judges the stored row and the sent row: moving a movement to another chapter, or to or
from national, needs the right on both sides. A row of the member or tag table that is saved on its
own stays with the movement it is stored under, and a movement save does not take over a row that
is stored under another movement.
"""

import frappe
from frappe import _
from frappe.utils import getdate, today

from verenigingen.utils.board_seat import get_seats_with_active_role
from verenigingen.utils.constants import Roles
from verenigingen.utils.member_utils import (
    get_member_name_for_board_access,
    get_volunteer_for_member,
    get_volunteer_name_for_user,
)

_READ_PTYPES = frozenset({"read", "select", "print", "email", "export", "report"})
_ROW_TABLES = {"Movement Member": "members", "Movement Tag": "related_tags"}


def has_movement_permission(doc, user=None, ptype=None):
    """has_permission hook: it can only refuse; True leaves the decision to the role rows."""
    user = user or frappe.session.user
    if set(frappe.get_roles(user)) & Roles.ADMIN_ROLES:
        return True
    if (ptype or "read") in _READ_PTYPES:
        return _may_read(doc, user)
    required = _required_seats(doc)
    return None not in required and all(_holds_live_seat(user, chapter) for chapter in required)


def _may_read(doc, user):
    """The stored movement decides; one that is not stored yet is read by whoever may create it."""
    name = doc.get("name")
    if name and frappe.db.exists("Movement", name):
        return bool(
            frappe.db.sql(
                f"select 1 from `tabMovement` where name = {frappe.db.escape(name, percent=False)} and "
                + _readable_movements_sql(user, "`tabMovement`.name")
            )
        )
    required = _seat_chapters(doc.get("is_national"), doc.get("chapter"))
    return None not in required and all(_holds_live_seat(user, chapter) for chapter in required)


def get_movement_permission_query_conditions(user=None):
    """permission_query_conditions for Movement."""
    return _list_condition(user, "`tabMovement`.name")


def get_movement_row_permission_query_conditions(user=None, doctype=None):
    """permission_query_conditions for Movement Member and Movement Tag: the rows of readable movements."""
    table = f"`tab{doctype}`"
    condition = _list_condition(user, f"{table}.parent")
    return condition and f"({table}.parenttype = 'Movement' and {condition})"


def _list_condition(user, column):
    user = user or frappe.session.user
    if set(frappe.get_roles(user)) & Roles.ADMIN_ROLES:
        return ""
    return _readable_movements_sql(user, column)


def _readable_movements_sql(user, column):
    """SQL: `column` names a movement `user` reads by belonging to it or by a seat (no staff branch here)."""
    grounds = []
    volunteer = get_volunteer_name_for_user(user)
    if volunteer:
        grounds.append(
            "mv.name in (select mm.parent from `tabMovement Member` mm where mm.parenttype = 'Movement'"
            f" and mm.parentfield = 'members' and mm.volunteer = {frappe.db.escape(volunteer, percent=False)}"
            " and mm.status = 'Active')"
        )
    seats = _live_seat_chapters(user)
    if seats:
        # The stored row of the change rule: every board the movement falls under, and at least one.
        national = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
        chapters = ", ".join(frappe.db.escape(chapter, percent=False) for chapter in sorted(seats))
        grounds.append(
            "((mv.is_national = 1 or ifnull(mv.chapter, '') != '')"
            + ("" if national and national in seats else " and mv.is_national = 0")
            + f" and (ifnull(mv.chapter, '') = '' or mv.chapter in ({chapters})))"
        )
    if not grounds:
        return "1=0"
    return f"{column} in (select mv.name from `tabMovement` mv where {' or '.join(grounds)})"


def _required_seats(doc):
    """The chapters whose board must include the user: one per side (stored, sent); None cannot be met."""
    required = _seat_chapters(doc.get("is_national"), doc.get("chapter"))
    name = doc.get("name")
    stored = name and frappe.db.get_value("Movement", name, ["is_national", "chapter"], as_dict=True)
    if stored:
        required |= _seat_chapters(stored.is_national, stored.chapter)
    return required


def _seat_chapters(is_national, chapter):
    chapters = set()
    if is_national:
        chapters.add(frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter") or None)
    if chapter:
        chapters.add(chapter)
    return chapters or {None}


def _holds_live_seat(user, chapter):
    return chapter in _live_seat_chapters(user)


def _live_seat_chapters(user):
    member = get_member_name_for_board_access(user)
    volunteer = get_volunteer_for_member(member) if member else None
    if not volunteer:
        return set()
    return {seat.chapter for seat in get_seats_with_active_role(volunteer) if _seat_is_live(seat)}


def _seat_is_live(seat):
    if seat.from_date and getdate(seat.from_date) > getdate(today()):
        return False
    return not (seat.to_date and getdate(seat.to_date) < getdate(today()))


def validate_movement_scope(movement):
    """A movement is national or attached to one chapter, not both; a new one must be one of the two."""
    if movement.is_national and movement.chapter:
        frappe.throw(_("A movement is either national or attached to a chapter, not both."))
    if movement.is_national or movement.chapter:
        return
    stored = (
        None
        if movement.is_new()
        else frappe.db.get_value("Movement", movement.name, ["is_national", "chapter"], as_dict=True)
    )
    if not stored or stored.is_national or stored.chapter:
        frappe.throw(_("Choose a national movement or a chapter for this movement."))


def refuse_rows_of_other_movements(movement):
    """A movement save must not take over a member or tag row that is stored under another movement."""
    for child_doctype, parentfield in _ROW_TABLES.items():
        names = [row.name for row in movement.get(parentfield) or [] if row.name]
        if not names:
            continue
        for stored in frappe.get_all(
            child_doctype, filters={"name": ["in", names]}, fields=["parent", "parenttype", "parentfield"]
        ):
            if (stored.parent, stored.parenttype, stored.parentfield) != (
                movement.name,
                "Movement",
                parentfield,
            ):
                _refuse_row_move()


def validate_movement_row(row):
    """Run from the row's own validate: a row saved on its own keeps its movement and table."""
    if (row.parenttype, row.parentfield) != ("Movement", _ROW_TABLES[row.doctype]) or not row.parent:
        _refuse_row_move()
    if row.is_new():
        return
    stored = frappe.db.get_value(row.doctype, row.name, ["parent", "parenttype", "parentfield"], as_dict=True)
    if stored and (stored.parent, stored.parenttype, stored.parentfield) != (
        row.parent,
        row.parenttype,
        row.parentfield,
    ):
        _refuse_row_move()


def _refuse_row_move():
    frappe.throw(_("A row stays with the movement it is stored under."), frappe.PermissionError)
