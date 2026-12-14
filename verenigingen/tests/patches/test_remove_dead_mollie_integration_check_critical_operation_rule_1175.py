"""#1175: deleting mollie/tests/mollie_integration_check.py leaves the Critical Operation Rule
`run_mollie_integration_test` guarding a function that no longer exists. Removing the fixture row
alone prunes nothing on installed sites (COR is excluded from the `fixtures` hook), so the patch
must delete it.

Runs inside the test transaction: the patch does not commit, so nothing leaks.
"""

import json
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_dead_mollie_integration_check_critical_operation_rule_1175 import (
    DEAD_RULES,
    execute,
)
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

# Live, unrelated rules: controls the patch must not touch. The sibling is a real shipped rule
# whose name shares the dead rule's prefix.
CONTROL = "run_mollie_integration_test_suite"


class TestRemoveDeadMollieIntegrationCheckRule1175(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*DEAD_RULES, CONTROL):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_rule_name_is_the_deleted_function(self):
        self.assertEqual(DEAD_RULES, ["run_mollie_integration_test"])

    def test_the_fixture_no_longer_ships_the_row(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        for name in DEAD_RULES:
            self.assertNotIn(name, names)
        self.assertIn(CONTROL, names)  # control: the scan reads real rows

    def test_execute_deletes_the_dead_rule_and_keeps_the_sibling(self):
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
