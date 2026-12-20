# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Report progressive dues templates the save guard would now refuse (#4314).

#3944 made a progressive template with a bad reference income / lower threshold unsaveable,
but templates saved earlier are still in the database, and editing their Membership Type now
fails. This patch only LOGS their names (one Error Log row) so an admin can fix them; choosing
new thresholds is a product decision, so nothing is repaired.

No explicit commit: the patch runner commits.
"""

import frappe

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

LOG_TITLE = "Legacy progressive dues templates"


def find_broken_progressive_templates():
    """Return [(template name, refusal message)] using the controller's own rule."""
    broken = []
    names = frappe.get_all(
        "Membership Dues Schedule",
        filters={"is_template": 1, "contribution_mode": "Income-Based", "income_calculation_type": "Progressive"},
        pluck="name",
    )
    for name in names:
        # A report-only patch must fail open: one odd template must not abort migrate.
        try:
            frappe.get_doc("Membership Dues Schedule", name).validate_progressive_configuration()
        except frappe.ValidationError as e:
            broken.append((name, frappe.utils.strip_html_tags(str(e))))
        except NON_RESUMABLE_DB_ERRORS:
            # #3002: a deadlock/lock timeout is retryable, not a broken template.
            raise
        except Exception as e:
            broken.append((name, f"{type(e).__name__}: {e}"))
    return broken


def execute():
    if not frappe.db.exists("DocType", "Membership Dues Schedule"):
        return
    broken = find_broken_progressive_templates()
    if not broken:
        return
    lines = [f"{name}: {reason}" for name, reason in broken]
    frappe.log_error(
        title=LOG_TITLE,
        message="These templates fail the progressive save check and must be fixed by hand "
        "(Membership Type edits that touch them are refused):\n" + "\n".join(lines),
    )
