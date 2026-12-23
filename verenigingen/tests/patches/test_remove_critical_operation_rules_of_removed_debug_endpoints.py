"""The Critical Operation Rule rows of the removed debug/self-test endpoints are pruned from existing sites.

Removing the rows from the shipped fixtures prunes nothing on a site that already imported them (COR is
excluded from the `fixtures` hook), so the patch must delete them.

Probe shortcut, stated: the existing-site state is rows inserted by the test, and ``execute`` is
called directly, not through the patch runner. Runs inside the test transaction: the patch does not
commit.
"""

import json
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_critical_operation_rules_of_removed_debug_endpoints import (
    DEAD_RULES,
    execute,
)
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

# Live, unrelated rules the patch must not touch. validate_migration_data is the case that matters: a
# removed endpoint of that name existed too, but a whitelisted one with that name survives.
CONTROLS = ("get_member_age_distribution", "validate_migration_data")
PATCH = "verenigingen.patches.v2_2.remove_critical_operation_rules_of_removed_debug_endpoints"
FIXTURES = (
    "critical_operation_rule.json",
    "critical_operation_rule_ponto_debug.json",
    "critical_operation_rule_balance_transactions.json",
    "critical_operation_rule_payment_recovery.json",
)


def _shipped_rule_names():
    names = set()
    for fname in FIXTURES:
        path = Path(frappe.get_app_path("verenigingen")) / "fixtures" / fname
        names.update(row["operation_name"] for row in json.loads(path.read_text()))
    return names


class TestRemoveCriticalOperationRulesOfRemovedDebugEndpoints(FrappeTestCase):
    def setUp(self):
        super().setUp()
        # FrappeTestCase rolls back per CLASS: start each test from a known state.
        for name in (*DEAD_RULES, *CONTROLS):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_execute_deletes_every_dead_rule_and_keeps_the_controls(self):
        for name in DEAD_RULES:
            self.assertTrue(frappe.db.exists("Critical Operation Rule", name), name)

        execute()

        for name in DEAD_RULES:
            self.assertFalse(frappe.db.exists("Critical Operation Rule", name), name)
        for name in CONTROLS:
            self.assertTrue(frappe.db.exists("Critical Operation Rule", name), name)

    def test_a_second_run_is_a_no_op(self):
        execute()
        execute()
        for name in CONTROLS:
            self.assertTrue(frappe.db.exists("Critical Operation Rule", name), name)

    def test_the_list_has_no_duplicates_and_never_names_a_control(self):
        self.assertEqual(len(DEAD_RULES), len(set(DEAD_RULES)))
        self.assertFalse(set(DEAD_RULES) & set(CONTROLS))

    def test_the_fixtures_no_longer_ship_the_rows_but_still_ship_the_controls(self):
        shipped = _shipped_rule_names()
        self.assertEqual(sorted(set(DEAD_RULES) & shipped), [])
        # Control: the scan reads real rows. validate_migration_data is shipped for the surviving endpoint.
        self.assertIn("validate_migration_data", shipped)
        self.assertIn("get_member_age_distribution", shipped)

    def test_the_patch_is_registered_as_a_post_model_sync_fragment(self):
        fragments = Path(frappe.get_app_path("verenigingen", "patches.d", "post_model_sync"))
        lines = [
            line.strip()
            for path in fragments.glob("*.txt")
            for line in path.read_text().splitlines()
            if line.strip() and not line.startswith("#")
        ]
        self.assertIn(PATCH, lines)
