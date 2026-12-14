"""#4218: _create_payment_history_alert must not commit the caller's transaction.

The alert is the last write of a scheduled job (or whitelisted request), and the
job/request commits at its end. A bare ``frappe.db.commit()`` inside the helper
makes the alert durable at once, so the test drain cannot remove it (one leaked
System Alert row per run of the validator tests) and everything the caller had
pending is committed mid-flight.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.utils.payment_history_validator import _create_payment_history_alert

# An implausible gap count that no other test or job produces, so the row this
# test created can be told apart from any other Payment History alert.
UNIQUE_MISSING_COUNT = 918273


def _alert_rows_4218():
    return frappe.get_all(
        "System Alert",
        filters={"message": ("like", f"%({UNIQUE_MISSING_COUNT} missing entries)%")},
        pluck="name",
    )


class TestPaymentHistoryAlertTransaction4218(FrappeTestCase):
    def tearDown(self):
        # Each test starts from a clean transaction, so the rows one test created
        # cannot be counted by the next (rows a regression committed are not undone).
        frappe.db.rollback()
        super().tearDown()

    def test_alert_is_created_inside_the_callers_transaction(self):
        """Control: the alert row exists after the call (fails if creation is removed)."""
        before = len(_alert_rows_4218())
        _create_payment_history_alert(UNIQUE_MISSING_COUNT, 0, 0)
        self.assertEqual(len(_alert_rows_4218()), before + 1)

    def test_alert_is_not_made_durable_by_the_helper_itself(self):
        """A rollback by the caller removes the alert: the helper committed nothing.

        Counts are a delta against a snapshot, so a marker row an earlier run left
        committed does not fail this test on fixed code.
        """
        before = len(_alert_rows_4218())
        _create_payment_history_alert(UNIQUE_MISSING_COUNT, 0, 0)
        self.assertEqual(len(_alert_rows_4218()), before + 1)
        frappe.db.rollback()
        self.assertEqual(
            len(_alert_rows_4218()), before, "the helper committed the caller's transaction (#4218)"
        )
