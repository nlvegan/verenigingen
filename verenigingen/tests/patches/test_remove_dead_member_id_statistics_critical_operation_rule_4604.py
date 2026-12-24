"""#4604: the `get_member_id_statistics` Critical Operation Rule is orphaned once the endpoint is
deleted; older sites still hold the imported row (COR is not in the `fixtures` hook), so a patch
must delete it. The rows SHARED with the surviving member_utils copies must stay.

Runs inside the test transaction: the patch does not commit, so nothing leaks.
"""

import json
from pathlib import Path

import frappe
from frappe.modules import patch_handler
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_dead_member_id_statistics_critical_operation_rule_4604 import (
    DEAD_RULES,
    execute,
)
from verenigingen.setup import patch_fragments
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

DEAD = "get_member_id_statistics"
# Still served by member_utils.py (whitelisted there), so their rows must survive.
SHARED_WITH_MEMBER_UTILS = ["get_next_member_id_preview", "reset_member_id_counter"]
PATCH_PATH = "verenigingen.patches.v2_2.remove_dead_member_id_statistics_critical_operation_rule_4604"


class TestRemoveDeadMemberIdStatisticsRule4604(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (DEAD, *SHARED_WITH_MEMBER_UTILS):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_patch_names_exactly_the_one_orphaned_rule(self):
        self.assertEqual(DEAD_RULES, [DEAD])

    def test_execute_deletes_the_dead_rule_and_keeps_the_shared_ones(self):
        self.assertTrue(frappe.db.exists("Critical Operation Rule", DEAD))

        execute()

        self.assertFalse(frappe.db.exists("Critical Operation Rule", DEAD))
        for name in SHARED_WITH_MEMBER_UTILS:
            self.assertTrue(frappe.db.exists("Critical Operation Rule", name), name)

    def test_execute_is_idempotent(self):
        execute()
        execute()

        self.assertFalse(frappe.db.exists("Critical Operation Rule", DEAD))

    def test_the_fixture_drops_the_dead_row_and_keeps_the_shared_ones(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        self.assertNotIn(DEAD, names)
        for name in SHARED_WITH_MEMBER_UTILS:
            self.assertIn(name, names)  # control: the scan reads real rows

    def test_the_shared_rows_still_resolve_to_a_live_whitelisted_function(self):
        from verenigingen.verenigingen.doctype.member import member_utils

        for name in SHARED_WITH_MEMBER_UTILS:
            self.assertIn(getattr(member_utils, name), frappe.whitelisted, name)

    def test_the_patch_is_registered(self):
        patch_fragments.install()
        self.assertIn(PATCH_PATH, patch_handler.get_patches_from_app("verenigingen"))
