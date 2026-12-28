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

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import getdate

from verenigingen.utils.constants import Roles

ADMIN_LEVEL = "Admin"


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
    exactly when the change does. If it cannot be stored the change is refused, not made unrecorded."""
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
        event_id = get_audit_logger().log_event("data_modification", "critical", details=details)
        if not frappe.db.exists("API Audit Log", event_id):
            frappe.throw(
                _("The board table change could not be recorded in the audit log, so it was not made.")
            )


def enforce_chapter_save(chapter_doc, old_doc=None) -> None:
    """Refuse a save of ``chapter_doc`` that the acting user may not make (called from Chapter.validate)."""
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
    """The fields that decide a seat, as comparable values (dates as strings, empty as None)."""
    out = {f: row.get(f) or None for f in ("volunteer", "chapter_role")}
    out["is_active"] = 1 if row.get("is_active") else 0
    for f in ("from_date", "to_date"):
        out[f] = str(getdate(row.get(f))) if row.get(f) else None
    return out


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
    stored = {r.name for r in (old_doc.get("members") if old_doc else None) or [] if r.name}
    return [r for r in chapter_doc.get("members") or [] if r.name not in stored]


def _is_ending_own_seat(old, new, own_volunteers) -> bool:
    """Stepping down: the user's own active seat becomes inactive, nothing else about the seat changes."""
    return bool(
        old
        and new
        and old["volunteer"] in own_volunteers
        and old["is_active"] == 1
        and new["is_active"] == 0
        and all(old[f] == new[f] for f in ("volunteer", "chapter_role", "from_date"))
    )


def _stored_seat_levels(user: str, chapter: str) -> set:
    from verenigingen.services.volunteer.expense_approval_limits import get_seat_permission_levels

    return (
        get_seat_permission_levels(user, chapter)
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
