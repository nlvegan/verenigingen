"""Marking a batch as processed books only what its SEPA file asks the bank for (#4900).

A row can be left out of the file, or get into the batch after the file was made. Every file here comes from
the real generator. A batch with a file cannot be changed (#4918); a batch that an earlier version changed
can still exist, and is made here with ``_change_rows_before_4918``.
"""

from unittest.mock import patch

import frappe

from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.tests.support.sepa_test_company import get_eur_bank_account
from verenigingen.verenigingen_payments.api.dd_batch_api import (
    apply_conflict_resolutions,
    get_batch_conflicts,
)
from verenigingen.verenigingen_payments.api.sepa_reconciliation import (
    identify_sepa_transactions,
    process_sepa_transaction_conservative,
    reconcile_full_sepa_batch,
)
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
    sepa_file_was_not_sent,
)
from verenigingen.verenigingen_payments.services import batch_processing_service
from verenigingen.verenigingen_payments.utils import sepa_batch_file, sepa_file_rows
from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
    PaymentReconciliationManager,
)
from verenigingen.verenigingen_payments.utils.collection_rows import InvoiceInAnotherOpenBatch
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE, ROW_RETURNED_CODE
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id
from verenigingen.verenigingen_payments.utils.sepa_file_rows import (
    IN_FILE,
    NOT_IN_FILE,
    check_rows_against_file,
)

ROW_4900 = "Direct Debit Batch Invoice"
WRONG_IBAN_4900 = "NL00BANK0000000000"


