"""Who may change a chapter's board table, and who may add to its roster.

One rule, applied wherever a Chapter Board Member row is written: on the save of the Chapter (every
route that edits the table passes it: the form, ``frappe.client`` save/set_value/insert, the board
manager's methods) and on a write of the row on its own (``Chapter Board Member.validate``/``on_trash``).

* Ordinary chapter: any change to the table (a row added, removed, its volunteer, role, dates or
  ``is_active``) needs an Admin-level seat on THIS chapter, Verenigingen Staff, System Manager or
  Verenigingen Administrator. Staff may seat or raise themselves there; the audit record below is what
  makes that acceptable.
* National chapter (``Verenigingen Settings.national_board_chapter``): only an Admin-level seat on that
  chapter, System Manager or Verenigingen Administrator. The Staff role alone never suffices.
* Anyone may end their OWN seat (an active seat becomes inactive), on every chapter.
* New rows in the roster (``members``) are added directly by the same people as on an ordinary chapter
  (Admin seat, Staff, System Manager, Verenigingen Administrator); the service layer's own
  ``roster_service_scope`` (join-request approval, assignment) has its own gates.

The level is read from the STORED rows and the stored Chapter Role, never from the document sent.
Administrator (patches, scheduled jobs, installation) is not restricted.

Every change to a seat, by any user or job, is also recorded in the audit log (``record_seat_changes``).
"""

import json
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import cint, getdate, today

from verenigingen.utils.constants import Roles

ADMIN_LEVEL = "Admin"
_TABLES = {"board_members": "Chapter Board Member", "members": "Chapter Member"}
_PLACE = ("parent", "parenttype", "parentfield")


@contextmanager
def roster_service_scope():
    """Mark a roster add as made by the service layer, which has authorised its caller itself.

    Held in ``frappe.local``: no request can set it. It lifts only the roster check, never the
    board-table check."""
    previous = getattr(frappe.local, "board_roster_service_scope", False)
    frappe.local.board_roster_service_scope = True
    try:
        yield
    finally:
        frappe.local.board_roster_service_scope = previous


@contextmanager
def board_seat_service_scope():
    """Mark a Chapter save as made by server code that has authorised its caller itself.

    Used by the flows that change seats as a consequence of something else: ending a leaver's seats in a
    termination or a reassignment, and the MijnRood sync. They run in the session of whoever started them
    (staff, a webhook user), who need not hold an Admin seat. Held in ``frappe.local``: no request can set
    it. It lifts the board-table and roster checks only; the change is still audit-logged."""
    previous = getattr(frappe.local, "board_seat_service_scope", False)
    frappe.local.board_seat_service_scope = True
    try:
        yield
    finally:
        frappe.local.board_seat_service_scope = previous


def record_chapter_save(chapter_doc, old_doc=None) -> None:
    """Audit-log every seat change of a saved Chapter (called from Chapter.on_update, after validation)."""
    old_rows = (old_doc.get("board_members") if old_doc else None) or []
    record_seat_changes(chapter_doc.name, _seat_changes(old_rows, chapter_doc.get("board_members") or []))


def record_chapter_delete(chapter_doc) -> None:
    """Audit-log the seats that go with a deleted Chapter (its rows are removed without their own hooks)."""
    record_seat_changes(
        chapter_doc.name, [(_seat_fields(r), None) for r in chapter_doc.get("board_members") or []]
    )


def record_row_write(chapter: str, old: dict | None, new: dict | None) -> None:
    """Audit-log a Chapter Board Member row written, or deleted, on its own."""
    old_seat, new_seat = (_seat_fields(old) if old else None), (_seat_fields(new) if new else None)
    if old_seat != new_seat:
        record_seat_changes(chapter, [(old_seat, new_seat)])


