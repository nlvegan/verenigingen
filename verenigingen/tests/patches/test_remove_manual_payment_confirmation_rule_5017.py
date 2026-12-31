"""#5017: manual_payment_confirmation marked a donation as paid without a booking. It is gone.

Its Critical Operation Rule goes too. COR is excluded from the `fixtures` hook, so removing the fixture
row prunes nothing on existing sites; a patch does.

Runs inside the test transaction: the patch does not commit, so nothing leaks.
"""

import json
from pathlib import Path

import frappe
from frappe.modules import patch_handler
from frappe.tests.utils import FrappeTestCase

from verenigingen.patches.v2_2.remove_manual_payment_confirmation_critical_operation_rule_5017 import execute
from verenigingen.setup import patch_fragments
from verenigingen.tests.patches.test_remove_dead_chapter_board_permission_critical_operation_rules import (
    _insert_rule,
)

DEAD = "manual_payment_confirmation"
CONTROL_RULE = "manual_subscription_retry"  # an endpoint in the same module that stays
PATCH_PATH = "verenigingen.patches.v2_2.remove_manual_payment_confirmation_critical_operation_rule_5017"


class TestRemoveManualPaymentConfirmation5017(FrappeTestCase):
    def test_the_endpoint_is_gone_and_its_neighbour_remains(self):
        from verenigingen.verenigingen_payments.utils import payment_gateways

        self.assertFalse(hasattr(payment_gateways, DEAD))
        self.assertIn(getattr(payment_gateways, CONTROL_RULE), frappe.whitelisted)

    def test_the_patch_deletes_the_rule_can_run_twice_and_keeps_the_control(self):
        for name in (DEAD, CONTROL_RULE):
            frappe.db.delete("Critical Operation Rule", {"name": name})
            _insert_rule(name)
        self.assertTrue(frappe.db.exists("Critical Operation Rule", DEAD))

        execute()
        self.assertFalse(frappe.db.exists("Critical Operation Rule", DEAD))
        execute()

        self.assertFalse(frappe.db.exists("Critical Operation Rule", DEAD))
        self.assertTrue(frappe.db.exists("Critical Operation Rule", CONTROL_RULE))

    def test_the_fixture_no_longer_ships_the_row(self):
        fixture = Path(frappe.get_app_path("verenigingen")) / "fixtures" / "critical_operation_rule.json"
        names = {row["name"] for row in json.loads(fixture.read_text())}
        self.assertNotIn(DEAD, names)
        self.assertIn(CONTROL_RULE, names)  # control: the scan reads real rows

    def test_the_patch_is_registered(self):
        patch_fragments.install()
        self.assertIn(PATCH_PATH, patch_handler.get_patches_from_app("verenigingen"))
