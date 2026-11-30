"""
Volunteer deletion cleanup (#2471).

Extracted from the Volunteer controller so the controller stays inside its size
budget (scripts/check_controller_size.py); `Volunteer.on_trash` calls
`cleanup_on_trash` and nothing else.
"""

import frappe

from verenigingen.services.chapter.board_seat_withdrawal_service import end_seats_for_deleted_volunteer


def cleanup_on_trash(volunteer_name):
    """End the volunteer's board seats first (#2471), then clear orphan-prone child rows."""
    end_seats_for_deleted_volunteer(volunteer_name)  # before the Member/User chain is gone
    _delete_child_table_rows(volunteer_name)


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
