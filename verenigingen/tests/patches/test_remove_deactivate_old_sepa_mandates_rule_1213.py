"""#1213: `deactivate_old_sepa_mandates` is deleted together with its Critical Operation Rule.

COR is excluded from the `fixtures` hook, so removing the fixture row prunes nothing on existing
sites; a patch does. Also pins that the dead entry points are gone and the live path remains.

Runs inside the test transaction: the patch does not commit, so nothing leaks.
"""

import json
from pathlib import Path

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_deactivate_old_sepa_mandates_critical_operation_rule_1213 import (
    DEAD_RULES,
    execute,
)
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

# A SEPA rule that stays in the fixture: the control.
CONTROL_RULE = "refresh_sepa_mandates"


class TestRemoveDeactivateOldSepaMandatesRule(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*DEAD_RULES, CONTROL_RULE):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_fixture_no_longer_ships_the_row(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        self.assertNotIn("deactivate_old_sepa_mandates", names)
        self.assertIn(CONTROL_RULE, names)  # control: the scan reads real rows

    def test_execute_deletes_the_rule_and_keeps_the_control(self):
        self.assertEqual(DEAD_RULES, ["deactivate_old_sepa_mandates"])
        self.assertTrue(frappe.db.exists("Critical Operation Rule", "deactivate_old_sepa_mandates"))

        execute()
        execute()  # idempotent

        self.assertFalse(frappe.db.exists("Critical Operation Rule", "deactivate_old_sepa_mandates"))
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL_RULE))

    def test_the_dead_entry_points_are_gone_and_the_live_path_remains(self):
        from verenigingen.api.member import sepa_api
        from verenigingen.services.payment import sepa_mandate_manager as manager_module

        manager_cls = manager_module.SEPAMandateManager
        self.assertFalse(hasattr(manager_cls, "deactivate_mandates_for_iban_change"))
        self.assertFalse(hasattr(manager_module, "deactivate_mandates_for_iban_change_api"))
        self.assertFalse(hasattr(sepa_api, "deactivate_old_sepa_mandates"))
        # control: the daily scheduler's implementation is the one that stays
        self.assertTrue(hasattr(manager_cls, "_deactivate_mandate_for_iban_change"))
        self.assertTrue(hasattr(sepa_api, "refresh_sepa_mandates"))