def record_seat_changes(chapter: str, changes: list) -> None:
    """One audit record per seat change: who (session user), whom (volunteer), old and new seat, when.

    Written to the app's audit log (API Audit Log, via ``get_audit_logger``), NOT to the Version of the
    Chapter: ``update_child_table`` saves (every BoardManager add/remove) set ``ignore_version``, and a row
    saved on its own has no Version at all. The record is written in the caller's transaction, so it exists
    exactly when the change does. If it cannot be stored the change is refused, not made unrecorded,
    except inside ``board_seat_service_scope`` (a termination must always go through): there the failure
    is written to the Error Log, naming chapter, volunteer, old and new seat, and the change goes on."""
    from verenigingen.utils.security.audit_logging import get_audit_logger

    for old, new in changes:
        details = {
            "operation": "board_seat_change",
            "chapter": chapter,
            "volunteer": (new or old)["volunteer"],
            "old": old,
            "new": new,
        }
        # CRITICAL is the longest retention the audit cleanup job has (7 years); a seat history is kept that long.
        # The record is long-lived and widely read: it does not carry the live session id.
        event_id = get_audit_logger().log_event(
            "data_modification", "critical", details=details, include_session_id=False
        )
        if frappe.db.exists("API Audit Log", event_id):
            continue
        if not getattr(frappe.local, "board_seat_service_scope", False):
            frappe.throw(
                _("The board table change could not be recorded in the audit log, so it was not made.")
            )
        frappe.log_error(
            title="Board seat change could not be recorded",
            message=json.dumps(details, default=str, indent=1),
        )


def enforce_chapter_save(chapter_doc, old_doc=None) -> None:
    """Refuse a save of ``chapter_doc`` that the acting user may not make (called from Chapter.validate)."""
    _refuse_rows_of_other_parents(chapter_doc, old_doc)
    old_rows = (old_doc.get("board_members") if old_doc else None) or []
    changes = _seat_changes(old_rows, chapter_doc.get("board_members") or [])
    roster_adds = _roster_adds(chapter_doc, old_doc)
    if not changes and not roster_adds:
        return
    _enforce(chapter_doc.name, changes, roster_adds)


def enforce_row_write(chapter: str, old: dict | None, new: dict | None) -> None:
    """Same rule for a Chapter Board Member row written on its own: ``old`` is the stored row, ``new`` the result."""
    if not chapter:
        return
    old_seat, new_seat = (_seat_fields(old) if old else None), (_seat_fields(new) if new else None)
    if old_seat == new_seat:
        return
    _enforce(chapter, [(old_seat, new_seat)], [])


def enforce_roster_add(chapter: str) -> None:
    """A Chapter Member row inserted on its own is a roster add."""
    if chapter:
        _enforce(chapter, [], [True])


def enforce_roster_row_write(row) -> None:
    """A stored Chapter Member row saved on its own: giving it to another member, or switching it on, is a
    roster add, judged against the stored row like the same change in a Chapter save."""
    if row.is_new():
        return
    stored = frappe.db.get_value(row.doctype, row.name, ["member", "enabled"], as_dict=True)
    if stored and _puts_on_roster(stored, row):
        enforce_roster_add(row.parent)


def enforce_row_in_place(row) -> None:
    """A Chapter Board Member / Chapter Member row saved on its own keeps its parent, parenttype and parentfield.

    A row belongs to one chapter's table; moving it is a removal there and an addition here, which no
    flow does. Refused for every user and job (a new row has nothing stored to compare with)."""
    if row.is_new():
        return
    stored = frappe.db.get_value(row.doctype, row.name, list(_PLACE), as_dict=True)
    if stored and any(stored[f] != row.get(f) for f in _PLACE):
        _refuse_move()


def _refuse_rows_of_other_parents(chapter_doc, old_doc) -> None:
    """Refuse a Chapter save that carries the name of a table row stored under another parent.

    Frappe would update that row and move it here. Only rows that are not among this chapter's stored
    rows are looked up; a row of this chapter that was merely sent back is not."""
    for table, doctype in _TABLES.items():
        stored = {r.name for r in (old_doc.get(table) if old_doc else None) or [] if r.name}
        for row in chapter_doc.get(table) or []:
            if row.name and row.name not in stored:
                place = frappe.db.get_value(doctype, row.name, list(_PLACE), as_dict=True)
                if place and (place.parent, place.parenttype, place.parentfield) != (
                    chapter_doc.name,
                    "Chapter",
                    table,
                ):
                    _refuse_move()


def _refuse_move():
    frappe.throw(
        _("A board or roster row belongs to one chapter and cannot be moved to another chapter."),
        frappe.PermissionError,
    )


