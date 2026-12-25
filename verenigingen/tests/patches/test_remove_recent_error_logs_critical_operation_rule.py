"""The Critical Operation Rule row of the deleted error-log endpoint is removed from sites that imported it.

COR is excluded from the `fixtures` hook, so the patch must delete the row already imported. The patch
does not commit, so the test transaction leaves nothing behind.
"""

import json
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_recent_error_logs_critical_operation_rule import DEAD_RULES, execute
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

# Pinned literally: DEAD_RULES is the patch's own list.
EXPECTED_DEAD_RULES = ["get_recent_error_logs"]

# A shipped rule whose name is NOT in the dead set: a control the patch must not touch.
CONTROL = "setup_default_payment_mappings"


class TestRemoveRecentErrorLogsCriticalOperationRule(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*EXPECTED_DEAD_RULES, CONTROL):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_patch_names_exactly_the_pinned_rule(self):
        self.assertEqual(sorted(DEAD_RULES), EXPECTED_DEAD_RULES)

    def test_the_fixture_does_not_ship_the_row(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        self.assertEqual(names & set(EXPECTED_DEAD_RULES), set())
        self.assertIn(CONTROL, names)  # control: the scan reads real rows

    def test_the_patch_is_registered_as_a_post_model_sync_fragment(self):
        fragments = Path(frappe.get_app_path("verenigingen")) / "patches.d" / "post_model_sync"
        lines = {
            line.strip()
            for path in fragments.glob("*.txt")
            for line in path.read_text().splitlines()
            if line.strip() and not line.startswith("#")
        }
        self.assertIn("verenigingen.patches.v2_2.remove_recent_error_logs_critical_operation_rule", lines)

    def test_execute_deletes_the_dead_rule_and_keeps_the_control(self):
        self.assertTrue(frappe.db.exists("Critical Operation Rule", "get_recent_error_logs"))

        execute()

        self.assertFalse(frappe.db.exists("Critical Operation Rule", "get_recent_error_logs"))
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL))

    def test_execute_is_idempotent(self):
        execute()
        execute()

        self.assertFalse(frappe.db.exists("Critical Operation Rule", "get_recent_error_logs"))
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL))
