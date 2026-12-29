"""#796: generate_sepa_xml_for_batch advances status to 'Generated' ONLY from Draft/Validated.

Maintainer ruling (2026-12-04, option 1): 'Partially Collected' / 'Partially Failed' (and any
later status) survive an XML regeneration; ``sepa_file_generated`` already records that the
XML exists.

Probe shortcut, stated: the starting status is written with ``frappe.db.set_value``. The
real producer of 'Partially Collected' is the collection shortfall branch in
``sepa_batch_processor`` and of 'Partially Failed' the return-file processor; both need a
full collection / bank-return flow that is covered elsewhere. The XML builder is stubbed
(settings are absent on test sites) so the real status write is reached.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.sepa.test_batch_processing_service_happy_path import _SubmittedBatchBase
from verenigingen.tests.support.direct_debit_file import direct_debit_file
from verenigingen.verenigingen_payments.services.sepa_xml_generation_service import sepa_xml_service


class TestGeneratedOnlyFromDraft796(_SubmittedBatchBase):
    def setUp(self):
        super().setUp()
        self.batch = self._submitted_batch(invoice_count=1)
        # Seeded (not mocked below validation): the REAL validate_sepa_configuration runs on it.
        patcher = patch.object(
            sepa_xml_service.config_service,
            "get_sepa_settings",
            return_value={
                "organization_name": "Test Vereniging",
                "creditor_id": "NL98ZZZ999999990000",
                "bic": "ABNANL2A",
                "iban": "NL91ABNA0417164300",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _regenerate_from(self, status):
        frappe.db.set_value("Direct Debit Batch", self.batch.name, "status", status, update_modified=False)
        self.batch.reload()
        # Mock justified: XML builder boundary only, so the real status write is reached
        with patch.object(
            sepa_xml_service.xml_adapter,
            "generate_xml_for_batch",
            return_value=direct_debit_file(message_id=f"{self.batch.name[-20:]}-{len(status)}"),
        ):
            sepa_xml_service.generate_sepa_xml_for_batch(self.batch)
        return frappe.db.get_value("Direct Debit Batch", self.batch.name, "status")

    def test_partially_collected_survives_regeneration(self):
        self.assertEqual(self._regenerate_from("Partially Collected"), "Partially Collected")

    def test_partially_failed_survives_regeneration(self):
        self.assertEqual(self._regenerate_from("Partially Failed"), "Partially Failed")

    def test_control_draft_still_becomes_generated(self):
        self.assertEqual(self._regenerate_from("Draft"), "Generated")
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", self.batch.name, "sepa_file_generated"), 1)

    def test_a_stale_in_memory_status_does_not_decide(self):
        """The DB value decides: a doc loaded as Draft but now Partially Collected is kept."""
        frappe.db.set_value(
            "Direct Debit Batch", self.batch.name, "status", "Partially Collected", update_modified=False
        )
        self.batch.status = "Draft"
        with patch.object(
            sepa_xml_service.xml_adapter,
            "generate_xml_for_batch",
            return_value=direct_debit_file(message_id=f"{self.batch.name[-20:]}-stale"),
        ):
            sepa_xml_service.generate_sepa_xml_for_batch(self.batch)
        self.assertEqual(
            frappe.db.get_value("Direct Debit Batch", self.batch.name, "status"), "Partially Collected"
        )
