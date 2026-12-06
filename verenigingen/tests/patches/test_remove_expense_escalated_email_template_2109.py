"""#2109: the `expense_escalated` Email Template has no sender (maintainer ruling 2026-12-04).

Fixture sync never deletes, so removing the row from the fixture file alone prunes nothing on
existing sites; the patch does. Runs in the test transaction (the patch does not commit).
"""

import json
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

import verenigingen
from verenigingen.patches.v2_2.remove_expense_escalated_email_template_2109 import (
    DEAD_TEMPLATE,
    execute,
)

APP_ROOT = Path(verenigingen.__file__).parent
# A live neighbour in the same fixture file: a near-name control the patch must not touch.
CONTROL = "expense_overdue_reminder"


def _ensure_template_2109(name):
    if not frappe.db.exists("Email Template", name):
        frappe.get_doc(
            {"doctype": "Email Template", "name": name, "subject": "s", "response": "<p>r</p>"}
        ).insert(ignore_permissions=True)


class TestRemoveExpenseEscalatedEmailTemplate(FrappeTestCase):
    def test_the_fixture_no_longer_ships_the_template(self):
        shipped = json.loads((APP_ROOT / "fixtures" / "email_template.json").read_text())
        names = {row["name"] for row in shipped}
        self.assertNotIn(DEAD_TEMPLATE, names)
        # control: the scan can see rows at all, including the live neighbour
        self.assertIn(CONTROL, names)

    def test_execute_deletes_the_row_and_keeps_the_neighbour(self):
        _ensure_template_2109(DEAD_TEMPLATE)
        _ensure_template_2109(CONTROL)

        execute()

        self.assertFalse(frappe.db.exists("Email Template", DEAD_TEMPLATE))
        self.assertTrue(frappe.db.exists("Email Template", CONTROL))

    def test_execute_is_idempotent_when_the_row_is_already_gone(self):
        frappe.db.delete("Email Template", {"name": DEAD_TEMPLATE})
        execute()
        execute()
        self.assertFalse(frappe.db.exists("Email Template", DEAD_TEMPLATE))

    def test_the_patch_is_registered(self):
        listed = (APP_ROOT / "patches.txt").read_text().splitlines()
        self.assertIn("verenigingen.patches.v2_2.remove_expense_escalated_email_template_2109", listed)
