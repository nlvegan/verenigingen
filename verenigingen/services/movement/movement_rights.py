"""Who may create or change a Movement and its member and tag rows.

* System Manager, Verenigingen Administrator and Verenigingen Staff (staff has no delete right
  on the DocType) may change every movement.
* A national movement may also be changed by a holder of a live seat on the national chapter's
  board, a chapter movement by a holder of a live seat on that chapter's board, at any seat level.
* A movement that is neither national nor attached to a chapter is for staff and administrators only.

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
from verenigingen.utils.member_utils import get_member_name_for_board_access, get_volunteer_for_member

_READ_PTYPES = frozenset({"read", "select", "print", "email", "export", "report"})
_ROW_TABLES = {"Movement Member": "members", "Movement Tag": "related_tags"}


def has_movement_permission(doc, user=None, ptype=None):
    """has_permission hook: it can only refuse; True leaves the decision to the role rows."""
    if (ptype or "read") in _READ_PTYPES:
        return True
    user = user or frappe.session.user
    if set(frappe.get_roles(user)) & Roles.ADMIN_ROLES:
        return True
    required = _required_seats(doc)
    return None not in required and all(_holds_live_seat(user, chapter) for chapter in required)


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
    member = get_member_name_for_board_access(user)
    volunteer = get_volunteer_for_member(member) if member else None
    if not volunteer:
        return False
    return any(_seat_is_live(seat) for seat in get_seats_with_active_role(volunteer, chapter=chapter))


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
