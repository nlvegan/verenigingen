"""#5019: the Critical Operation Rules of the page's own import and of its debug functions are orphaned; sites
that imported them keep the rows (COR is not in the `fixtures` hook), so a patch deletes them.

Runs inside the test transaction: the patch does not commit, so nothing leaks.
"""

import json
from pathlib import Path

import frappe
from frappe.modules import patch_handler
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_dead_mt940_import_critical_operation_rules_5019 import execute
from verenigingen.setup import patch_fragments
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

DEAD = [
    "import_mt940_improved",
    "debug_mt940_import",
    "debug_mt940_import_detailed",
    "debug_mt940_import_improved",
    "debug_mt940_transaction_creation",
    "test_mt940_extraction",
]
# A similar name with a live endpoint: must survive.
CONTROL = "import_mt940_file"
PATCH_PATH = "verenigingen.patches.v2_2.remove_dead_mt940_import_critical_operation_rules_5019"


class TestRemoveDeadMT940ImportRules5019(FrappeTestCase):
    def test_execute_twice_deletes_the_dead_rules_and_keeps_the_control(self):
        for name in (*DEAD, CONTROL):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)
        for _ in range(2):
            execute()
            self.assertEqual(
                frappe.get_all("Critical Operation Rule", {"name": ["in", [*DEAD, CONTROL]]}, pluck="name"),
                [CONTROL],
            )

    def test_the_fixture_drops_the_dead_rows_and_keeps_the_control(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        self.assertFalse(names.intersection(DEAD))
        self.assertIn(CONTROL, names)

    def test_the_patch_is_registered(self):
        patch_fragments.install()
        self.assertIn(PATCH_PATH, patch_handler.get_patches_from_app("verenigingen"))