class RowInFileBase4900(SecondDebitBase4741):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("SEPA Direct Debit Batch Error")
        frappe.clear_messages()

    # Each reason for which a file leaves a row out, and its correction.
    def _spoil_4900(self, reason, chain, row):
        mandate = chain["mandate"].name
        if reason == "iban":
            frappe.db.set_value("SEPA Mandate", mandate, "iban", WRONG_IBAN_4900)
        elif reason == "purpose":
            frappe.db.set_value("SEPA Mandate", mandate, {"used_for_memberships": 0, "used_for_donations": 1})
        elif reason == "sequence type":
            frappe.db.set_value(ROW_4900, row, "sequence_type", "CORE")
        elif reason == "name":
            frappe.db.set_value(ROW_4900, row, "member_name", "漢字")
        elif reason == "amount":
            self._pay_4741(chain["invoice"].name, 10)

    def _correct_4900(self, chain, row):
        frappe.db.set_value(
            "SEPA Mandate", chain["mandate"].name, {"iban": chain["mandate"].iban, "used_for_memberships": 1}
        )
        frappe.db.set_value(ROW_4900, row, "sequence_type", "FRST")

    def _batch_4900(self, *first_names):
        """(chains, name) of a draft with these members."""
        chains = [self._chain_4741(first_name) for first_name in first_names]
        (name,) = self._optimizer_batches_4741()
        return (*chains, name)

    def _left_out_4900(self, reason="iban", submitted=False):
        """(left out, in the file, batch). What was wrong is corrected afterwards."""
        bad, good, name = self._batch_4900("LeftOut", "InFile")
        if submitted:
            with patch(XML_GENERATION_4741):
                frappe.get_doc("Direct Debit Batch", name).submit()
        row = self._row_4741(name, bad).name
        self._spoil_4900(reason, bad, row)
        self.assertEqual(
            self._generate_4741(name), ("25.00", {build_end_to_end_id(good["invoice"].name): "25.00"})
        )
        self.assertEqual(self._state_4900(name, bad), ("Failed", ROW_NOT_IN_FILE_CODE))
        self._correct_4900(bad, row)
        return bad, good, name

    def _with_file_4900(self, *first_names):
        (*chains, name) = self._batch_4900(*first_names)
        self._generate_4741(name)
        return (*chains, name)

    def _state_4900(self, name, chain):
        return frappe.db.get_value(
            ROW_4900, {"parent": name, "invoice": chain["invoice"].name}, ["status", "result_code"]
        )

    def _resolve_4900(self, name, chain, action):
        response = apply_conflict_resolutions(
            name, [{"action": action, "entry_id": self._row_4741(name, chain).name}]
        )
        return (response.get("data") or response)["resolution_results"][0]

    def _submit_4900(self, name):
        frappe.get_doc("Direct Debit Batch", name).submit()

    def _pending_again_4900(self, name, chain):
        """Shortcut: what the refill of an older version, or the form, left behind."""
        frappe.db.set_value(ROW_4900, self._row_4741(name, chain).name, "status", "Pending")

    def _change_rows_before_4918(self, name, change):
        """A draft that was changed after its file was made. ``change`` gets the batch, then it is saved."""
        doc = frappe.get_doc("Direct Debit Batch", name)
        change(doc)
        # Mock justified: earlier versions saved this; only the refusal of #4918 did not exist yet.
        with patch.object(sepa_batch_file, "refuse_changes_to_the_file"):
            doc.save()

    def _not_sent_4900(self, name):
        """The button 'The file was not sent to the bank'."""
        sepa_file_was_not_sent(name, confirmed=1)

    def _conflicts_4900(self, name):
        response = get_batch_conflicts(name)
        return (response.get("data") or response)["conflicts"]

    def _point_row_at_4900(self, row, chain):
        row.update(
            {
                "invoice": chain["invoice"].name,
                "member": chain["member"].name,
                "membership": chain["membership"].name,
                "iban": chain["mandate"].iban,
                "mandate_reference": chain["mandate"].mandate_id,
            }
        )

    def _told_4900(self, name, chain):
        """What staff read about this invoice, on the screen; the batch log must say the same."""
        invoice = chain["invoice"].name
        screen = " ".join(m["message"] for m in frappe.get_message_log() if invoice in m["message"])
        for line in screen.split("<br>") if screen else ():
            self.assertIn(line, frappe.db.get_value("Direct Debit Batch", name, "batch_log"))
        return screen

    def _assert_only_booked_4900(self, name, booked, not_booked):
        frappe.clear_messages()
        self.assertEqual(mark_invoices_as_paid(name), 1)
        self.assertEqual(self._invoice_state_4741(booked), ("Paid", 0.0))
        self.assertEqual(self._booked_4741(name, not_booked), [])
        self.assertEqual(self._invoice_state_4741(not_booked)[1], 25.0)

    def _assert_set_apart_4900(self, name, booked, not_booked):
        """Not booked, staff read why, and the invoice can be collected in a new batch."""
        self._assert_only_booked_4900(name, booked, not_booked)
        self.assertEqual(self._state_4900(name, not_booked), ("Failed", ROW_NOT_IN_FILE_CODE))
        for text in (self._told_4900(name, not_booked), self._row_4741(name, not_booked).result_message):
            self.assertIn("does not ask the bank", text)
            self.assertIn("new batch", text)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "status"), "Partially Processed")
        self._assert_collected_in_a_new_batch_4900(not_booked)

    def _assert_collected_in_a_new_batch_4900(self, chain):
        new = self._another_batch_4741(chain, 25, submit=False)
        new.submit()
        self.assertEqual(mark_invoices_as_paid(new.name), 1)
        self.assertEqual(self._booked_4741(new.name, chain), [25.0])

    def _break_file_4900(self, name, how):
        file = self._file_4900(name)
        if how == "no file on the batch":
            frappe.db.set_value("Direct Debit Batch", name, "sepa_file", None)
        elif how == "no File record":
            frappe.db.set_value("Direct Debit Batch", name, "sepa_file", "/private/files/gone-4900.xml")
        elif how == "gone from the disk":
            frappe.db.set_value("File", file.name, "file_url", "/private/files/gone-4900.xml")
            frappe.db.set_value("Direct Debit Batch", name, "sepa_file", "/private/files/gone-4900.xml")
        elif how == "not XML":
            self._write_4900(file, "not xml")
        elif how == "no transactions":
            message_id = frappe.db.get_value("Direct Debit Batch", name, "sepa_message_id")
            self._write_4900(file, f"<Document><MsgId>{message_id}</MsgId></Document>")
        elif how == "the file of another batch":
            frappe.db.set_value("Direct Debit Batch", name, "sepa_message_id", "BATCH-OTHER-4900")

    def _file_4900(self, name):
        file_url = frappe.db.get_value("Direct Debit Batch", name, "sepa_file")
        return frappe.get_doc("File", {"file_url": file_url})

    def _write_4900(self, file, content):
        with open(file.get_full_path(), "w") as handle:
            handle.write(content)

    def _deposit_4900(self, name, amount=None):
        """The bank line for this batch: by default its whole total."""
        batch = frappe.db.get_value("Direct Debit Batch", name, ["batch_date", "total_amount"], as_dict=True)
        return frappe.get_doc(
            {
                "doctype": "Bank Transaction",
                "date": batch.batch_date,
                "bank_account": get_eur_bank_account(),
                "deposit": amount or batch.total_amount,
                "currency": "EUR",
                "reference_number": f"BANK-{name}",
                "description": f"SEPA {name}",
            }
        ).insert()

    def _comments_4900(self, line):
        filters = {"reference_name": line.name, "comment_type": "Comment"}
        return frappe.get_all("Comment", filters, pluck="content")

    def _add_row_4900(self, name, chain):
        def add(doc):
            row = frappe.copy_doc(doc.invoices[0])
            self._point_row_at_4900(row, chain)
            doc.append("invoices", row)

        self._change_rows_before_4918(name, add)

    def _amend_4900(self, chain, **changes):
        """Cancel the invoice and correct it in a new one, as staff do. ``chain`` gets the new one."""
        old = frappe.get_doc("Sales Invoice", chain["invoice"].name)
        old.cancel()
        new = frappe.copy_doc(old)
        new.update({"amended_from": old.name, "docstatus": 0, "status": "Draft", **changes})
        new.insert()
        new.submit()
        chain["invoice"] = new

    def _book_by_hand_4900(self, name, chain):
        """The advice: a Payment Entry with the batch in the field 'SEPA Batch'."""
        entry = get_payment_entry("Sales Invoice", chain["invoice"].name)
        entry.update(
            {
                "paid_to": frappe.db.get_value("Bank Account", get_eur_bank_account(), "account"),
                "reference_no": "BY-HAND-4900",
                "reference_date": frappe.utils.today(),
                "custom_sepa_batch": name,
            }
        )
        entry.insert()
        entry.submit()
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))


