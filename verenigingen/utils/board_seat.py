"""The one definition of a live Chapter Board Member seat (#2472).

A seat is live when ``is_active=1`` AND it has no ``to_date`` or its ``to_date`` is
today or later. ``is_active`` alone is not enough: nothing flips it when a fixed-term
seat's ``to_date`` passes, and a Desk edit can save ``is_active=1`` beside a past
``to_date`` (the board validator only warns). The role withdrawal and the role-profile
calculator used to disagree on this; both now read it from here.
"""

import frappe
from frappe.utils import today

# Join for raw-SQL seat readers keyed on a `cbm` alias of `tabChapter Board Member`: keeps only seats whose
# Chapter Role is active. INNER, so a seat whose role row is gone is dropped too (fail closed, #3135).
# The alias is `cr`; callers that already join Chapter Role replace that join with this one.
ACTIVE_ROLE_SEAT_JOIN = "JOIN `tabChapter Role` cr ON cr.name = cbm.chapter_role AND cr.is_active = 1"


def get_live_seats(filters: dict, fields: list = None, pluck: str = None, exclude_row: str = None) -> list:
    """Chapter Board Member rows matching ``filters`` that are live seats today."""
    filters = {**filters, "is_active": 1}
    if exclude_row:
        filters["name"] = ["!=", exclude_row]
    # "is" accepts only "set" / "not set" in Frappe filters.
    or_filters = [["to_date", "is", "not set"], ["to_date", ">=", today()]]
    return frappe.db.get_all(
        "Chapter Board Member", filters=filters, or_filters=or_filters, fields=fields, pluck=pluck
    )


def count_live_seats(volunteer: str, exclude_row: str = None) -> int:
    """How many live seats ``volunteer`` holds, ignoring ``exclude_row`` if given."""
    return len(get_live_seats({"volunteer": volunteer}, pluck="name", exclude_row=exclude_row))


def get_seats_with_active_role(volunteer: str, chapter: str = None) -> list:
    """``volunteer``'s ``is_active`` seats whose Chapter Role is itself active (#3349).

    A seat on a deactivated Chapter Role confers nothing (#2958), and neither does a seat whose
    Chapter Role row no longer exists: the INNER JOIN drops both (fail closed, as #3315/#3144).
    Rows are ``chapter`` (the parent), ``chapter_role``, ``from_date``, ``to_date``, the role's
    ``permissions_level`` and ``is_chair``, in seat
    order, so a dead seat cannot sort first and mask a live one. ``to_date`` is NOT applied here,
    exactly as before; compose with ``get_live_seats`` if that is wanted.
    """
    from frappe.query_builder import Order

    seat = frappe.qb.DocType("Chapter Board Member")
    role = frappe.qb.DocType("Chapter Role")
    query = (
        frappe.qb.from_(seat)
        .inner_join(role)
        .on(seat.chapter_role == role.name)
        .select(
            seat.parent.as_("chapter"),
            seat.chapter_role,
            seat.from_date,
            seat.to_date,
            role.permissions_level,
            role.is_chair,
        )
        .where((seat.volunteer == volunteer) & (seat.is_active == 1) & (role.is_active == 1))
        .orderby(seat.idx, order=Order.asc)
    )
    if chapter:
        query = query.where(seat.parent == chapter)
    return query.run(as_dict=True)
