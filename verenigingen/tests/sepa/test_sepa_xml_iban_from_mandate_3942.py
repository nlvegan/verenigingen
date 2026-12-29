"""pain.008 DbtrAcct IBAN comes from the row's ACTIVE mandate, with its BIC and MndtId (#3942).

Real adapter + generator on a real Direct Debit Batch with real SEPA Mandates. The
mandate is edited in place through ``doc.save()`` (which the doctype accepts while the
mandate stays Active), the batch row keeps the old IBAN, and the generated XML is parsed
per transaction, so IBAN, BIC, MndtId and DtOfSgntr are compared as one DrctDbtTxInf.
"""

import xml.etree.ElementTree as ET

import frappe

from verenigingen.tests.sepa.test_sepa_sequence_type_compliance import _q, _SEPASeqBase
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import get_sepa_xml_adapter

NEW_BIC = "RABONL2U"
OLD_BIC = "ABNANL2A"
CANCELLED_BIC = "TRIONL2U"


def _transactions_3942(xml_string):
    out = []
    for tx in ET.fromstring(xml_string).findall(f".//{_q('DrctDbtTxInf')}"):
        out.append(
            {
                "iban": (tx.findtext(f"./{_q('DbtrAcct')}//{_q('IBAN')}") or "").replace(" ", ""),
                "bic": tx.findtext(f"./{_q('DbtrAgt')}//{_q('BICFI')}"),
                "mndt": tx.findtext(f".//{_q('MndtId')}"),
                "signed": tx.findtext(f".//{_q('DtOfSgntr')}"),
            }
        )
    return out


class TestSepaXmlIbanFromActiveMandate3942(_SEPASeqBase):
    def _batch_with_edited_mandate(self):
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=1)
        self._track("Direct Debit Batch", batch.name)
        row = batch.invoices[0]
        row.bic = OLD_BIC
        mandate = frappe.get_doc("SEPA Mandate", {"mandate_id": row.mandate_reference, "status": "Active"})
        self.row_iban = row.iban
        self.new_iban = self._sepa.generate_test_iban(bank_bic=NEW_BIC)
        self.assertNotEqual(self.new_iban, self.row_iban, "premise: the edited IBAN differs from the row's")
        mandate.iban = self.new_iban
        mandate.bic = NEW_BIC
        mandate.save()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Active")
        return batch

    @staticmethod
    def _xml_3942(batch):
        # Deliberately no clear_cache(): the adapter is a process singleton.
        return _transactions_3942(
            get_sepa_xml_adapter().generate_xml_for_batch(
                batch_doc=batch, message_id="MSG-3942", payment_info_id="PMT-3942"
            )
        )

    def test_an_edited_mandate_iban_wins_over_the_row_and_pairs_with_its_bic(self):
        batch = self._batch_with_edited_mandate()
        (tx,) = self._xml_3942(batch)
        self.assertEqual(
            (tx["iban"], tx["bic"], tx["mndt"]),
            (self.new_iban.replace(" ", ""), NEW_BIC, batch.invoices[0].mandate_reference),
        )

    def test_control_an_unedited_mandate_is_unchanged(self):
        batch = self._sepa.create_test_direct_debit_batch(invoice_count=1)
        self._track("Direct Debit Batch", batch.name)
        row = batch.invoices[0]
        mandate_bic = frappe.db.get_value(
            "SEPA Mandate", {"mandate_id": row.mandate_reference, "status": "Active"}, "bic"
        )
        (tx,) = self._xml_3942(batch)
        self.assertEqual((tx["iban"], tx["bic"]), (row.iban.replace(" ", ""), mandate_bic))

    def test_a_cancelled_older_mandate_of_the_member_never_supplies_the_iban(self):
        """Wrong fix: 'pick a mandate of the member'. The member also has a Cancelled
        mandate with its own IBAN and BIC; the row's Active mandate must win."""
        batch = self._batch_with_edited_mandate()
        row = batch.invoices[0]
        for backdate in (True, False):  # one older and one newer than the Active mandate
            other = self._sepa.create_test_sepa_mandate(
                member=row.member,
                iban=self._sepa.generate_test_iban(bank_bic=CANCELLED_BIC),
                bic=CANCELLED_BIC,
                status="Cancelled",
            )
            self._track("SEPA Mandate", other.name)
            if backdate:
                # Probe shortcut: only the creation timestamp, so "first by creation" is the Cancelled one.
                frappe.db.set_value("SEPA Mandate", other.name, "creation", "2000-01-01 00:00:00")
        (tx,) = self._xml_3942(batch)
        self.assertEqual(
            (tx["iban"], tx["bic"], tx["mndt"]),
            (self.new_iban.replace(" ", ""), NEW_BIC, row.mandate_reference),
        )

    def test_another_active_mandate_of_the_member_never_supplies_the_iban(self):
        """Wrong fix: 'oldest Active mandate of the member'. The app refuses a second
        Active mandate for the SAME purpose (error: "already has an active SEPA mandate
        for memberships"), so the closest legal state is a second Active mandate for
        donations only, with its own IBAN and BIC, older than the row's mandate."""
        batch = self._batch_with_edited_mandate()
        row = batch.invoices[0]
        other = self._sepa.create_test_sepa_mandate(
            member=row.member,
            iban=self._sepa.generate_test_iban(bank_bic=CANCELLED_BIC),
            bic=CANCELLED_BIC,
            used_for_memberships=0,
            used_for_donations=1,
        )
        self._track("SEPA Mandate", other.name)
        self.assertEqual(frappe.db.get_value("SEPA Mandate", other.name, "status"), "Active")
        # Probe shortcut: only the creation timestamp, so "oldest Active" is the other one.
        frappe.db.set_value("SEPA Mandate", other.name, "creation", "2000-01-01 00:00:00")
        (tx,) = self._xml_3942(batch)
        self.assertEqual(
            (tx["iban"], tx["bic"], tx["mndt"]),
            (self.new_iban.replace(" ", ""), NEW_BIC, row.mandate_reference),
        )

    def test_no_active_mandate_is_still_refused_under_strict_mode(self):
        """Existing refusal, unchanged: a row whose mandate is not Active is a missing
        mandate sign date, which strict mode turns into a batch failure naming it. The
        mandate's IBAN must not be borrowed from a non-Active mandate either."""
        batch = self._batch_with_edited_mandate()
        row = batch.invoices[0]
        frappe.db.set_value("SEPA Mandate", {"mandate_id": row.mandate_reference}, "status", "Cancelled")
        original = frappe.db.get_single_value("Verenigingen Settings", "sepa_strict_mandate_validation")
        frappe.db.set_single_value("Verenigingen Settings", "sepa_strict_mandate_validation", 1)
        self.addCleanup(
            frappe.db.set_single_value,
            "Verenigingen Settings",
            "sepa_strict_mandate_validation",
            original or 0,
        )
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._xml_3942(batch)
        self.assertIn(row.mandate_reference, str(ctx.exception))
