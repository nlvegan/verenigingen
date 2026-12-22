"""#3883: the standalone scripts that defined these functions were deleted, together with their
Critical Operation Rule rows. COR is excluded from the `fixtures` hook, so the patch must delete
the rows already imported on existing sites.

Runs inside the test transaction: the patch does not commit, so nothing leaks.
"""

import json
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_dead_standalone_script_critical_operation_rules_3883 import (
    DEAD_RULES,
    execute,
)
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

# Pinned literally: DEAD_RULES is the patch's own list, so asserting against it alone would make the
# oracle read its own source. These are the 11 names whose only defining function was in a deleted script.
EXPECTED_DEAD_RULES = [
    "add_chapter_specific_chart",
    "add_expense_number_cards",
    "check_volunteer_employee_status",
    "create_chapter_dashboard",
    "create_employees_for_all_volunteers",
    "debug_current_user_volunteer_lookup",
    "debug_dashboard_access",
    "debug_jantje_chapter_assignment",
    "establish_performance_baseline",
    "establish_performance_baselines",
    "get_member_list",
]

# A live rule whose name is NOT in the dead set: a control the patch must not touch.
CONTROL = "setup_default_payment_mappings"


class TestRemoveDeadStandaloneScriptRules3883(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*EXPECTED_DEAD_RULES, CONTROL):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_patch_names_exactly_the_eleven_pinned_rules(self):
        self.assertEqual(sorted(DEAD_RULES), EXPECTED_DEAD_RULES)

    def test_the_fixture_no_longer_ships_the_rows(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        self.assertEqual(names & set(EXPECTED_DEAD_RULES), set())
        self.assertIn(CONTROL, names)  # control: the scan reads real rows

    def test_execute_deletes_every_dead_rule_and_keeps_the_control(self):
        for name in EXPECTED_DEAD_RULES:
            self.assertTrue(frappe.db.exists("Critical Operation Rule", name), name)

        execute()

        for name in EXPECTED_DEAD_RULES:
            self.assertFalse(frappe.db.exists("Critical Operation Rule", name), name)
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL))

    def test_execute_is_idempotent(self):
        execute()
        execute()

        for name in EXPECTED_DEAD_RULES:
            self.assertFalse(frappe.db.exists("Critical Operation Rule", name), name)
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL))
