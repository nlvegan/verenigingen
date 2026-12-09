# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the stock Email Template `expense_escalated` (#2109, maintainer ruling 2026-12-04).

Nothing in verenigingen sends it (grep of the template name finds only the fixture row),
and its context (`expense`, `volunteer_name`, `escalation_reason`, `base_url`) is built
nowhere. Fixture sync inserts and updates but never deletes, so dropping the row from
`fixtures/email_template.json` leaves it on existing sites; this patch deletes it, the
same way #2234 removed `membership_applications_overdue`.

No explicit commit: the patch runner commits.
"""

import frappe

DEAD_TEMPLATE = "expense_escalated"


def execute():
    if frappe.db.exists("Email Template", DEAD_TEMPLATE):
        frappe.delete_doc("Email Template", DEAD_TEMPLATE, ignore_permissions=True, force=True)
