"""#3425: 'Suspend Memberships' is refused by execute_bulk_payment_action's valid_actions
list before any per-member branch is reached (the option was removed from the dialog in
#680), so the server-side ``elif`` for it was unreachable and has been deleted.

This pins the refusal itself: it passes both with and without the dead branch.
"""

import frappe

from verenigingen.api.payment_processing import execute_bulk_payment_action
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

OFFERED = [
    "Send Payment Reminders",
    "Create Payment Plan",
    "Mark for Collection Agency",
    "Apply Late Fees",
]


class TestBulkActionSuspendRefused3425(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")

    def _call(self, action):
        return execute_bulk_payment_action(action=action, apply_to="All Visible Records", filters="{}")

    def test_suspend_memberships_is_refused_with_the_valid_action_list(self):
        result = self._call("Suspend Memberships")
        self.assertFalse(result.get("success"), result)
        message = str(result.get("message") or result.get("error") or result)
        self.assertIn("Invalid action", message)
        self.assertIn(", ".join(OFFERED), message)
        self.assertNotIn("Suspend Memberships,", message)  # not offered in the list

    def test_an_offered_action_is_not_refused_as_invalid(self):
        # control: the refusal above is specific to the unlisted action, not to every call
        result = self._call("Apply Late Fees")
        self.assertNotIn("Invalid action", str(result))
