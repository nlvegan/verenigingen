"""#4331: the payment-history alert goes through SystemAlert.create_alert (#3774 dedup).

It used to insert a System Alert directly with the generic alert_type "Warning", so every
hourly run piled up a new row while an identical alert was open, and routing it through
create_alert under "Warning" would have merged it with any unrelated Warning alert.

Real flow: real System Alert rows through the real helper and the real create_alert; nothing
is stubbed. Rows are found by a unique marker in the message (a rollback in tearDown removes
them; rows a regression committed are not undone, hence the delta-free marker lookups).
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.utils.payment_history_validator import _create_payment_history_alert
from verenigingen.verenigingen.doctype.system_alert.system_alert import SystemAlert

MARKER_COUNT_4331 = 635241
PAYMENT_HISTORY_ALERT_TYPE_4331 = "PAYMENT_HISTORY_SYNC"


def _payment_history_alert_rows_4331():
    return frappe.get_all(
        "System Alert",
        filters={"message": ("like", f"%({MARKER_COUNT_4331} missing entries)%")},
        fields=["name", "alert_type", "status", "occurrence_count"],
    )


class TestPaymentHistoryAlertDedup4331(FrappeTestCase):
    def setUp(self):
        super().setUp()
        # An unresolved alert of this type that another run left behind would be re-fired
        # instead of the row these tests create; resolve it inside this test's transaction.
        for name in frappe.get_all(
            "System Alert",
            filters={"alert_type": PAYMENT_HISTORY_ALERT_TYPE_4331, "status": ("in", ["Active", "Acknowledged"])},
            pluck="name",
        ):
            frappe.db.set_value("System Alert", name, "status", "Resolved")

    def tearDown(self):
        frappe.db.rollback()
        super().tearDown()

    def test_second_run_with_an_open_alert_refires_it_instead_of_inserting(self):
        _create_payment_history_alert(MARKER_COUNT_4331, 0, 0)
        _create_payment_history_alert(MARKER_COUNT_4331, 0, 0)

        rows = _payment_history_alert_rows_4331()
        self.assertEqual(len(rows), 1, "a second run piled up a second System Alert row (#4331)")
        self.assertEqual(rows[0].alert_type, PAYMENT_HISTORY_ALERT_TYPE_4331)
        self.assertEqual(rows[0].occurrence_count, 2)
        self.assertEqual(rows[0].status, "Active")

    def test_a_resolved_alert_is_not_refired(self):
        """Control: dedup covers the open alert only; once resolved, the next run raises a new one."""
        _create_payment_history_alert(MARKER_COUNT_4331, 0, 0)
        (first,) = _payment_history_alert_rows_4331()
        frappe.db.set_value("System Alert", first.name, "status", "Resolved")

        _create_payment_history_alert(MARKER_COUNT_4331, 0, 0)

        rows = _payment_history_alert_rows_4331()
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(r.status for r in rows), ["Active", "Resolved"])

    def test_an_unrelated_open_warning_alert_is_not_merged_into_it(self):
        """Control: another condition's open alert (type "Warning") is left alone and keeps its count."""
        unrelated = SystemAlert.create_alert("Warning", "MEDIUM", "unrelated warning 4331")
        self.assertIsNotNone(unrelated, "control fixture: the unrelated alert must exist")
        before = frappe.db.get_value("System Alert", unrelated.name, "occurrence_count")

        _create_payment_history_alert(MARKER_COUNT_4331, 0, 0)

        (row,) = _payment_history_alert_rows_4331()
        self.assertNotEqual(row.name, unrelated.name, "the payment-history alert was merged into a Warning alert")
        self.assertEqual(frappe.db.get_value("System Alert", unrelated.name, "occurrence_count"), before)
        self.assertEqual(
            frappe.db.get_value("System Alert", unrelated.name, "message"),
            "unrelated warning 4331",
            "the unrelated alert's message was overwritten",
        )
