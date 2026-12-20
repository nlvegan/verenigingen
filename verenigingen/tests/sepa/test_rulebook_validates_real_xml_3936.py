"""validate_batch_against_rulebook judges the pain.008 the app sends (#3936).

Real adapter + real rulebook on a real Direct Debit Batch with a real SEPA Mandate.
The rulebook's MND005 (mandate older than 36 months) reads ``DtOfSgntr``. The retired
second builder stamped today on every transaction, so it could never see an old
mandate; the file the app actually sends carries the mandate's own sign date.
"""

import xml.etree.ElementTree as ET
from unittest.mock import patch

import frappe
from frappe.utils import add_months, getdate

from verenigingen.tests.sepa.test_sepa_sequence_type_compliance import _q, _SEPASeqBase
from verenigingen.verenigingen_payments.api import sepa_batch_notifications
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter
from verenigingen.verenigingen_payments.utils import sepa_rulebook_validator as rulebook_module
from verenigingen.verenigingen_payments.utils.sepa_rulebook_validator import (
    SEPARulebookValidator,
    validate_batch_against_rulebook,
)

BUILD_ERROR_TITLE = "SEPA XML Adapter - Transaction Build Error"


class TestRulebookValidatesTheRealXml3936(_SEPASeqBase):
    def _batch_with_mandate_signed(self, sign_date, invoice_count=1):
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=invoice_count)
        self._track("Direct Debit Batch", batch.name)
        for row in batch.invoices:
            frappe.db.set_value(
                "SEPA Mandate",
                {"mandate_id": row.mandate_reference, "status": "Active"},
                "sign_date",
                sign_date,
            )
        return batch

    def _validate_capturing_xml(self, batch_name):
        """Run the endpoint, passing the XML it validated through (no stub: the real
        rulebook still runs) so a test can assert on what was actually validated."""
        seen = []
        real = SEPARulebookValidator.validate_sepa_xml

        def spy(validator, xml_content, *args, **kwargs):
            seen.append(xml_content)
            return real(validator, xml_content, *args, **kwargs)

        original = rulebook_module.SEPARulebookValidator.validate_sepa_xml
        rulebook_module.SEPARulebookValidator.validate_sepa_xml = spy
        try:
            result = validate_batch_against_rulebook(batch_name)
        finally:
            rulebook_module.SEPARulebookValidator.validate_sepa_xml = original
        self.assertTrue(result.get("success"), result)
        self.assertEqual(len(seen), 1)
        return result, seen[0]

    @staticmethod
    def _sign_dates(xml_content):
        root = ET.fromstring(xml_content)
        return [e.text for e in root.findall(f".//{_q('DtOfSgntr')}")]

    def _mnd005(self, result):
        return [i for i in result["validation_result"]["issues"] if i["rule_id"] == "MND005"]

    def test_an_old_mandate_is_flagged_on_its_real_sign_date(self):
        old = str(add_months(getdate(), -50))
        batch = self._batch_with_mandate_signed(old)
        result, xml_content = self._validate_capturing_xml(batch.name)
        self.assertEqual(self._sign_dates(xml_content), [old])
        flagged = self._mnd005(result)
        self.assertEqual([i["element_value"] for i in flagged], [old], result["validation_result"])

    def test_control_a_recent_mandate_is_not_flagged(self):
        recent = str(add_months(getdate(), -2))
        batch = self._batch_with_mandate_signed(recent)
        result, xml_content = self._validate_capturing_xml(batch.name)
        self.assertEqual(self._sign_dates(xml_content), [recent])
        self.assertEqual(self._mnd005(result), [])

    def test_validating_does_not_generate_the_batch(self):
        """The real builder persists (message id, status, File, row state, totals, batch_log,
        Error Log, alert mail); a validation call must leave all of it alone.

        Two rows: one valid so the build succeeds, one with a bad IBAN so the leave-out path
        runs. The alert is switched on and given a recipient, so a mail WOULD be sent if the
        dry run let it through. frappe.sendmail is spied on, not stubbed.
        """
        batch = self._batch_with_mandate_signed(str(add_months(getdate(), -2)), invoice_count=2)
        bad_row, good_row = batch.invoices[0].name, batch.invoices[1].name
        # Since #3942 the IBAN sent is the Active mandate's, so the bad IBAN lives on the mandate
        # (db.set_value, as for the row: the doctype validation would refuse it).
        frappe.db.set_value("Direct Debit Batch Invoice", bad_row, "iban", "NL00INVALID")
        bad_mandate = batch.invoices[0].mandate_reference
        self.assertNotEqual(bad_mandate, batch.invoices[1].mandate_reference)
        frappe.db.set_value("SEPA Mandate", {"mandate_id": bad_mandate, "status": "Active"}, "iban", "NL00INVALID")
        batch_fields = ["status", "sepa_file", "sepa_file_generated", "sepa_message_id", "entry_count"]
        batch_fields += ["total_amount", "batch_log"]
        before = frappe.db.get_value("Direct Debit Batch", batch.name, batch_fields, as_dict=True)
        rows_before = [
            frappe.db.get_value("Direct Debit Batch Invoice", r, ["status", "result_code"], as_dict=True)
            for r in (bad_row, good_row)
        ]
        files_before = frappe.db.count("File", {"attached_to_name": batch.name})
        errors_before = frappe.db.count("Error Log", {"method": BUILD_ERROR_TITLE})
        mails = []
        real_sendmail = frappe.sendmail

        def spy_sendmail(*args, **kwargs):
            mails.append(kwargs.get("subject"))
            return real_sendmail(*args, **kwargs)

        with (
            patch.object(sepa_batch_notifications, "_is_enabled", lambda key: True),
            patch.object(SEPAXMLAdapter, "_get_financial_admin_emails", lambda self: ["fa@example.com"]),
            patch.object(frappe, "sendmail", spy_sendmail),
        ):
            result, xml_content = self._validate_capturing_xml(batch.name)

        self.assertEqual(result["xml_generation_info"]["skipped_transactions"], 1, result)
        self.assertEqual(len(self._sign_dates(xml_content)), 1)
        after = frappe.db.get_value("Direct Debit Batch", batch.name, batch_fields, as_dict=True)
        rows_after = [
            frappe.db.get_value("Direct Debit Batch Invoice", r, ["status", "result_code"], as_dict=True)
            for r in (bad_row, good_row)
        ]
        self.assertEqual(after, before)
        self.assertEqual(rows_after, rows_before)
        self.assertEqual(frappe.db.count("File", {"attached_to_name": batch.name}), files_before)
        self.assertEqual(frappe.db.count("Error Log", {"method": BUILD_ERROR_TITLE}), errors_before)
        self.assertEqual(mails, [])

    def test_blank_currency_row_is_refused_not_validated_as_eur(self):
        """#1464 held on the retired builder; the real one must refuse it too."""
        batch = self._batch_with_mandate_signed(str(add_months(getdate(), -2)))
        frappe.db.set_value(
            "Direct Debit Batch Invoice", batch.invoices[0].name, "currency", "", update_modified=False
        )
        result = validate_batch_against_rulebook(batch.name)
        self.assertFalse(result["success"], result)
        self.assertIn("EUR currency is supported", result["error"])

    def test_missing_batch_is_a_failure_result(self):
        result = validate_batch_against_rulebook("DDB-DOES-NOT-EXIST-3936")
        self.assertFalse(result["success"])
