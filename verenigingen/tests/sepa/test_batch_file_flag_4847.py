"""Only making the file records that a Direct Debit Batch has a file (#4847)."""

from unittest.mock import patch

import frappe

from verenigingen.tests.sepa.test_mandate_purpose_on_batch_row_4847 import MandatePurposeBase4847
from verenigingen.verenigingen_payments.doctype.direct_debit_batch import direct_debit_batch


class TestTheRecordOfTheFile4847(MandatePurposeBase4847):
    def _flag_4847(self, batch):
        return frappe.db.get_value("Direct Debit Batch", batch.name, "sepa_file_generated")

    def _draft_and_file_4847(self, chain):
        batch = self._draft_4847(chain)
        batch.generate_sepa_xml()
        return batch

    def _save_is_refused_4847(self, action, message):
        frappe.db.savepoint("flag_4847")
        with self.assertRaises(frappe.ValidationError) as refused:
            action()
        frappe.db.rollback(save_point="flag_4847")
        self.assertIn(message, str(refused.exception))

    def _set_4847(self, batch, field, value):
        frappe.client.set_value("Direct Debit Batch", batch.name, field, value)

    def _set_flag_4847(self, batch, value):
        self._set_4847(batch, "sepa_file_generated", value)

    def test_a_draft_without_a_file(self):
        chain = self._chain_4741("FlagDraft")
        batch = self._draft_4847(chain)
        for field, value in (
            ("sepa_file_generated", 1),
            ("sepa_file", "/private/files/4847.xml"),
            ("sepa_message_id", "BATCH-4847"),
        ):
            with self.subTest(field=field):
                self._save_is_refused_4847(
                    lambda f=field, v=value: self._set_4847(batch, f, v),
                    "Submit the batch; a treasurer then makes the file.",
                )

        self._mark_mandate_4847(chain, memberships=0, donations=1)

        def submit_with_the_mark():
            doc = frappe.get_doc("Direct Debit Batch", batch.name)
            doc.sepa_file_generated = 1
            doc.submit()

        self._save_is_refused_4847(submit_with_the_mark, "Submit the batch")
        self._refused_4847(frappe.get_doc("Direct Debit Batch", batch.name).submit, chain, "for donations")

    def test_the_same_value_in_another_form(self):
        """A request can send the values as text, or empty instead of not filled in."""
        batch = self._draft_4847(self._chain_4741("FlagText"))
        doc = frappe.get_doc("Direct Debit Batch", batch.name)
        doc.update({"sepa_file_generated": "0", "sepa_file": "", "sepa_message_id": ""})
        doc.save()
        self.assertEqual(self._flag_4847(batch), 0)

    def test_an_attachment_alone_is_not_the_mark(self):
        batch = self._draft_4847(self._chain_4741("FlagAttachment"))
        batch.db_set("sepa_file", "/private/files/4847.xml")
        self._set_4847(batch, "batch_description", "Changed")
        self._save_is_refused_4847(lambda: self._set_flag_4847(batch, 1), "has no SEPA file")

    def test_a_submitted_batch_without_a_file(self):
        batch = self._draft_4847(self._chain_4741("FlagSubmitted"))
        self.expectErrorLog("Direct Debit Batch SEPA Generation Deferred")
        with patch.object(direct_debit_batch, "can_clear_security_level", return_value=False):
            batch.submit()
        self.assertEqual(self._flag_4847(batch), 0)
        self._save_is_refused_4847(lambda: self._set_flag_4847(batch, 1), "A treasurer makes the file.")

        # Any other save, and making the file, still work.
        frappe.client.set_value("Direct Debit Batch", batch.name, "approval_notes", "Seen")
        batch.reload()
        batch.generate_sepa_xml()
        self.assertEqual(self._flag_4847(batch), 1)

    def test_a_batch_keeps_its_file(self):
        batch = self._draft_and_file_4847(self._chain_4741("FlagKept"))
        for field, value in (
            ("sepa_file_generated", 0),
            ("sepa_file", "/private/files/4847.xml"),
            ("sepa_file", None),
            ("sepa_message_id", "BATCH-4847"),
            ("sepa_message_id", None),
        ):
            with self.subTest(field=field, value=value):
                self._save_is_refused_4847(
                    lambda f=field, v=value: self._set_4847(batch, f, v), "already has a SEPA file"
                )
        frappe.client.set_value("Direct Debit Batch", batch.name, "batch_description", "Changed")

        batch.reload()
        batch.submit()
        self._save_is_refused_4847(lambda: self._set_flag_4847(batch, 0), "Reload the page.")

        def cancel_without_the_mark():
            doc = frappe.get_doc("Direct Debit Batch", batch.name)
            doc.sepa_file_generated = 0
            doc.cancel()

        self._save_is_refused_4847(cancel_without_the_mark, "already has a SEPA file")
        frappe.get_doc("Direct Debit Batch", batch.name).cancel()
        self.assertEqual(self._flag_4847(batch), 1)

    def test_a_new_batch(self):
        """A new batch starts without a file."""
        source = self._draft_and_file_4847(self._chain_4741("FlagNewSource"))
        chain = self._chain_4741("FlagNew")

        def new_batch(**record):
            copy = frappe.copy_doc(source)
            nothing_happened = {
                "status": "Draft",
                "sepa_file_generated": 0,
                "sepa_file": None,
                "sepa_message_id": None,
                "sepa_payment_info_id": None,
                "sepa_generation_date": None,
            }
            copy.update({**nothing_happened, **record})
            copy.invoices[0].update(
                {
                    "invoice": chain["invoice"].name,
                    "member": chain["member"].name,
                    "membership": chain["membership"].name,
                    "mandate_reference": chain["mandate"].mandate_id,
                    "iban": chain["mandate"].iban,
                }
            )
            return copy

        for field in ("sepa_file_generated", "sepa_file", "sepa_message_id"):
            with self.subTest(field=field):
                self.assertTrue(source.get(field))
                self._save_is_refused_4847(new_batch(**{field: source.get(field)}).insert, "has no SEPA file")
        self.assertEqual(self._flag_4847(new_batch().insert()), 0)
