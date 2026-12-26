"""#4736: the Critical Operation Rules of the deleted SafeMemberOptimizer endpoints are orphaned;
sites that imported them keep the rows (COR is not in the `fixtures` hook), so a patch deletes them.

Runs inside the test transaction: the patch does not commit, so nothing leaks.
"""

import json
from pathlib import Path

import frappe
from frappe.modules import patch_handler
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_dead_safe_member_optimizer_critical_operation_rules_4736 import (
    DEAD_RULES,
    execute,
)
from verenigingen.setup import patch_fragments
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

# A similar name with a live endpoint (utils/performance_dashboard.py): must survive.
CONTROL = "get_optimization_suggestions"
PATCH_PATH = "verenigingen.patches.v2_2.remove_dead_safe_member_optimizer_critical_operation_rules_4736"


class TestRemoveDeadSafeMemberOptimizerRules4736(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*DEAD_RULES, CONTROL):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_rules_names_are_the_three_deleted_endpoints(self):
        """The other tests take the names from the patch, so they cannot see a wrong or missing one."""
        self.assertEqual(
            sorted(DEAD_RULES),
            ["clear_optimization_caches", "enable_safe_optimization", "get_optimization_stats"],
        )

    def test_execute_twice_deletes_the_dead_rules_and_keeps_the_control(self):
        for _ in range(2):
            execute()
            self.assertEqual(
                frappe.get_all(
                    "Critical Operation Rule", {"name": ["in", [*DEAD_RULES, CONTROL]]}, pluck="name"
                ),
                [CONTROL],
            )

    def test_the_fixture_drops_the_dead_rows_and_keeps_the_control(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        self.assertFalse(names & set(DEAD_RULES))
        self.assertIn(CONTROL, names)  # control: the scan reads real rows

    def test_the_patch_is_registered(self):
        patch_fragments.install()
        self.assertIn(PATCH_PATH, patch_handler.get_patches_from_app("verenigingen"))
