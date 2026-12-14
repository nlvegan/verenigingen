"""#2893: ARCHIVE has no storage, so it must fail closed.

Injection: payment_data/audit_logs are not live-capable, so the processors are
called DIRECTLY with dry_run=False (the engine gate would otherwise force
dry-run). Rows are real Mollie Audit Log rows; the retention clock is forced
through the real `timestamp` column.
"""

import frappe
from frappe.utils import add_days, now_datetime

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.core.compliance.data_retention_policy import (
    DataCategory,
    DataRetentionPolicy,
    RetentionAction,
)


class TestRetentionArchiveFailClosed(VereningingenTestCase):
    def _row(self, age_days):
        doc = frappe.get_doc(
            {
                "doctype": "Mollie Audit Log",
                "event_type": "webhook_received",
                "event_category": "webhook_processing",
                "severity": "info",
                "action": "payment_created",
                "status": "success",
                "description": "archive fail-closed row",
            }
        )
        doc.insert()  # runs as Administrator
        frappe.db.set_value("Mollie Audit Log", doc.name, "timestamp", add_days(now_datetime(), -age_days))
        self.track_doc("Mollie Audit Log", doc.name)
        return doc.name

    def _refusals(self):
        return frappe.db.count("Error Log", {"method": "Data retention archive refused"})

    def _submitted_payment_entry(self):
        pe = frappe.get_doc(
            {
                "doctype": "Payment Entry",
                "payment_type": "Receive",
                "party_type": "Customer",
                "party": "ORIG-PARTY",
                "reference_no": "ORIG-REF",
                "paid_amount": 100,
                "received_amount": 100,
            }
        )
        pe.flags.ignore_mandatory = True
        pe.flags.ignore_links = True
        pe.flags.ignore_validate = True
        pe.insert()  # runs as Administrator
        frappe.db.set_value("Payment Entry", pe.name, "docstatus", 1)
        self.track_doc("Payment Entry", pe.name)
        return pe.name

    def test_payment_archive_refuses_and_keeps_the_entry(self):
        self.expectErrorLog("Data retention archive refused")
        name = self._submitted_payment_entry()
        before = self._refusals()
        with self.assertRaises(RuntimeError):
            DataRetentionPolicy()._process_payment_data(
                add_days(now_datetime(), 1), RetentionAction.ARCHIVE, False
            )
        self.assertEqual(self._refusals(), before + 1)
        self.assertEqual(frappe.db.get_value("Payment Entry", name, "docstatus"), 1)
        self.assertEqual(frappe.db.get_value("Payment Entry", name, "party"), "ORIG-PARTY")

    def test_audit_log_archive_refuses_and_does_not_mark_archived(self):
        self.expectErrorLog("Data retention archive refused")
        aged = self._row(age_days=4000)
        policy = DataRetentionPolicy()
        cutoff = add_days(now_datetime(), -2555)
        before = self._refusals()
        with self.assertErrorLog("Data retention archive refused"):
            with self.assertRaises(RuntimeError):
                policy._process_audit_logs(cutoff, RetentionAction.ARCHIVE, False)
        self.assertEqual(self._refusals(), before + 1)
        self.assertFalse(frappe.db.get_value("Mollie Audit Log", aged, "archived"))
        self.assertTrue(frappe.db.exists("Mollie Audit Log", aged))

    def test_engine_reports_error_not_success(self):
        self.expectErrorLog("Data retention archive refused")
        aged = self._row(age_days=4000)
        policy = DataRetentionPolicy()
        policy.category_live_flags = {DataCategory.AUDIT_LOGS: True}
        from unittest.mock import patch

        from verenigingen.verenigingen_payments.core.compliance import data_retention_policy as m

        with patch.object(m, "LIVE_CAPABLE_CATEGORIES", {DataCategory.AUDIT_LOGS}):
            results = policy.apply_retention_policies(dry_run=False)
        self.assertTrue(any(e["category"] == "audit_logs" for e in results["errors"]), results["errors"])
        self.assertFalse(frappe.db.get_value("Mollie Audit Log", aged, "archived"))

    def test_archive_record_refuses_directly(self):
        self.expectErrorLog("Data retention archive refused")
        with self.assertRaises(RuntimeError):
            DataRetentionPolicy()._archive_record("Payment Entry", {"name": "PE-X"})

    def test_control_dry_run_audit_logs_unchanged(self):
        aged = self._row(age_days=4000)
        n = DataRetentionPolicy()._process_audit_logs(add_days(now_datetime(), -2555), RetentionAction.ARCHIVE, True)
        self.assertGreaterEqual(n, 1)
        self.assertFalse(frappe.db.get_value("Mollie Audit Log", aged, "archived"))
