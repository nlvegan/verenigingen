"""
The mapping guard for a role profile mapping row saved, inserted or moved on its own.

`role_profile_mapping_guard.validate_mapped_profiles` runs in the PARENT's validate
(Chapter, Team, MijnRood Sync Settings). A mapping row can also be written through the
resource route (`PUT /api/resource/<row doctype>/<name>`, `POST`, `doc.save()` on the
row), and Frappe never runs the parent's validate for that before the row is stored.
The row's own `validate` calls `validate_mapping_row`, which applies the same guard
with the same arguments (slot, the pairs stored for the parent, national_allowed,
system flag), judged on the stored rows. A row also keeps the parent it is stored
under, and a parent save only carries rows that are stored under that parent.
"""

import frappe
from frappe import _

from verenigingen.services.member.account.role_profile_mapping_guard import (
    validate_editor_holds_roles,
    validate_mapped_profiles,
)

# row doctype -> (parent doctype, table field on the parent, slot field, default profile field)
_ROWS = {
    "Chapter Role Profile Mapping": (
        "Chapter",
        "board_role_specific_profiles",
        "chapter_role",
        "default_board_role_profile",
    ),
    "Team Role Profile Assignment": ("Team", "role_specific_profiles", "team_role", "default_role_profile"),
    "MijnRood Role Mapping": ("MijnRood Sync Settings", "role_mapping", "mijnrood_role", None),
}


def validate_mapping_row(row):
    """Run from the row's own validate; a row saved with its parent never gets here."""
    parent_doctype, parentfield, slot_field, default_field = _ROWS[row.doctype]
    _refuse_other_parent(row, parent_doctype, parentfield)
    previous = _stored_pairs(row.doctype, parent_doctype, row.parent, slot_field, default_field)
    system_mapping = bool(row.flags.get("system_profile_mapping"))
    validate_mapped_profiles(
        {(row.get(slot_field), row.role_profile)},
        previous,
        national_allowed=_parent_is_national_chapter(parent_doctype, row.parent),
        system_mapping=system_mapping,
    )
    if row.doctype == "MijnRood Role Mapping" and not system_mapping:
        stored_roles = _stored_roles(row.doctype, row.parent)
        validate_editor_holds_roles({(row.mijnrood_role, row.verenigingen_role)}, stored_roles)


def refuse_rows_of_other_parents(parent_doc, parentfield):
    """A parent save must not take over a mapping row that is stored under another parent."""
    child_doctype = frappe.get_meta(parent_doc.doctype).get_field(parentfield).options
    names = [row.name for row in parent_doc.get(parentfield) or [] if row.name]
    if not names:
        return
    for stored in frappe.get_all(
        child_doctype,
        filters={"name": ["in", names]},
        fields=["parent", "parenttype", "parentfield"],
    ):
        if (stored.parent, stored.parenttype, stored.parentfield) != (
            parent_doc.name,
            parent_doc.doctype,
            parentfield,
        ):
            _refuse_move()


def _refuse_other_parent(row, parent_doctype, parentfield):
    if (row.parenttype, row.parentfield) != (parent_doctype, parentfield) or not row.parent:
        _refuse_move()
    if row.is_new():
        return
    stored = frappe.db.get_value(row.doctype, row.name, ["parent", "parenttype", "parentfield"], as_dict=True)
    if stored and (stored.parent, stored.parenttype, stored.parentfield) != (
        row.parent,
        row.parenttype,
        row.parentfield,
    ):
        _refuse_move()


def _refuse_move():
    frappe.throw(
        _("A role profile mapping row stays with the record it is stored under."), frappe.PermissionError
    )


def _stored_pairs(row_doctype, parent_doctype, parent, slot_field, default_field):
    pairs = {
        (stored.get(slot_field), stored.role_profile)
        for stored in frappe.get_all(
            row_doctype,
            filters={"parenttype": parent_doctype, "parent": parent},
            fields=[slot_field, "role_profile"],
        )
    }
    if default_field:
        pairs.add(("default", frappe.db.get_value(parent_doctype, parent, default_field)))
    return pairs


def _stored_roles(row_doctype, parent):
    return {
        (stored.mijnrood_role, stored.verenigingen_role)
        for stored in frappe.get_all(
            row_doctype,
            filters={"parenttype": "MijnRood Sync Settings", "parent": parent},
            fields=["mijnrood_role", "verenigingen_role"],
        )
    }


def _parent_is_national_chapter(parent_doctype, parent):
    if parent_doctype != "Chapter":
        return False
    national = frappe.db.get_single_value("Verenigingen Settings", "national_board_chapter")
    return bool(national) and national == parent
