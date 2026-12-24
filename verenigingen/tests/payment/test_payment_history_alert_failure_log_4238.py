"""#4238: a failed payment-history alert insert must leave an Error Log row.

The except branch used to log through ``frappe.logger()``, which writes only to a rotating
file that nobody reads (CI never shows it), so staff never learned the integrity alert was
not raised.

Fault injection: ``Document.insert`` is patched to raise for the System Alert doctype only
(there is no natural way to make a valid System Alert insert fail). Everything else in
``_create_payment_history_alert`` runs for real. ``tabError Log`` is MyISAM (not rolled
back), so rows are found by a unique marker and deleted in cleanup.
"""

from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.tests.utils import FrappeTestCase

from verenigingen.utils.payment_history_validator import _create_payment_history_alert

# Implausible gap count: marks rows this test created, in the alert message and the Error Log.
MARKER_COUNT_4238 = 746519
ALERT_FAILURE_TITLE_4238 = "Payment History Alert Creation Failed"

_real_insert_4238 = Document.insert


def _insert_failing_for_system_alert_4238(self, *args, **kwargs):
    if self.doctype == "System Alert":
        raise frappe.ValidationError("injected System Alert insert failure 4238")
    return _real_insert_4238(self, *args, **kwargs)


def _error_log_rows_4238():
    return frappe.get_all(
        "Error Log",
        filters={"method": ALERT_FAILURE_TITLE_4238, "error": ("like", f"%{MARKER_COUNT_4238} missing%")},
        fields=["name", "error"],
    )


def _create_alert_cause_rows_4238():
    return frappe.get_all(
        "Error Log",
        filters={"error": ("like", "%injected System Alert insert failure 4238%")},
        pluck="name",
    )


class TestPaymentHistoryAlertFailureLog4238(FrappeTestCase):
    def tearDown(self):
        frappe.db.rollback()
        for row in _error_log_rows_4238():
            frappe.db.delete("Error Log", {"name": row.name})
        for name in _create_alert_cause_rows_4238():
            frappe.db.delete("Error Log", {"name": name})
        super().tearDown()

    def test_failed_alert_insert_writes_an_error_log_row(self):
        with patch.object(Document, "insert", _insert_failing_for_system_alert_4238):
            _create_payment_history_alert(MARKER_COUNT_4238, 0, 0)
        rows = _error_log_rows_4238()
        self.assertEqual(len(rows), 1, "failed alert insert left no Error Log row (#4238)")
        # The cause is in create_alert's own row (it swallows the failure and returns None, #4331),
        # which our row points at; the row we write must name that, not drop the cause silently.
        self.assertIn("create_alert returned None", rows[0].error)
        self.assertEqual(
            len(_create_alert_cause_rows_4238()),
            1,
            "the injected cause is not in any Error Log row, so staff could not find why (#4238)",
        )

    def test_successful_alert_insert_writes_no_error_log_row(self):
        """Control: the happy path logs nothing (a row here would mean the log fires always)."""
        _create_payment_history_alert(MARKER_COUNT_4238, 0, 0)
        self.assertEqual(_error_log_rows_4238(), [])
        self.assertEqual(
            frappe.db.count("System Alert", {"message": ("like", f"%({MARKER_COUNT_4238} missing entries)%")}),
            1,
        )

    def test_create_alert_raising_writes_an_error_log_row_with_the_exception_text(self):
        """Fault injection at the boundary: ``SystemAlert.create_alert`` is made to RAISE (it
        normally swallows its own failures and returns None, so the outer ``except`` in
        ``_create_payment_history_alert`` is otherwise unreachable). Everything else runs for real.

        # Mock justified: no natural way to make create_alert raise past its own try/except.
        """
        from verenigingen.verenigingen.doctype.system_alert.system_alert import SystemAlert

        with patch.object(SystemAlert, "create_alert", side_effect=RuntimeError("create_alert raised 4331b")):
            _create_payment_history_alert(MARKER_COUNT_4238, 0, 0)
        rows = _error_log_rows_4238()
        self.assertEqual(len(rows), 1)
        self.assertIn("create_alert raised 4331b", rows[0].error)