def _enforce(chapter, changes, roster_adds) -> None:
    user = frappe.session.user
    if user == "Administrator" or getattr(frappe.local, "board_seat_service_scope", False):
        return
    roles = set(frappe.get_roles(user))
    if roles & Roles.ADMIN_PAIR or ADMIN_LEVEL in _stored_seat_levels(user, chapter):
        return
    staff = Roles.VERENIGINGEN_STAFF in roles
    national = chapter == _national_board_chapter_name()
    if changes and not (staff and not national):
        own = _own_volunteers(user)
        for old, new in changes:
            if not (own and _is_ending_own_seat(old, new, own)):
                _refuse_board_write(national)
    if roster_adds and not staff and not getattr(frappe.local, "board_roster_service_scope", False):
        _refuse_board_write()


def _refuse_board_write(national=False):
    who = (
        _("a board member with an Admin-level seat on this chapter, or an administrator")
        if national
        else _("a board member with an Admin-level seat on this chapter, or staff")
    )
    frappe.throw(
        _(
            "Only {0} may change the board table or add members to the roster directly. Please ask one of them."
        ).format(who),
        frappe.PermissionError,
    )


def _seat_fields(row) -> dict:
    """The fields that decide a seat, as Frappe will store them (text read like the stored type).

    The rule runs in validate, before Frappe turns text into numbers and dates, so "0" is the number 0,
    blank text is empty, and a date-time sent for a date is its date."""
    out = {f: _text(row.get(f)) for f in ("volunteer", "chapter_role")}
    out["is_active"] = 1 if cint(row.get("is_active")) else 0
    for f in ("from_date", "to_date"):
        value = _text(row.get(f))
        out[f] = str(getdate(value)) if value else None
    return out


def _text(value):
    value = value.strip() if isinstance(value, str) else value
    return value or None


def _seat_changes(old_rows, new_rows) -> list:
    """(old, new) pairs for every added, removed or changed row; rows are matched by name."""
    old_by_name = {r.name: _seat_fields(r) for r in old_rows if r.name}
    changes, seen = [], set()
    for row in new_rows:
        new = _seat_fields(row)
        if row.name not in old_by_name:
            changes.append((None, new))
            continue
        seen.add(row.name)
        if old_by_name[row.name] != new:
            changes.append((old_by_name[row.name], new))
    changes.extend((seat, None) for name, seat in old_by_name.items() if name not in seen)
    return changes


def _roster_adds(chapter_doc, old_doc) -> list:
    """Roster rows that put someone on the roster: a new row, a stored row given to another member, or a
    stored row switched on. Judged against the stored rows, matched by name."""
    stored = {r.name: r for r in (old_doc.get("members") if old_doc else None) or [] if r.name}
    return [
        r
        for r in chapter_doc.get("members") or []
        if r.name not in stored or _puts_on_roster(stored[r.name], r)
    ]


def _puts_on_roster(old, new) -> bool:
    """A stored roster row changes hands (another ``member``) or goes from disabled to enabled.

    Approving a pending row (status Pending -> Active) is not one: the person is on the roster already,
    by their own request, and approving requests is what seats do. Switching a row off is not one."""
    return _text(old.get("member")) != _text(new.get("member")) or (
        not cint(old.get("enabled")) and bool(cint(new.get("enabled")))
    )


def _is_ending_own_seat(old, new, own_volunteers) -> bool:
    """Stepping down: the user's own active seat becomes inactive and nothing else about it changes.

    The form fills today's date into an empty end date when the box is unticked and keeps an end date
    that was already there, so the end date may stay as stored, be empty, or be today."""
    return bool(
        old
        and new
        and old["volunteer"] in own_volunteers
        and old["is_active"] == 1
        and new["is_active"] == 0
        and all(old[f] == new[f] for f in ("volunteer", "chapter_role", "from_date"))
        and new["to_date"] in (None, old["to_date"], today())
    )


def _stored_seat_levels(user: str, chapter: str) -> set:
    from verenigingen.services.volunteer.expense_approval_limits import get_seat_permission_levels

    return (
        get_seat_permission_levels(user, chapter, live_only=True)
        if chapter and frappe.db.exists("Chapter", chapter)
        else set()
    )


def _own_volunteers(user: str) -> set:
    from verenigingen.utils.member_utils import get_member_name_for_board_access, get_volunteer_for_member

    member = get_member_name_for_board_access(user)
    volunteer = get_volunteer_for_member(member) if member else None
    return {volunteer} if volunteer else set()


def _national_board_chapter_name():
    return frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
