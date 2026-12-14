"""#854: audit-log Select fields must not be silently defaulted to their first option.

Frappe fills a Select that has no `default` with its FIRST option before validate()
runs, so `reqd` and the hand-written `if not self.<field>` guards never fired and an
omitted status was recorded as "success" / "info" in a compliance audit log.
"""

import unittest

import frappe
from frappe.utils import now

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

# (doctype, field, the first real option Frappe used to silently write)
SILENT_FIRST_OPTIONS = [
    ("SEPA Operation Audit Log", "operation_type", "sepa_mandate_link_update"),
    ("SEPA Operation Audit Log", "operation_status", "success"),
    ("API Audit Log", "event_type", "api_call_success"),
    ("API Audit Log", "severity", "info"),
]

SEPA_VALID = {
    "operation_type": "sepa_mandate_creation",
    "operation_status": "failed",
    "ip_address": "unknown",
    "user_agent": "unknown",
}
API_VALID = {"event_type": "system_error", "severity": "error", "user": "Administrator"}


class TestAuditLogSelectDefaults854(EnhancedTestCase):
    def _sepa(self, **omit_or_override):
        fields = {k: v for k, v in SEPA_VALID.items() if k not in omit_or_override}
        fields.update({k: v for k, v in omit_or_override.items() if v is not None})
        return frappe.get_doc(
            {
                "doctype": "SEPA Operation Audit Log",
                "timestamp": now(),
                "user": "Administrator",
                **fields,
            }
        )

    def _api(self, omit=None, **override):
        fields = {k: v for k, v in API_VALID.items() if k != omit}
        fields.update(override)
        return frappe.get_doc({"doctype": "API Audit Log", "timestamp": now(), **fields})

    def test_every_field_offers_a_blank_first_option(self):
        for doctype, fieldname, silent in SILENT_FIRST_OPTIONS:
            options = frappe.get_meta(doctype).get_field(fieldname).options.split("\n")
            self.assertEqual(options[0], "", f"{doctype}.{fieldname} would still default to {silent!r}")
            self.assertIn(silent, options, "control: the real option must remain selectable")

    def test_sepa_omitted_status_is_rejected_not_recorded_as_success(self):
        doc = self._sepa(operation_status=None)
        with self.assertRaises(frappe.ValidationError):
            doc.insert()

    def test_sepa_omitted_type_is_rejected(self):
        doc = self._sepa(operation_type=None)
        with self.assertRaises(frappe.ValidationError):
            doc.insert()

    def test_api_omitted_event_type_is_rejected(self):
        with self.assertRaises(frappe.ValidationError):
            self._api(omit="event_type").insert()

    def test_api_omitted_severity_is_rejected(self):
        with self.assertRaises(frappe.ValidationError):
            self._api(omit="severity").insert()

    def test_explicit_values_still_insert_and_keep_their_value(self):
        # Control: every real option, including the ones that used to be the silent first one.
        for status in ("success", "failed", "partial", "blocked"):
            doc = self._sepa(operation_status=status).insert()
            self.assertEqual(doc.operation_status, status)
        doc = self._sepa(operation_type="sepa_mandate_link_update").insert()
        self.assertEqual(doc.operation_type, "sepa_mandate_link_update")
        for severity in ("info", "warning", "error", "critical"):
            doc = self._api(severity=severity).insert()
            self.assertEqual(doc.severity, severity)
        doc = self._api(event_type="api_call_success").insert()
        self.assertEqual(doc.event_type, "api_call_success")

    def test_real_writer_batch_log_still_persists(self):
        from verenigingen.verenigingen_payments.utils.sepa_utilities import BatchLoggingUtilities

        batch = f"B854-{frappe.generate_hash(length=6)}"
        BatchLoggingUtilities.add_to_batch_log(batch, "warn", "Warning")
        row = frappe.db.get_value(
            "SEPA Operation Audit Log",
            {"link_name": batch},
            ["operation_type", "operation_status"],
            as_dict=True,
        )
        self.assertIsNotNone(row, "batch-log writer lost its audit row")
        self.assertEqual((row.operation_type, row.operation_status), ("sepa_bulk_operation", "partial"))

    def test_real_writer_api_audit_event_persists(self):
        from verenigingen.utils.security.audit_logging import get_audit_logger

        event_id = get_audit_logger().log_event("system_error", severity="error", check_alerts=False)
        self.assertTrue(frappe.db.exists("API Audit Log", {"event_id": event_id}), "audit writer lost its row")


if __name__ == "__main__":
    unittest.main()
