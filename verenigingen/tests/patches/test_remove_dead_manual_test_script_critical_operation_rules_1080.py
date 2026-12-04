"""#1080: deleting 12 manual debug scripts under scripts/ leaves five
Critical Operation Rules guarding functions that no longer exist. Removing the fixture rows
alone prunes nothing on installed sites (COR is excluded from the `fixtures` hook), so the patch
must delete them.

Runs inside the test transaction: the patch does not commit, so nothing leaks.
"""

import json
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_dead_manual_test_script_critical_operation_rules_1080 import (
    DEAD_RULES,
    execute,
)
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

# A live, unrelated rule: a control the patch must not touch.
CONTROL = "get_member_age_distribution"


class TestRemoveDeadManualTestScriptRules1080(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*DEAD_RULES, CONTROL):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_rule_names_are_the_deleted_functions(self):
        self.assertEqual(
            sorted(DEAD_RULES),
            [
                "run_integration_test",
                "test_expense_mixin_build_method",
                "test_invoice_auto_submit",
                "test_member_incremental_update",
                "test_member_payment_history",
            ],
        )

    def test_the_fixture_no_longer_ships_the_rows(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        for name in DEAD_RULES:
            self.assertNotIn(name, names)
        self.assertIn(CONTROL, names)  # control: the scan reads real rows

    def test_execute_deletes_the_dead_rules_and_keeps_the_safe_one(self):
        for name in DEAD_RULES:
            self.assertTrue(frappe.db.exists("Critical Operation Rule", name))

        execute()

        for name in DEAD_RULES:
            self.assertFalse(frappe.db.exists("Critical Operation Rule", name))
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL))

    def test_execute_is_idempotent(self):
        execute()
        execute()

        for name in DEAD_RULES:
            self.assertFalse(frappe.db.exists("Critical Operation Rule", name))
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL))