class TestRefill4900(RowInFileBase4900):
    def test_a_row_that_the_file_left_out_is_not_refilled(self):
        for reason in ("iban", "purpose", "sequence type", "name", "amount"):
            for action in ("update_mandate", "update_iban"):
                with self.subTest(reason=reason, action=action):
                    bad, _good, name = self._left_out_4900(reason)
                    before = self._row_4741(name, bad)
                    result = self._resolve_4900(name, bad, action)
                    self.assertIs(result["success"], False)
                    for fact in (bad["invoice"].name, name, "in a new batch", before.result_message):
                        self.assertIn(fact, result["message"])
                    self.assertIn("The row can stay in this batch", result["message"])
                    self.assertNotIn("Exclude", result["message"])
                    self.assertEqual(self._row_4741(name, bad), before)
                    self.assertEqual(self._state_4900(name, bad), ("Failed", ROW_NOT_IN_FILE_CODE))
                    self._submit_4900(name)
                    mark_invoices_as_paid(name)
                    self.assertEqual(self._booked_4741(name, bad), [])

    def test_without_a_file_the_refill_works_as_before(self):
        chain, name = self._batch_4900("NoFile")
        row = self._row_4741(name, chain).name
        frappe.db.set_value(ROW_4900, row, {"status": "Failed", "result_message": "IBAN", "bic": "WRONG"})
        self.assertIs(self._resolve_4900(name, chain, "update_iban")["success"], True)
        self.assertEqual(self._row_4741(name, chain).status, "Pending")
        self.assertNotEqual(frappe.db.get_value(ROW_4900, row, "bic"), "WRONG")

    def test_a_row_of_the_file_is_refilled_once_the_file_is_taken_back(self):
        chain, name = self._with_file_4900("Refilled")
        result = self._resolve_4900(name, chain, "update_mandate")
        self.assertIs(result["success"], False)
        self.assertIn("The file was not sent to the bank", result["message"])
        self._not_sent_4900(name)
        self.assertIs(self._resolve_4900(name, chain, "update_mandate")["success"], True)

    def test_a_batch_with_a_file_is_not_given_advice_that_it_refuses(self):
        """Without an active mandate the refill said "exclude the entry", which a file does not allow."""
        chain, name = self._with_file_4900("NoMandate")
        frappe.db.set_value("SEPA Mandate", chain["mandate"].name, "status", "Cancelled")
        for action in ("update_mandate", "exclude_entry", "consolidate_entries"):
            with self.subTest(action=action):
                message = self._resolve_4900(name, chain, action)["message"]
                self.assertIn("The file was not sent to the bank", message)
                self.assertNotIn("exclude the entry", message)
        self.assertEqual(self._state_4900(name, chain)[0], "Pending")

    def test_a_row_marked_as_left_out_that_the_file_does_ask_for(self):
        """The mark is wrong. A refill puts that right once the file is taken back, and it is booked."""
        chain, name = self._with_file_4900("WrongMark")
        frappe.db.set_value(
            ROW_4900,
            self._row_4741(name, chain).name,
            {"status": "Failed", "result_code": ROW_NOT_IN_FILE_CODE},
        )
        message = self._resolve_4900(name, chain, "update_mandate")["message"]
        self.assertIn("The file was not sent to the bank", message)
        self._not_sent_4900(name)
        self.assertIs(self._resolve_4900(name, chain, "update_mandate")["success"], True)
        self._generate_4741(name)
        self._submit_4900(name)
        self.assertEqual(mark_invoices_as_paid(name), 1)

    def test_the_advice_for_a_draft_works(self):
        """The row stays, the invoice goes into a new batch, and the old batch goes on."""
        for reason in ("iban", "name"):
            with self.subTest(reason=reason):
                bad, good, name = self._left_out_4900(reason)
                (conflict,) = self._conflicts_4900(name)
                self.assertEqual(conflict["resolution_options"], [])
                message = self._resolve_4900(name, bad, "update_iban")["message"]
                self.assertIn("collect the invoice in a new batch. The row can stay", message)
                self._assert_collected_in_a_new_batch_4900(bad)
                self._submit_4900(name)
                self.assertEqual(mark_invoices_as_paid(name), 1)
                self.assertEqual(self._booked_4741(name, good), [25.0])
                self.assertEqual(self._booked_4741(name, bad), [])

    def test_the_advice_for_a_row_that_was_added_after_the_file_works(self):
        for case in ("draft, file sent", "draft, file not sent", "submitted"):
            with self.subTest(case=case):
                good, name = self._with_file_4900("First")
                added = self._chain_4741("Added")
                self._add_row_4900(name, added)
                if case == "submitted":
                    self._submit_4900(name)
                message = self._resolve_4900(name, added, "update_mandate")["message"]
                self.assertIn("in a new batch", message)
                self.assertNotIn("can stay", message)
                if case == "draft, file not sent":
                    self.assertIn("'The file was not sent to the bank'", message)
                    self.assertIn("take the row out", message)
                    self._not_sent_4900(name)
                    self.assertIs(self._resolve_4900(name, added, "exclude_entry")["success"], True)
                    self._assert_collected_in_a_new_batch_4900(added)
                    self._generate_4741(name)
                    self._submit_4900(name)
                    self.assertEqual(mark_invoices_as_paid(name), 1)
                else:
                    # Until then its row, which is Pending, keeps the invoice out of a new batch.
                    self.assertIn("as processed", message)
                    if case == "draft, file sent":
                        self.assertIn("submit this batch", message)
                        self._submit_4900(name)
                    self.assertEqual(mark_invoices_as_paid(name), 1)
                    self._assert_collected_in_a_new_batch_4900(added)
                self.assertEqual(self._booked_4741(name, good), [25.0])
                self.assertEqual(self._booked_4741(name, added), [])

    def test_a_left_out_row_that_stays_counts_again_once_the_file_is_taken_back(self):
        """A new batch has its invoice by then, so the next file of the old batch must not ask for it."""
        bad, _good, name = self._left_out_4900()
        self._another_batch_4741(bad, 25)
        self._not_sent_4900(name)
        with self.assertRaisesRegex(frappe.ValidationError, bad["invoice"].name):
            self._submit_4900(name)
        self.assertIs(self._resolve_4900(name, bad, "exclude_entry")["success"], True)
        self._submit_4900(name)

    def test_the_advice_for_a_submitted_batch_works(self):
        """The row stays in the old batch, before and after that is marked as processed."""
        for mark_first in (False, True):
            with self.subTest(mark_first=mark_first):
                bad, good, name = self._left_out_4900(submitted=True)
                message = self._resolve_4900(name, bad, "update_iban")["message"]
                self.assertIn("in a new batch", message)
                self.assertNotIn("Exclude", message)
                self.assertIn("The row can stay in this batch", message)
                self.assertNotIn("after submission", message)
                if mark_first:
                    self._assert_only_booked_4900(name, good, bad)
                self._assert_collected_in_a_new_batch_4900(bad)
                if not mark_first:
                    self.assertEqual(mark_invoices_as_paid(name), 1)
                self.assertEqual(self._booked_4741(name, good), [25.0])
                self.assertEqual(self._booked_4741(name, bad), [])


