"""
Volunteer deletion cleanup (#2471, #3480).

Extracted from the Volunteer controller so the controller stays inside its size
budget (scripts/check_controller_size.py); `Volunteer.on_trash` calls
`cleanup_on_trash` and nothing else.
"""

import frappe
from frappe import _


def cleanup_on_trash(volunteer_name):
    """Refuse while a board row references the Volunteer (#3480), then clear orphan-prone child rows."""
    _refuse_if_on_a_board(volunteer_name)
    _delete_child_table_rows(volunteer_name)


def _refuse_if_on_a_board(volunteer_name):
    """A Chapter Board Member row, live OR ended, would dangle if the Volunteer went (#3480).

    Maintainer ruling 2 of 2026-12-01 (supersedes #2471 for Volunteer delete only): refuse,
    ``force=1`` included, the way Chapter.on_trash does for a Chapter (#2745). ``on_trash`` runs
    under ``force=1``, which skips Frappe's own link check, so the refusal is made here. The seat
    is NOT ended: the board row has to be removed from its Chapter first, deliberately.
    """
    chapters = frappe.get_all(
        "Chapter Board Member",
        filters={"volunteer": volunteer_name, "parenttype": "Chapter"},
        pluck="parent",
        distinct=True,
    )
    if chapters:
        frappe.throw(
            _("Cannot delete Volunteer {0}: it is referenced by Chapter Board Member rows in {1}").format(
                volunteer_name, ", ".join(sorted(chapters))
            ),
            frappe.LinkExistsError,
        )


def _delete_child_table_rows(volunteer_name):
    """Clean up child table records before deletion to prevent orphaned data"""
    # SECURITY: Whitelist of valid child tables to prevent SQL injection
    VALID_CHILD_TABLES = {
        "tabVolunteer Assignment",
    }

    for table_name in VALID_CHILD_TABLES:
        try:
            # Verify table exists before attempting deletion
            if not frappe.db.table_exists(table_name):
                continue

            frappe.db.sql(
                f"""
                DELETE FROM `{table_name}`
                WHERE parent = %s
                """,
                volunteer_name,
            )
            frappe.logger().info(f"Cleaned up {table_name} records for {volunteer_name}")
        except Exception as e:
            frappe.logger().debug(f"Could not clean up {table_name}: {str(e)}")
