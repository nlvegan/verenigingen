# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""What a member still has open here, for the MijnRood CSV import (#4827).

The list follows the operations of TerminationExecutionService, but it is wider on purpose: executing a request
skips, for example, a suspended mandate, and staff must hear about that. A chapter membership or an employee record
alone does not count as open: see left_in_chapter_or_employed().
"""

from typing import Dict, List, Optional

import frappe

from verenigingen.services.billing.dues_schedule_lifecycle_service import LIVE_SCHEDULE_STATUSES
from verenigingen.services.termination.termination_integration import classify_termination_user

ENDED_STATUSES = ["Cancelled", "Expired"]


def what_is_open(member_name: str) -> List[Dict]:
    """The open records of a member: doctype, name, creation, and `is_ended` if executing a termination ends it."""
    still_open = []

    def add(doctype: str, filters: Dict, is_ended, *fields: str) -> None:
        for row in frappe.get_all(
            doctype, filters=filters, fields=["name", "creation", *fields], order_by="creation asc"
        ):
            still_open.append(frappe._dict(row, doctype=doctype, is_ended=bool(is_ended(row))))

    add(
        "Membership",
        {"member": member_name, "docstatus": 1, "status": ["not in", ENDED_STATUSES]},
        lambda row: row.status in ("Active", "Pending"),
        "status",
    )
    # Cancelling a membership also cancels its schedule, whatever the status of that schedule
    cancelled = [item.name for item in still_open if item.is_ended]
    add(
        "Membership Dues Schedule",
        {"member": member_name, "is_template": 0, "status": ["in", LIVE_SCHEDULE_STATUSES]},
        lambda row: row.status == "Active" or row.membership in cancelled,
        "status",
        "membership",
    )
    add(
        "SEPA Mandate",
        {"member": member_name, "status": ["not in", ENDED_STATUSES]},
        lambda row: row.status == "Active" and row.is_active,
        "status",
        "is_active",
    )

    volunteers = frappe.get_all("Volunteer", filters={"member": member_name}, pluck="name")
    if volunteers:
        for doctype in ("Chapter Board Member", "Team Member"):
            add(doctype, {"volunteer": ["in", volunteers], "is_active": 1}, lambda row: True, "parent")
        add(
            "Volunteer",
            {"name": ["in", volunteers], "status": ["not in", ["Inactive", "Retired"]]},
            lambda row: True,
        )

    user = frappe.db.get_value("Member", member_name, "user")
    if user:
        # A termination does not touch the account of staff
        add("User", {"name": user, "enabled": 1}, lambda row: not classify_termination_user(member_name))
    return still_open


def left_in_chapter_or_employed(member_name: str) -> List[Dict]:
    """The chapter memberships and employee records of a member, for names_of(). Without a request nothing ends them."""
    member = frappe.db.get_value("Member", member_name, ["user", "employee"], as_dict=True)
    links = {field: value for field, value in (("name", member.employee), ("user_id", member.user)) if value}
    employees = links and frappe.get_all(
        "Employee",
        filters={"status": ["in", ["Active", "On Leave"]]},
        or_filters=links,
        order_by="creation asc",
    )
    chapters = frappe.get_all(
        "Chapter Member",
        filters={"member": member_name, "enabled": 1},
        fields=["name", "parent"],
        order_by="creation asc",
    )
    return [frappe._dict(row, doctype="Chapter Member") for row in chapters] + [
        frappe._dict(row, doctype="Employee") for row in employees
    ]


def left_for_staff(still_open: List[Dict], request: Optional[Dict] = None) -> List[Dict]:
    """What is still open after a termination request is executed.

    `request` is an existing request: staff can have told it to leave mandates or board seats alone.
    """
    skipped = set()
    if request and not request.cancel_sepa_mandates:
        skipped.add("SEPA Mandate")
    if request and not request.end_board_positions:
        skipped.add("Chapter Board Member")
    return [item for item in still_open if not item.is_ended or item.doctype in skipped]


def names_of(items: List[Dict]) -> str:
    """The records as text for staff. A seat or team place is named after its chapter or team."""
    labels = {
        "Chapter Board Member": "Board seat in",
        "Team Member": "Team place in",
        "Chapter Member": "Chapter membership in",
    }
    return ", ".join(f"{labels.get(item.doctype, item.doctype)} {item.parent or item.name}" for item in items)