class TestMarkAsProcessed4900(RowInFileBase4900):
    def test_a_row_that_was_refilled_before_this_check(self):
        bad, good, name = self._left_out_4900()
        self._pending_again_4900(name, bad)
        self._submit_4900(name)
        self._assert_set_apart_4900(name, good, bad)

    def test_a_row_that_is_set_to_pending_in_the_form(self):
        bad, good, name = self._left_out_4900()

        def pending(doc):
            for row in doc.invoices:
                row.update({"status": "Pending", "result_code": None, "result_message": None})

        self._change_rows_before_4918(name, pending)
        self._submit_4900(name)
        self._assert_set_apart_4900(name, good, bad)

    def test_a_row_that_is_added_after_the_file(self):
        good, name = self._with_file_4900("First")
        added = self._chain_4741("Added")

        self._add_row_4900(name, added)
        self._submit_4900(name)
        self._assert_set_apart_4900(name, good, added)

    def test_a_row_that_gets_another_invoice_after_the_file(self):
        good, _gone, name = self._with_file_4900("Stays", "Replaced")
        other = self._chain_4741("Replacement")

        def replace(doc):
            (row,) = [r for r in doc.invoices if r.invoice != good["invoice"].name]
            self._point_row_at_4900(row, other)

        self._change_rows_before_4918(name, replace)
        self._submit_4900(name)
        self._assert_set_apart_4900(name, good, other)

    def test_a_row_that_failed_while_it_was_booked(self):
        """An earlier version tried to book it. It is not tried again."""
        bad, good, name = self._left_out_4900()
        frappe.db.set_value(ROW_4900, self._row_4741(name, bad).name, "result_code", "RJCT")
        self._submit_4900(name)
        self._assert_set_apart_4900(name, good, bad)

    def test_a_returned_row_that_is_not_in_the_file_keeps_its_return(self):
        bad, good, name = self._left_out_4900()
        frappe.db.set_value(ROW_4900, self._row_4741(name, bad).name, "result_code", ROW_RETURNED_CODE)
        self._submit_4900(name)
        self._assert_only_booked_4900(name, good, bad)
        self.assertEqual(self._state_4900(name, bad), ("Failed", ROW_RETURNED_CODE))
        self.assertIn("does not ask the bank", self._told_4900(name, bad))

    def test_the_rows_of_the_file_are_booked_without_a_message(self):
        one, two, name = self._with_file_4900("One", "Two")
        self._submit_4900(name)
        frappe.clear_messages()
        self.assertEqual(mark_invoices_as_paid(name), 2)
        for chain in (one, two):
            self.assertEqual(self._booked_4741(name, chain), [25.0])
            self.assertEqual(self._told_4900(name, chain), "")
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "status"), "Processed")

    def test_a_row_that_a_later_file_does_contain(self):
        bad, good, name = self._left_out_4900()
        self._pending_again_4900(name, bad)
        self.assertEqual(self._generate_4741(name)[0], "50.00")
        self._submit_4900(name)
        self.assertEqual(mark_invoices_as_paid(name), 2)
        self.assertEqual(self._booked_4741(name, bad), [25.0])
        self.assertEqual(self._booked_4741(name, good), [25.0])

    def test_a_row_that_is_marked_as_left_out_but_is_in_the_file(self):
        wrong, good, name = self._with_file_4900("WrongMark", "RightMark")
        frappe.db.set_value(
            ROW_4900,
            self._row_4741(name, wrong).name,
            {"status": "Failed", "result_code": ROW_NOT_IN_FILE_CODE},
        )
        self._submit_4900(name)
        self._assert_only_booked_4900(name, good, wrong)
        told = self._told_4900(name, wrong)
        self.assertIn("the SEPA file does ask the bank for it", told)
        self.assertIn("book the payment by hand", told)
        self._book_by_hand_4900(name, wrong)

    def test_an_invoice_that_was_amended_after_the_file(self):
        """The file asks for the debt under the number that the invoice had then."""
        for times in (1, 2):
            with self.subTest(times=times):
                chain, name = self._with_file_4900("Amended")
                for _ in range(times):
                    self._amend_4900(chain)
                self._change_rows_before_4918(name, lambda doc: self._point_row_at_4900(doc.invoices[0], chain))
                self._submit_4900(name)
                frappe.clear_messages()
                self.assertEqual(mark_invoices_as_paid(name), 1)
                self.assertEqual(self._booked_4741(name, chain), [25.0])
                self.assertEqual(self._told_4900(name, chain), "")

    def test_an_invoice_that_was_amended_to_another_customer(self):
        """The file asks the first customer, so the invoice of the second one is not paid by it."""
        good, amended, name = self._with_file_4900("Stays", "FirstCustomer")
        other = self._chain_4741("SecondCustomer")
        changes = dict.fromkeys(("customer_name", "customer_address", "contact_person"))
        changes.update(
            {
                "customer": other["customer"],
                "member": other["member"].name,
                "membership": other["membership"].name,
                "membership_dues_schedule_display": other["schedule"].name,
            }
        )
        self._amend_4900(amended, **changes)
        other["invoice"] = amended["invoice"]
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", other["invoice"].name, "customer"), other["customer"]
        )

        def point(doc):
            (row,) = [r for r in doc.invoices if r.invoice != good["invoice"].name]
            self._point_row_at_4900(row, other)

        self._change_rows_before_4918(name, point)
        self._submit_4900(name)
        self._assert_set_apart_4900(name, good, other)

    def test_invoices_that_point_at_each_other_are_looked_up_once(self):
        """Only a direct write makes such a loop. It must not hang the booking."""
        _chain, name = self._with_file_4900("InFile")
        one, two = self._chain_4741("LoopOne")["invoice"], self._chain_4741("LoopTwo")["invoice"]
        frappe.db.set_value("Sales Invoice", two.name, "customer", one.customer)
        batch = frappe.get_doc("Direct Debit Batch", name)
        row = frappe._dict(name="row", invoice=one.name, status="Pending")

        for earlier, back in ((one, one), (two, one)):
            with self.subTest(earlier=earlier.name):
                frappe.db.set_value("Sales Invoice", one.name, "amended_from", earlier.name)
                frappe.db.set_value("Sales Invoice", earlier.name, "amended_from", back.name)
                # The real lookup, with an end: without it a loop would hang this test.
                turns = [sepa_file_rows._customer_and_earlier_invoice] * 20
                with patch.object(
                    sepa_file_rows, "_customer_and_earlier_invoice", lambda invoice: turns.pop()(invoice)
                ):
                    self.assertEqual(check_rows_against_file(batch, [row]), {"row": NOT_IN_FILE})
        frappe.db.set_value("Sales Invoice", {"name": ["in", [one.name, two.name]]}, "amended_from", None)

    def test_the_message_is_escaped(self):
        batch = frappe.get_doc("Direct Debit Batch", self._batch_4900("Escaped")[-1])
        report = batch_processing_service.BatchProcessingService._report_file_check
        report(batch, ["<b>note</b>"], ["<i>x</i>"])
        (shown,) = [m["message"] for m in frappe.get_message_log() if "note" in m["message"]]
        self.assertIn("&lt;b&gt;note", shown)
        self.assertNotIn("<i>", shown)

    def test_repairing_an_invoice_that_was_booked_wrongly(self):
        """An earlier version booked it. The rollback of one invoice, and marking again, release it."""
        bad, good, name = self._left_out_4900()
        self._pending_again_4900(name, bad)
        self._submit_4900(name)
        # Mock justified: the earlier version did not look in the file.
        with patch.object(batch_processing_service, "check_rows_against_file", self._all_in_file_4900):
            self.assertEqual(mark_invoices_as_paid(name), 2)
        self.assertEqual(self._invoice_state_4741(bad), ("Paid", 0.0))

        result = self._rollback_4741(name, "partial_batch", bad["invoice"].name)
        self.assertIs(result["success"], True, result)
        self.assertEqual(self._invoice_state_4741(bad)[1], 25.0)
        self.assertEqual(self._booked_4741(name, good), [25.0])
        self.assertEqual(mark_invoices_as_paid(name), 0)
        self.assertEqual(self._state_4900(name, bad), ("Failed", ROW_NOT_IN_FILE_CODE))
        self._assert_collected_in_a_new_batch_4900(bad)

    @staticmethod
    def _all_in_file_4900(_batch, rows):
        return {row.name: IN_FILE for row in rows}


