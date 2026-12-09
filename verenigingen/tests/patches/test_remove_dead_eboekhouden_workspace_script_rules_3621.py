"""#3621: the Critical Operation Rules of the three deleted e-Boekhouden workspace scripts are pruned.

COR is excluded from the `fixtures` hook, so dropping the fixture rows prunes nothing on existing
sites; a patch does. Runs inside the test transaction: the patch does not commit.
"""

import json
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_dead_eboekhouden_workspace_script_critical_operation_rules_3621 import (
    DEAD_RULES,
    execute,
)
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

# `fix_workspace` is a live click command in commands/workspace.py, not one of the deleted scripts' functions.
CONTROL_RULE = "fix_workspace"


class TestRemoveDeadEboekhoudenWorkspaceScriptRules(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*DEAD_RULES, CONTROL_RULE):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_fixture_no_longer_ships_the_rows(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        for name in DEAD_RULES:
            self.assertNotIn(name, names)
        self.assertIn(CONTROL_RULE, names)  # control: the scan reads real rows

    def test_execute_deletes_the_rules_and_keeps_the_control(self):
        self.assertEqual(len(DEAD_RULES), 4)
        for name in DEAD_RULES:
            self.assertTrue(frappe.db.exists("Critical Operation Rule", name))

        execute()
        execute()  # idempotent

        for name in DEAD_RULES:
            self.assertFalse(frappe.db.exists("Critical Operation Rule", name), name)
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL_RULE))
