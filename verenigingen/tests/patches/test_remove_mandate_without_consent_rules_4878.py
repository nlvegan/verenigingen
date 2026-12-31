"""#4878: the two endpoints that made an active SEPA mandate without the member's consent are gone.

Their Critical Operation Rules go too. COR is excluded from the `fixtures` hook, so removing the fixture
rows prunes nothing on existing sites; a patch does.

Runs inside the test transaction: the patch does not commit, so nothing leaks.
"""

import json
from pathlib import Path

import frappe
from frappe.modules import patch_handler
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_mandate_without_consent_critical_operation_rules_4878 import (
    DEAD_RULES,
    execute,
)
from verenigingen.setup import patch_fragments
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

DEAD = ["create_missing_sepa_mandates", "fix_specific_member_sepa_mandate"]
CONTROL_RULE = "detect_sepa_mandate_inconsistencies"  # an endpoint in the same module that stays
PATCH_PATH = "verenigingen.patches.v2_2.remove_mandate_without_consent_critical_operation_rules_4878"


class TestRemoveMandateWithoutConsentRules4878(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for name in (*DEAD, CONTROL_RULE):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)

    def test_the_endpoints_are_gone_and_the_checks_remain(self):
        from verenigingen.verenigingen_payments.api import sepa_mandate_management as module

        for name in DEAD:
            self.assertFalse(hasattr(module, name), name)
        self.assertIn(getattr(module, CONTROL_RULE), frappe.whitelisted)

    def test_execute_deletes_the_rules_and_keeps_the_control(self):
        self.assertEqual(sorted(DEAD_RULES), DEAD)
        for name in DEAD:
            self.assertTrue(frappe.db.exists("Critical Operation Rule", name), name)

        execute()
        execute()  # idempotent

        for name in DEAD:
            self.assertFalse(frappe.db.exists("Critical Operation Rule", name), name)
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL_RULE))

    def test_the_fixture_no_longer_ships_the_rows(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        self.assertFalse(names.intersection(DEAD))
        self.assertIn(CONTROL_RULE, names)  # control: the scan reads real rows

    def test_the_patch_is_registered(self):
        patch_fragments.install()
        self.assertIn(PATCH_PATH, patch_handler.get_patches_from_app("verenigingen"))