class TestFileThatCannotBeRead4900(RowInFileBase4900):
    """Older batches must stay processable: booked, and staff read which invoices were not checked."""

    def test_the_rows_are_booked_and_named(self):
        for how in (
            "no file on the batch",
            "no File record",
            "gone from the disk",
            "not XML",
            "no transactions",
            "the file of another batch",
        ):
            with self.subTest(how=how):
                chain, name = self._with_file_4900("Unreadable")
                self._submit_4900(name)
                self._break_file_4900(name, how)
                frappe.clear_messages()
                self.assertEqual(mark_invoices_as_paid(name), 1)
                self.assertEqual(self._booked_4741(name, chain), [25.0])
                told = self._told_4900(name, chain)
                self.assertIn("could not be read", told)
                self.assertIn("Compare", told)

    def test_a_row_that_was_left_out_once_is_not_booked(self):
        """Refilled before this check: its code still says that a file left it out."""
        bad, good, name = self._left_out_4900()
        self._pending_again_4900(name, bad)
        self._submit_4900(name)
        self._break_file_4900(name, "no file on the batch")
        self._assert_only_booked_4900(name, good, bad)
        told = self._told_4900(name, bad)
        self.assertIn("was not booked", told)
        self.assertIn("could not be read", told)
        # Not released for a new batch: a later file may have asked for it. The advice says so.
        self.assertEqual(self._state_4900(name, bad), ("Pending", ROW_NOT_IN_FILE_CODE))
        self.assertIn("do not put it in a new batch", told)
        self.assertNotIn("take the row out", told)
        with self.assertRaises(InvoiceInAnotherOpenBatch):
            self._another_batch_4741(bad, 25)

    def test_the_advice_for_a_row_that_was_left_out_once_works(self):
        for asked in (True, False):
            with self.subTest(asked=asked):
                bad, _good, name = self._left_out_4900()
                self._pending_again_4900(name, bad)
                self._submit_4900(name)
                self._break_file_4900(name, "no file on the batch")
                frappe.clear_messages()
                mark_invoices_as_paid(name)
                told = self._told_4900(name, bad)
                if asked:
                    self.assertIn("book the payment by hand", told)
                    self._book_by_hand_4900(name, bad)
                else:
                    self.assertIn("ask the member to pay by bank transfer", told)
                    self._pay_4741(bad["invoice"].name, 25)
                    self.assertEqual(self._invoice_state_4741(bad), ("Paid", 0.0))

    def test_ids_of_older_files(self):
        chain, name = self._with_file_4900("OldId")
        self._submit_4900(name)
        file = self._file_4900(name)
        invoice = chain["invoice"].name
        content = file.get_content()
        content = content.decode() if isinstance(content, bytes) else content
        self._write_4900(file, content.replace(build_end_to_end_id(invoice), f"E2E-{invoice}"))
        frappe.clear_messages()
        self.assertEqual(mark_invoices_as_paid(name), 1)
        self.assertEqual(self._told_4900(name, chain), "")

    def test_the_id_of_an_invoice_whose_name_starts_with_inv(self):
        """For a year such a name went into the file as it is."""
        chain, name = self._with_file_4900("InvName")
        file = self._file_4900(name)
        message_id = frappe.db.get_value("Direct Debit Batch", name, "sepa_message_id")
        self._write_4900(
            file, f"<D><MsgId>{message_id}</MsgId><EndToEndId>INV-4900-1</EndToEndId></D>"
        )
        rows = [
            frappe._dict(name=invoice, invoice=invoice, status="Pending")
            for invoice in ("INV-4900-1", "INV-4900-2", "4900-2")
        ]
        verdicts = check_rows_against_file(frappe.get_doc("Direct Debit Batch", name), rows)
        self.assertEqual(verdicts, {"INV-4900-1": IN_FILE, "INV-4900-2": NOT_IN_FILE, "4900-2": NOT_IN_FILE})

    def test_lock_errors_stop_the_processing(self):
        chain, name = self._with_file_4900("Locked")
        self._submit_4900(name)
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code=code):
                with driver_fault(code, frames={"_ids_in_file"}) as fired:
                    with self.assertRaises(error):
                        frappe.get_doc("Direct Debit Batch", name).mark_invoices_as_paid()
                self.assertTrue(fired, "the fault never fired")
                self.assertEqual(self._booked_4741(name, chain), [])


