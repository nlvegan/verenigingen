"""pain.008 DtOfSgntr and DbtrAgt come from the row's ACTIVE mandate, not the row (#3486, ruling #3048).

Real adapter + generator on a real Direct Debit Batch with a real SEPA Mandate. The
row copies (`mandate_sign_date`, `bic`) are set to values that differ from the
mandate's, and the generated XML is parsed.
"""

import xml.etree.ElementTree as ET

import frappe
from frappe.utils import getdate

from verenigingen.tests.sepa.test_sepa_sequence_type_compliance import _q, _SEPASeqBase
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import get_sepa_xml_adapter
from verenigingen.verenigingen_payments.utils.sepa_xml_enhanced_generator import derive_bic_from_iban

MANDATE_SIGN_DATE = "2025-03-04"
MANDATE_BIC = "INGBNL2A"
ROW_SIGN_DATE = "1999-12-31"
ROW_BIC = "RABONL2U"


def _fields(xml_string):
    root = ET.fromstring(xml_string)
    sign = [e.text for e in root.findall(f".//{_q('DtOfSgntr')}")]
    bic = [e.text for e in root.findall(f".//{_q('DbtrAgt')}//{_q('BICFI')}")]
    return sign, bic


class TestMandateFieldsFromActiveMandate3486(_SEPASeqBase):
    def _batch(self, row_sign_date, row_bic):
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=1)
        self._track("Direct Debit Batch", batch.name)
        row = batch.invoices[0]
        self._set_mandate(row, {"sign_date": MANDATE_SIGN_DATE, "bic": MANDATE_BIC})
        row.mandate_sign_date = row_sign_date
        row.bic = row_bic
        return batch

    @staticmethod
    def _set_mandate(row, values):
        frappe.db.set_value("SEPA Mandate", {"mandate_id": row.mandate_reference, "status": "Active"}, values)

    @staticmethod
    def _xml(batch):
        # Deliberately no clear_cache(): the adapter is a process singleton.
        return _fields(
            get_sepa_xml_adapter().generate_xml_for_batch(
                batch_doc=batch, message_id="MSG-3486", payment_info_id="PMT-3486"
            )
        )

    def _assert_mandate_values(self, sign, bic, expected_sign=MANDATE_SIGN_DATE):
        self.assertEqual([str(getdate(s)) for s in sign], [expected_sign])
        self.assertEqual(bic, [MANDATE_BIC])

    def test_a_differing_row_sign_date_and_bic_lose_to_the_mandate(self):
        self._assert_mandate_values(*self._xml(self._batch(ROW_SIGN_DATE, ROW_BIC)))

    def test_control_row_matching_the_mandate_is_unchanged(self):
        self._assert_mandate_values(*self._xml(self._batch(MANDATE_SIGN_DATE, MANDATE_BIC)))

    def test_blank_row_values_still_read_the_mandate(self):
        self._assert_mandate_values(*self._xml(self._batch(None, None)))

    def test_a_corrected_mandate_date_is_read_on_the_next_generation(self):
        """A stale singleton cache would send the old date for the second batch."""
        first = self._batch(None, None)
        self._xml(first)
        self._set_mandate(first.invoices[0], {"sign_date": "2025-06-07"})
        self._assert_mandate_values(*self._xml(first), expected_sign="2025-06-07")

    def test_a_row_sign_date_is_not_a_fallback_when_the_mandate_is_not_active(self):
        """Wrong fix: 'mandate date first, row date when the mandate is missing'. A row
        whose mandate is no longer Active must be refused under strict mode, not shipped
        with the row's own date."""
        batch = self._batch("2024-02-02", None)
        row = batch.invoices[0]
        self._set_mandate(row, {"status": "Cancelled"})
        original = frappe.db.get_single_value("Verenigingen Settings", "sepa_strict_mandate_validation")
        frappe.db.set_single_value("Verenigingen Settings", "sepa_strict_mandate_validation", 1)
        self.addCleanup(
            frappe.db.set_single_value,
            "Verenigingen Settings",
            "sepa_strict_mandate_validation",
            original or 0,
        )
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._xml(batch)
        self.assertIn(row.mandate_reference, str(ctx.exception))

    def test_a_mandate_without_a_bic_does_not_borrow_the_rows(self):
        """Wrong fix: 'mandate BIC, else row BIC'. The mandate has none, so the BIC is
        derived from the IBAN as for any blank BIC, never the row's."""
        batch = self._batch(MANDATE_SIGN_DATE, None)
        row = batch.invoices[0]
        derived = derive_bic_from_iban(row.iban)
        self.assertTrue(derived, "premise: the fixture IBAN yields a derived BIC")
        row.bic = "TRIONL2U" if derived != "TRIONL2U" else "RABONL2U"
        self._set_mandate(row, {"bic": None})
        _, bic = self._xml(batch)
        self.assertEqual(bic, [derived])
        self.assertNotEqual(bic, [row.bic])
