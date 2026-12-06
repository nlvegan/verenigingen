"""
Administrative endpoints for membership application statistics.

Extracted from membership_application_review.py for separation of concerns.
"""

import frappe
from frappe import _
from frappe.utils import add_days, today

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import standard_api


@frappe.whitelist()
@standard_api()  # Application statistics - read-only
def get_application_stats():
    """Get statistics for membership applications"""
    # Check permissions
    if not any(role in frappe.get_roles() for role in Roles.ADMIN_ROLES):
        frappe.throw(_("Insufficient permissions"))

    # Applications are Membership Application Submissions, not Members (#1765). Admin-only (above), so
    # these counts are unscoped on purpose; a board member's lists go through the permission query.
    submission = "Membership Application Submission"
    stats = {}

    status_counts = frappe.db.sql(
        "SELECT status, COUNT(*) AS count FROM `tabMembership Application Submission` GROUP BY status",
        as_dict=True,
    )
    stats["by_status"] = {row.status: row.count for row in status_counts}

    stats["last_30_days"] = frappe.db.count(submission, {"confirmed_on": [">=", add_days(today(), -30)]})

    # Average days from confirmation to decision, over applications that were approved.
    avg_time = frappe.db.sql(
        """
        SELECT AVG(TIMESTAMPDIFF(DAY, confirmed_on, review_date)) AS avg_days
        FROM `tabMembership Application Submission`
        WHERE status = 'Approved' AND review_date IS NOT NULL AND confirmed_on IS NOT NULL
    """,
        as_dict=True,
    )
    stats["avg_processing_days"] = round(avg_time[0].avg_days or 0, 1)

    stats["overdue_count"] = frappe.db.count(
        submission, {"status": "Pending Review", "confirmed_on": ["<", add_days(today(), -14)]}
    )

    # Pending Review applications by chapter ("Unassigned" is a NULL chapter)
    stats["by_chapter"] = frappe.db.sql(
        """
        SELECT chapter AS current_chapter_display, COUNT(*) AS count
        FROM `tabMembership Application Submission`
        WHERE status = 'Pending Review'
        GROUP BY chapter
        ORDER BY count DESC
        LIMIT 10
    """,
        as_dict=True,
    )

    return stats