class TestReconciliation4900(RowInFileBase4900):
    def test_a_deposit_for_a_batch_with_a_row_that_is_not_in_the_file(self):
        bad, good, name = self._left_out_4900()
        self._pending_again_4900(name, bad)
        self._submit_4900(name)
        batch = frappe.get_doc("Direct Debit Batch", name)
        result = reconcile_full_sepa_batch(frappe._dict(name="BT-4900"), batch)
        self.assertEqual(result["type"], "validation_failed")
        self.assertEqual([e["invoice"] for e in result["validation_errors"]], [bad["invoice"].name])
        self.assertIn("does not ask the bank", result["error"])
        self.assertIn(bad["invoice"].name, result["error"])
        self.assertEqual(self._invoice_state_4741(good)[1], 25.0)

    def test_a_row_that_the_file_left_out_does_not_stop_the_reconciliation(self):
        """Its answer names the rows it looks at: they have no customer here, so nothing is booked."""
        bad, good, name = self._left_out_4900()
        self._submit_4900(name)
        for chain in (bad, good):
            frappe.db.set_value("Member", chain["member"].name, "customer", None)
        batch = frappe.get_doc("Direct Debit Batch", name)
        result = reconcile_full_sepa_batch(frappe._dict(name="BT-4900"), batch)
        self.assertEqual([e["invoice"] for e in result["validation_errors"]], [good["invoice"].name])
        self.assertIn("No customer", result["validation_errors"][0]["error"])

    def test_the_matcher_does_not_book_a_row_whose_wrong_entry_was_cancelled(self):
        """Staff cancelled the Payment Entry; the row still says Successful."""
        bad, good, name = self._left_out_4900()
        self._submit_4900(name)
        for chain in (bad, good):
            frappe.db.set_value(ROW_4900, self._row_4741(name, chain).name, "status", "Successful")
        line = self._deposit_4900(name, 25)
        entries = PaymentReconciliationManager().create_payment_entries_from_batch(line, name)
        booked = [ref.reference_name for entry in entries for ref in entry.references]
        self.assertEqual(booked, [good["invoice"].name])
        self.assertEqual(self._invoice_state_4741(bad)[1], 25.0)
        (comment,) = self._comments_4900(line)
        self.assertIn(bad["invoice"].name, comment)
        self.assertIn("does not ask the bank", comment)

    def _found_4900(self, line, name):
        """Is this deposit on the list of the page, to be matched with this batch?"""
        response = identify_sepa_transactions()
        matches = (response.get("data") or response)["potential_matches"]
        return (line.name, name) in [
            (match["bank_transaction"], batch["batch_name"])
            for match in matches
            for batch in match["matching_batches"]
        ]

    def _process_deposit_4900(self, name, line):
        response = process_sepa_transaction_conservative(line.name, name)
        line.reload()
        return response

    def test_a_refused_deposit_is_an_error_and_stays_on_the_list(self):
        bad, good, name = self._left_out_4900()
        self._pending_again_4900(name, bad)
        self._submit_4900(name)
        process_batch(name)  # the page offers a batch from then on
        line = self._deposit_4900(name)
        self.assertTrue(self._found_4900(line, name), "premise")

        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False)
        for text in (bad["invoice"].name, name, "does not ask the bank", "Mark as Processed"):
            self.assertIn(text, response["error"])
        self.assertFalse(line.custom_sepa_batch)
        self.assertNotEqual(line.custom_processing_status, "SEPA Identified")
        self.assertTrue(self._found_4900(line, name))
        for chain in (bad, good):
            self.assertEqual(self._invoice_state_4741(chain)[1], 25.0)

        # The advice: mark as processed, then link the bank line with the Payment Entry by hand.
        self.assertEqual(mark_invoices_as_paid(name), 1)
        entry = frappe.db.get_value("Payment Entry", {"reference_no": name, "docstatus": 1})
        line.append(
            "payment_entries",
            {"payment_document": "Payment Entry", "payment_entry": entry, "allocated_amount": 25},
        )
        line.save()
        self._assert_collected_in_a_new_batch_4900(bad)

    def test_a_deposit_with_a_row_that_was_left_out_once_and_no_file(self):
        bad, good, name = self._left_out_4900()
        self._pending_again_4900(name, bad)
        self._submit_4900(name)
        self._break_file_4900(name, "no file on the batch")
        line = self._deposit_4900(name)
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False)
        self.assertIn(bad["invoice"].name, response["error"])
        self.assertNotIn(good["invoice"].name, response["error"])
        self.assertEqual(self._invoice_state_4741(good)[1], 25.0)

    def test_a_deposit_for_a_batch_whose_file_cannot_be_read(self):
        """Booked as before. A comment on the bank line names the invoices."""
        for readable in (False, True):
            with self.subTest(readable=readable):
                one, two, name = self._with_file_4900("DepositOne", "DepositTwo")
                self._submit_4900(name)
                if not readable:
                    self._break_file_4900(name, "not XML")
                line = self._deposit_4900(name)
                response = self._process_deposit_4900(name, line)
                self.assertIs(response["success"], True, response)
                self.assertEqual(line.custom_processing_status, "Fully Reconciled", response)
                for chain in (one, two):
                    self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
                self._assert_not_checked_comment_4900(line, readable, one, two)

    def test_the_comment_is_saved_together_with_the_booking(self):
        chain, name = self._with_file_4900("Together")
        self._submit_4900(name)
        self._break_file_4900(name, "not XML")
        line = self._deposit_4900(name)
        result = reconcile_full_sepa_batch(line, frappe.get_doc("Direct Debit Batch", name))
        self.assertEqual(result["type"], "full_reconciliation", result)
        frappe.db.rollback()  # what was not saved by then is lost
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
        self._assert_not_checked_comment_4900(line, False, chain)

    def _assert_not_checked_comment_4900(self, line, readable, *chains):
        comments = self._comments_4900(line)
        if readable:
            self.assertEqual(comments, [])
            return
        (comment,) = comments
        self.assertIn("could not be read", comment)
        for chain in chains:
            self.assertIn(chain["invoice"].name, comment)

    def test_the_matcher_for_a_batch_whose_file_cannot_be_read(self):
        for readable in (False, True):
            with self.subTest(readable=readable):
                one, two, name = self._with_file_4900("MatchOne", "MatchTwo")
                self._submit_4900(name)
                for chain in (one, two):
                    frappe.db.set_value(ROW_4900, self._row_4741(name, chain).name, "status", "Successful")
                if not readable:
                    self._break_file_4900(name, "not XML")
                line = self._deposit_4900(name)
                entries = PaymentReconciliationManager().create_payment_entries_from_batch(line, name)
                self.assertEqual(len(entries), 2)
                self._assert_not_checked_comment_4900(line, readable, one, two)

    def test_the_matcher_for_a_row_that_was_left_out_once_and_no_file(self):
        bad, good, name = self._left_out_4900()
        self._submit_4900(name)
        for chain in (bad, good):
            frappe.db.set_value(ROW_4900, self._row_4741(name, chain).name, "status", "Successful")
        self._break_file_4900(name, "no file on the batch")
        line = self._deposit_4900(name, 25)
        entries = PaymentReconciliationManager().create_payment_entries_from_batch(line, name)
        self.assertEqual(len(entries), 1)
        self.assertEqual(self._invoice_state_4741(bad)[1], 25.0)
        skipped, not_checked = sorted(self._comments_4900(line), key=lambda c: "They are booked" in c)
        self.assertIn(f"{bad['invoice'].name} was not booked", skipped)
        self.assertIn(good["invoice"].name, not_checked)
        self.assertNotIn(bad["invoice"].name, not_checked)
