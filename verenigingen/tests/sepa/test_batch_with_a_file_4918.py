"""A Direct Debit Batch that has a file is fixed, because the bank may have that file (#4918, #4809).

The files are made by the real generator. Amounts: every invoice is 25.00.
"""

import threading
from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.verenigingen_payments.api import dd_batch_optimizer, sepa_batch_ui, sepa_batch_ui_secure
from verenigingen.verenigingen_payments.api.dd_batch_api import apply_conflict_resolutions
from verenigingen.verenigingen_payments.api.sepa_reconciliation import find_matching_sepa_batches
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
    sepa_file_was_not_sent,
)
from verenigingen.verenigingen_payments.utils.payment_retry import execute_payment_retry
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id

BATCH = "Direct Debit Batch"
ROW = "Direct Debit Batch Invoice"
BUTTON = "The file was not sent to the bank"
WARNING = "If the old file was sent to the bank, do not send the new one"


class BatchWithAFileBase4918(SecondDebitBase4741):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("SEPA Direct Debit Batch Error")

    def _row_for_4918(self, chain):
        return {
            "invoice": chain["invoice"].name,
            "member": chain["member"].name,
            "member_name": chain["member"].full_name,
            "membership": chain["membership"].name,
            "amount": 25,
            "currency": "EUR",
            "iban": chain["mandate"].iban,
            "mandate_reference": chain["mandate"].mandate_id,
            "sequence_type": "FRST",
        }

    def _draft_4918(self, *names):
        """A draft by hand with one invoice per name. Returns (the chains, the batch)."""
        chains = [self._chain_4741(name) for name in names]
        batch = self._another_batch_4741(chains[0], 25, submit=False)
        for chain in chains[1:]:
            batch.append("invoices", self._row_for_4918(chain))
        batch.save()
        return chains, batch

    def _draft_and_file_4918(self, *names):
        """(chains, batch, what its file asks the bank)."""
        chains, batch = self._draft_4918(*names)
        asked = self._generate_4741(batch.name)
        self.assertEqual(len(asked[1]), len(chains))
        return chains, self._stored_doc_4918(batch), asked

    def _draft_with_a_row_left_out_4918(self, first_name):
        """(the chain that the file left out, the chain in the file, the batch, what the file asks)."""
        (left_out, control), batch = self._draft_4918(first_name, first_name + "Control")
        self._pay_4741(left_out["invoice"].name, 10)
        asked = self._generate_4741(batch.name)
        self.assertEqual(asked, ("25.00", {build_end_to_end_id(control["invoice"].name): "25.00"}))
        return left_out, control, self._stored_doc_4918(batch), asked

    def _stored_doc_4918(self, batch):
        doc = frappe.get_doc(BATCH, batch.name)
        doc._automated_processing = True  # as in _another_batch_4741
        return doc

    def _submit_4918(self, batch):
        doc = self._stored_doc_4918(batch)
        doc.submit()
        return doc

    def _in_database_4918(self, batch):
        """The batch and its rows as stored, without who saved it last."""
        parent = frappe.db.get_value(BATCH, batch.name, "*", as_dict=True)
        rows = frappe.get_all(ROW, {"parent": batch.name}, ["*"], order_by="idx asc")
        return [
            {k: v for k, v in row.items() if k not in ("modified", "modified_by")} for row in (parent, *rows)
        ]

    def _refused_4918(self, batch, action, *facts):
        """``action`` is refused, nothing in the batch changes, and the message has these facts."""
        before = self._in_database_4918(batch)
        frappe.db.savepoint("refused_4918")
        try:
            with self.assertRaises(frappe.ValidationError) as refused:
                action()
        finally:
            frappe.db.rollback(save_point="refused_4918")
        self.assertEqual(self._in_database_4918(batch), before)
        message = str(refused.exception)
        for fact in (batch.name, *facts):
            self.assertIn(fact, message)
        return message

    def _refused_any_4918(self, action, text):
        frappe.db.savepoint("refused_any_4918")
        with self.assertRaisesRegex(frappe.ValidationError, text) as refused:
            action()
        frappe.db.rollback(save_point="refused_any_4918")
        return str(refused.exception)

    def _booked_by_hand_4918(self, chain, batch):
        return self._bank_made_entry_4741(chain, 25, custom_sepa_batch=batch.name)

    def _member_status_4918(self, chain, status="Quit"):
        """Shortcut: of a termination, only the status is of interest here."""
        frappe.db.set_value("Member", chain["member"].name, "status", status)


class TestABatchWithAFileIsFixed4918(BatchWithAFileBase4918):
    def test_a_save_that_changes_what_the_file_asks(self):
        (first, _second), batch, _asked = self._draft_and_file_4918("FixedA", "FixedB")
        added = self._chain_4741("FixedNew")
        self._pay_4741(first["invoice"].name, 10)

        def change(field, value):
            return lambda doc: doc.invoices[0].set(field, value)

        cases = {
            "Amount": change("amount", 15),
            "Invoice": change("invoice", added["invoice"].name),
            "IBAN": change("iban", "NL00BANK0000000000"),  # the test IBANs are random and can be equal
            "Mandate Reference": change("mandate_reference", added["mandate"].mandate_id),
            "Member Name": change("member_name", "Somebody Else"),
            "Sequence Type": change("sequence_type", "RCUR"),
            "Status": change("status", "Failed"),
            "Batch Date": lambda doc: doc.set("batch_date", add_days(today(), 9)),
            "Scheme": lambda doc: doc.set("batch_type", "B2B"),
            "row 3 is new": lambda doc: doc.append("invoices", self._row_for_4918(added)),
            "row 1 was removed": lambda doc: doc.remove(doc.invoices[0]),
        }
        for changed, apply in cases.items():
            for then in ("save", "submit"):
                with self.subTest(changed=changed, then=then):
                    doc = self._stored_doc_4918(batch)
                    apply(doc)
                    message = self._refused_4918(batch, getattr(doc, then), changed, BUTTON)
                    self.assertIn("debited twice", message)

    def test_a_save_that_changes_nothing_in_the_file(self):
        _chains, batch, _asked = self._draft_and_file_4918("SameA")
        doc = self._stored_doc_4918(batch)
        doc.batch_description = "Another description"
        # As the form sends them: text, and empty instead of not filled in.
        doc.batch_date = str(doc.batch_date)
        doc.invoices[0].update({"amount": "25.00", "bank_account": "", "result_message": ""})
        doc.save()
        self.assertEqual(frappe.db.get_value(BATCH, batch.name, "batch_description"), "Another description")
        self._submit_4918(batch)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)

    def test_a_row_on_its_own(self):
        """REST on the row itself does not save the batch."""
        _chains, batch, _asked = self._draft_and_file_4918("OwnA", "OwnB")
        name = batch.invoices[0].name

        def change():
            row = frappe.get_doc(ROW, name)
            row.amount = 15
            row.save()

        self._refused_4918(batch, change, BUTTON)
        self._refused_4918(batch, lambda: frappe.delete_doc(ROW, name), BUTTON)

        # A submitted batch: Frappe itself refuses the change, but not the delete.
        self._submit_4918(batch)
        frappe.db.savepoint("submitted_4918")
        with self.assertRaises(frappe.UpdateAfterSubmitError):
            change()
        frappe.db.rollback(save_point="submitted_4918")
        message = self._refused_4918(batch, lambda: frappe.delete_doc(ROW, name), BUTTON)
        self.assertNotIn("submit it", message)
        answer = apply_conflict_resolutions(
            batch_id=batch.name, resolutions=[{"action": "exclude_entry", "entry_id": name}]
        )
        self.assertIn(BUTTON, answer["resolution_results"][0]["message"])
        self.assertTrue(frappe.db.exists(ROW, name))

    def test_an_invoice_that_was_paid_after_the_file(self):
        """The message may not say "remove the row": that is refused."""
        (chain, _other), batch, _asked = self._draft_and_file_4918("PaidLaterA", "PaidLaterB")
        self._pay_4741(chain["invoice"].name, 25)
        message = self._refused_4918(
            batch, self._stored_doc_4918(batch).save, chain["invoice"].name, BUTTON, "cannot be saved"
        )
        self.assertNotIn("Remove or fix", message)
        self.assertNotIn("submit it", message)

    def test_a_row_that_cannot_be_collected_any_more(self):
        """The bank may have the file, so "remove the row" is no use: staff read about the button."""

        def cancelled_invoice(chain):
            # Shortcut: what a cancel leaves in the database.
            frappe.db.set_value("Sales Invoice", chain["invoice"].name, {"docstatus": 2, "status": "Cancelled"})

        def mandate_ended(chain):
            frappe.db.set_value("SEPA Mandate", chain["mandate"].name, "status", "Cancelled")

        for change in (cancelled_invoice, mandate_ended):
            for others in ((), ("AndAnother",)):
                name = change.__name__.title().replace("_", "")
                with self.subTest(change=name, others=len(others)):
                    chains, batch, _asked = self._draft_and_file_4918(name, *(name + other for other in others))
                    change(chains[0])
                    doc = frappe.get_doc(BATCH, batch.name)  # as in the form, where every fault is refused
                    frappe.clear_messages()
                    message = self._refused_4918(batch, doc.save, chains[0]["invoice"].name, BUTTON)
                    self.assertEqual(message.count(BUTTON), 1)
                    self.assertEqual(str(frappe.get_message_log()[-1]).count(BUTTON), 1)
                    shown = [text for text in map(str, frappe.get_message_log()) if chains[0]["invoice"].name in text]
                    self.assertEqual(len(shown), 1, shown)

    def test_a_submitted_batch_cannot_be_changed_so_that_is_not_advised(self):
        (chain,), batch, _asked = self._draft_and_file_4918("SubmittedAdvice")
        doc = self._submit_4918(batch)
        frappe.db.set_value("Sales Invoice", chain["invoice"].name, {"docstatus": 2, "status": "Cancelled"})
        with self.assertRaises(frappe.ValidationError) as refused:
            frappe.get_doc(BATCH, doc.name).save()
        self.assertNotIn("remove or fix", str(refused.exception))

    def test_without_a_file_the_message_does_not_name_the_button(self):
        (chain,), batch = self._draft_4918("NoFileNoButton")
        frappe.db.set_value("SEPA Mandate", chain["mandate"].name, "status", "Cancelled")
        with self.assertRaises(frappe.ValidationError) as refused:
            frappe.get_doc(BATCH, batch.name).save()
        self.assertIn(chain["invoice"].name, str(refused.exception))
        self.assertNotIn(BUTTON, str(refused.exception))

    def test_the_list_of_conflicts(self):
        left_out, control, batch, _asked = self._draft_with_a_row_left_out_4918("Conflict")
        before = self._in_database_4918(batch)
        for action, chain in (
            ("exclude_entry", control),
            ("exclude_entry", left_out),
            ("update_mandate", left_out),
        ):
            with self.subTest(action=action, row=chain["invoice"].name):
                entry = self._row_4741(batch.name, chain).name
                answer = apply_conflict_resolutions(
                    batch_id=batch.name, resolutions=[{"action": action, "entry_id": entry}]
                )
                (result,) = answer["resolution_results"]
                self.assertIs(result["success"], False)
                self.assertIn(batch.name, result["message"])
                if action == "exclude_entry":
                    self.assertIn(BUTTON, result["message"])
                self.assertEqual(self._in_database_4918(batch), before)

    def test_discard_and_delete(self):
        _chains, batch, _asked = self._draft_and_file_4918("Discard")
        self._refused_4918(batch, lambda: frappe.get_doc(BATCH, batch.name).discard(), BUTTON)
        self._refused_4918(batch, lambda: frappe.delete_doc(BATCH, batch.name), BUTTON)

    def test_a_draft_without_a_file_can_be_changed(self):
        (first, _second), batch = self._draft_4918("FreeA", "FreeB")
        self._pay_4741(first["invoice"].name, 10)
        doc = self._stored_doc_4918(batch)
        doc.invoices[0].amount = 15
        doc.batch_date = add_days(today(), 9)
        doc.save()
        entry = self._row_4741(batch.name, first).name
        apply_conflict_resolutions(
            batch_id=batch.name, resolutions=[{"action": "exclude_entry", "entry_id": entry}]
        )
        self.assertIsNone(self._row_4741(batch.name, first))
        frappe.get_doc(BATCH, batch.name).discard()
        self.assertEqual(frappe.db.get_value(BATCH, batch.name, "docstatus"), 2)
        frappe.delete_doc(BATCH, batch.name)

    def test_no_other_batch_takes_the_invoice(self):
        (chain,), batch, _asked = self._draft_and_file_4918("Elsewhere")
        # Past its date, a draft without a file would let its invoices go.
        frappe.db.set_value(BATCH, batch.name, "batch_date", add_days(today(), -1))

        with self.assertRaisesRegex(frappe.ValidationError, batch.name):
            self._another_batch_4741(chain, 25, submit=False)
        for screen in (
            sepa_batch_ui.create_sepa_batch_validated,
            sepa_batch_ui_secure.create_sepa_batch_validated_secure,
        ):
            answer = frappe.as_json(screen(**self._create_payload_4741(chain, 25.0)))
            self.assertIn(batch.name, answer)
        dd_batch_optimizer.create_optimal_batches(target_date=today(), config={"min_invoices_per_batch": 1})

        retry = frappe.get_doc(
            {
                "doctype": "SEPA Payment Retry",
                "invoice": chain["invoice"].name,
                "membership": chain["membership"].name,
                "member": chain["member"].name,
                "original_amount": 25,
                "retry_count": 1,
                "status": "Scheduled",
                "next_retry_date": today(),
            }
        ).insert()
        execute_payment_retry(retry.name)
        self.assertEqual(frappe.get_all(ROW, {"invoice": chain["invoice"].name}, pluck="parent"), [batch.name])

    def test_the_total_is_what_the_file_asks(self):
        left_out, _control, batch, asked = self._draft_with_a_row_left_out_4918("Total")
        # The bank is not asked for this row, so it stops nothing: not when a new batch has the invoice, and
        # not when its mandate changes. Shortcut: no form stores this IBAN.
        self._another_batch_4741(left_out, 15, submit=False)
        frappe.db.set_value("SEPA Mandate", left_out["mandate"].name, "iban", "NL00BANK0000000000")
        doc = self._stored_doc_4918(batch)
        doc.save()
        self.assertEqual(self._stored_4741(batch.name), asked)
        # Nor when its mandate is cancelled, also not for staff in the form.
        frappe.db.set_value("SEPA Mandate", left_out["mandate"].name, "status", "Cancelled")
        # Nor when the member leaves (#4648).
        self._member_status_4918(left_out)
        frappe.get_doc(BATCH, batch.name).submit()
        self.assertEqual(self._stored_4741(batch.name), asked)

        process_batch(batch.name)
        deposit = frappe._dict(date=getdate(batch.batch_date), deposit=25.0)
        matches = {m["batch_name"]: m["match_type"] for m in find_matching_sepa_batches(deposit)}
        self.assertEqual(matches.get(batch.name), "exact_amount")

    def test_a_draft_with_a_file_can_be_submitted_after_its_date(self):
        """The date is fixed now, and the bank may have collected the money."""
        (_chain,), batch, _asked = self._draft_and_file_4918("PastDate")
        _chains, without_file = self._draft_4918("PastDateNoFile")
        for doc in (batch, without_file):
            frappe.db.set_value(BATCH, doc.name, "batch_date", add_days(today(), -1))
        self._submit_4918(batch)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        # Also when the submit does not make the file, as for staff who may not make it.
        with patch(XML_GENERATION_4741), self.assertRaisesRegex(frappe.ValidationError, "is in the past"):
            self._submit_4918(without_file)


class TestTheFileWasNotSent4918(BatchWithAFileBase4918):
    def test_the_batch_can_be_changed_and_gets_a_new_file(self):
        (first, second), batch, (_total, _asked) = self._draft_and_file_4918("NotSentA", "NotSentB")
        with self.as_role("Verenigingen Treasurer"):
            user = frappe.session.user
            sepa_file_was_not_sent(batch.name, confirmed=1)

        doc = self._stored_doc_4918(batch)
        self.assertEqual((doc.docstatus, doc.status, doc.sepa_file_generated), (0, "Draft", 0))
        for field in ("sepa_file", "sepa_message_id", "sepa_payment_info_id", "sepa_generation_date"):
            self.assertFalse(doc.get(field), field)
        (line,) = [text for text in doc.batch_log.splitlines() if batch.sepa_message_id in text]
        self.assertIn(user, line)
        self.assertIn("not sent to the bank", line)

        # The file is no longer with the batch. It is kept with the log of the files, not deleted.
        self.assertEqual(frappe.get_all("File", {"attached_to_name": batch.name}), [])
        kept = frappe.db.get_value(
            "File", {"file_url": batch.sepa_file}, ["attached_to_doctype", "attached_to_name"]
        )
        log = frappe.db.get_value("SEPA Batch Upload Log", {"batch_name": batch.name})
        self.assertEqual(kept, ("SEPA Batch Upload Log", log))

        doc.remove(doc.invoices[0])
        doc.batch_date = add_days(today(), 9)
        doc.save()
        self._another_batch_4741(first, 25, submit=False)
        self._pay_4741(second["invoice"].name, 10)

        # All checks again: the row is not repeated from the old file.
        with self.assertRaisesRegex(frappe.ValidationError, "only 15.00 is still owed"):
            self._generate_4741(batch.name)
        doc = self._stored_doc_4918(batch)
        doc.invoices[0].amount = 15
        doc.save()
        self.assertEqual(
            self._generate_4741(batch.name),
            ("15.00", {build_end_to_end_id(second["invoice"].name): "15.00"}),
        )
        new = self._stored_doc_4918(batch)
        self.assertTrue(new.sepa_message_id)
        self.assertNotEqual(new.sepa_message_id, batch.sepa_message_id)
        self.assertNotEqual(new.sepa_payment_info_id, batch.sepa_payment_info_id)
        self.assertNotEqual(new.sepa_file, batch.sepa_file)

    def test_a_member_left_after_the_file_was_made(self):
        """The row stays while the bank may have the file, and can be removed after the button."""
        (left, stays), batch, _asked = self._draft_and_file_4918("LeftA", "LeftB")
        self._member_status_4918(left)
        doc = self._stored_doc_4918(batch)
        doc.remove(doc.invoices[0])
        self._refused_4918(batch, doc.save, BUTTON)
        sepa_file_was_not_sent(batch.name, confirmed=1)

        message = self._refused_any_4918(self._stored_doc_4918(batch).save, "remove the row from the batch")
        self.assertNotIn(BUTTON, message)
        doc = self._stored_doc_4918(batch)
        doc.remove(doc.invoices[0])
        doc.save()
        asked = self._generate_4741(batch.name)
        self.assertEqual(asked, ("25.00", {build_end_to_end_id(stays["invoice"].name): "25.00"}))
        self._submit_4918(batch)
        self.assertEqual(self._stored_4741(batch.name), asked)

    def test_a_member_left_after_the_file_was_sent(self):
        """The bank collects it, so the draft is submitted, booked and returned like any other (#4648).

        A termination cancels the mandate too, if staff do not change that.
        """
        for status in ("Quit", "Banned", "Deceased"):
            for mandate in ("Active", "Cancelled"):
                with self.subTest(status=status, mandate=mandate):
                    tag = f"Sent{status}{mandate}"
                    (left, stays), batch, asked = self._draft_and_file_4918(tag + "A", tag + "B")
                    self._member_status_4918(left, status)
                    frappe.db.set_value("SEPA Mandate", left["mandate"].name, "status", mandate)
                    with self.as_role("Verenigingen Staff"):
                        frappe.get_doc(BATCH, batch.name).save()
                        frappe.get_doc(BATCH, batch.name).submit()
                    self.assertEqual(self._stored_4741(batch.name), asked)
                    process_batch(batch.name)
                    self.assertEqual(mark_invoices_as_paid(batch.name), 2)
                    for chain in (left, stays):
                        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
                    self.assertEqual(self._return_4741(left, 25.0)["status"], "processed")
                    self.assertEqual(self._invoice_state_4741(left)[1], 25.0)

    def test_a_mandate_that_ended_while_the_member_stays(self):
        """Only a member who left is let through. This one is still refused, as before."""
        (first, _second), batch, _asked = self._draft_and_file_4918("EndedA", "EndedB")
        frappe.db.set_value("SEPA Mandate", first["mandate"].name, "status", "Cancelled")
        self._refused_4918(batch, frappe.get_doc(BATCH, batch.name).submit, first["invoice"].name, BUTTON)

    def test_a_member_left_after_the_batch_was_submitted(self):
        """The bank may have the file, so the batch goes on. After "not sent" a new file skips the member (#4648)."""
        (left, stays), batch, asked = self._draft_and_file_4918("LeftSubmittedA", "LeftSubmittedB")
        self._submit_4918(batch)
        self._member_status_4918(left)
        frappe.db.savepoint("sent")
        process_batch(batch.name)
        self.assertEqual(mark_invoices_as_paid(batch.name), 2)
        frappe.db.rollback(save_point="sent")

        self.assertEqual(self._stored_4741(batch.name), asked)
        sepa_file_was_not_sent(batch.name, confirmed=1)
        new = self._generate_4741(batch.name)
        self.assertEqual(new, ("25.00", {build_end_to_end_id(stays["invoice"].name): "25.00"}))
        process_batch(batch.name)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)

    def test_another_attachment_stays_with_the_batch(self):
        _chains, batch, _asked = self._draft_and_file_4918("OtherFile")
        note = frappe.get_doc(
            {
                "doctype": "File",
                "file_name": f"approval-{batch.name}.txt",
                "attached_to_doctype": BATCH,
                "attached_to_name": batch.name,
                "content": "approved",
                "is_private": 1,
            }
        ).insert()
        sepa_file_was_not_sent(batch.name, confirmed=1)
        self.assertEqual(frappe.get_all("File", {"attached_to_name": batch.name}, pluck="name"), [note.name])

    def test_the_log_says_what_to_do_when_it_was_a_mistake(self):
        _chains, batch, _asked = self._draft_and_file_4918("Mistake")
        sepa_file_was_not_sent(batch.name, confirmed=1)
        self.assertIn("do not send the new file", frappe.db.get_value(BATCH, batch.name, "batch_log"))

    def test_the_next_file_is_not_for_a_date_in_the_past(self):
        _chains, draft, _asked = self._draft_and_file_4918("PastDraft")
        _chains, submitted, _asked = self._draft_and_file_4918("PastSubmitted")
        self._submit_4918(submitted)
        later = f"choose a later date when you make the file. {WARNING}"
        for batch, advice in ((draft, "a future date"), (submitted, later)):
            with self.subTest(docstatus=batch.name):
                frappe.db.set_value(BATCH, batch.name, "batch_date", add_days(today(), -1))
                # Until then it is about the existing file, and the date does not stop it.
                self.assertEqual(self._generate_4741(batch.name)[0], "25.00")
                sepa_file_was_not_sent(batch.name, confirmed=1)
                doc = frappe.get_doc(BATCH, batch.name)
                self._refused_any_4918(doc.generate_sepa_xml, f"is in the past.*{advice}")
        frappe.db.set_value(BATCH, draft.name, "batch_date", today())
        self.assertEqual(self._generate_4741(draft.name)[0], "25.00")

    def test_submit_to_bank_does_not_make_the_next_file(self):
        """A page that was opened before still has the button "Submit to Bank"."""
        self.expectErrorLog("SEPA Direct Debit Batch Processing Error")
        self.expectErrorLog("SEPA Direct Debit Payment Error")
        _chains, batch, _asked = self._draft_and_file_4918("OldPage")
        self._submit_4918(batch)
        sepa_file_was_not_sent(batch.name, confirmed=1)
        self._refused_4918(batch, lambda: process_batch(batch.name), "Generate SEPA File", WARNING)

        asked = self._generate_4741(batch.name)
        self.assertEqual(asked[0], "25.00")
        process_batch(batch.name)
        self.assertEqual(frappe.db.get_value(BATCH, batch.name, "status"), "Submitted")

    def test_the_same_rows_get_another_message_number(self):
        _chains, batch, asked = self._draft_and_file_4918("SameRows")
        sepa_file_was_not_sent(batch.name, confirmed=1)
        self.assertEqual(self._generate_4741(batch.name), asked)
        self.assertNotEqual(self._stored_doc_4918(batch).sepa_message_id, batch.sepa_message_id)

    def test_the_draft_can_be_discarded(self):
        (chain,), batch, _asked = self._draft_and_file_4918("NotSentDiscard")
        sepa_file_was_not_sent(batch.name, confirmed=1)
        frappe.get_doc(BATCH, batch.name).discard()
        other = self._another_batch_4741(chain, 25, submit=False)
        self.assertEqual(self._generate_4741(other.name)[0], "25.00")

    def test_a_submitted_batch(self):
        _chains, batch, asked = self._draft_and_file_4918("NotSentSubmitted")
        self._submit_4918(batch)
        sepa_file_was_not_sent(batch.name, confirmed=1)
        doc = self._stored_doc_4918(batch)
        self.assertEqual((doc.docstatus, doc.status, doc.sepa_file_generated), (1, "Draft", 0))
        with self.assertRaisesRegex(frappe.ValidationError, "SEPA file must be generated"):
            mark_invoices_as_paid(batch.name)
        self.assertEqual(self._generate_4741(batch.name), asked)

    def test_a_row_that_was_left_out_stays_marked(self):
        """Another batch may have taken its invoice."""
        left_out, _control, batch, asked = self._draft_with_a_row_left_out_4918("StaysOut")
        other = self._another_batch_4741(left_out, 15, submit=False)
        sepa_file_was_not_sent(batch.name, confirmed=1)
        self.assertEqual(self._row_4741(batch.name, left_out).status, "Failed")
        self.assertEqual(self._generate_4741(batch.name), asked)
        self.assertEqual(self._generate_4741(other.name)[0], "15.00")

    def test_a_row_that_was_left_out_counts_again(self):
        """Without a file nothing is left out of it, so staff must solve the row or remove it."""
        left_out, _control, batch, _asked = self._draft_with_a_row_left_out_4918("CountsAgain")
        sepa_file_was_not_sent(batch.name, confirmed=1)
        doc = self._stored_doc_4918(batch)
        self._refused_any_4918(doc.save, "only 15.00 is still owed")
        doc = self._stored_doc_4918(batch)
        doc.remove(next(row for row in doc.invoices if row.invoice == left_out["invoice"].name))
        doc.save()

    def test_only_a_generated_batch_becomes_a_draft_again(self):
        _chains, batch, _asked = self._draft_and_file_4918("RolledBack")
        self._submit_4918(batch)
        frappe.db.set_value(BATCH, batch.name, "status", "Rolled Back")
        sepa_file_was_not_sent(batch.name, confirmed=1)
        self.assertEqual(frappe.db.get_value(BATCH, batch.name, "status"), "Rolled Back")

    def test_not_for_a_cancelled_batch(self):
        _chains, batch, _asked = self._draft_and_file_4918("Cancelled")
        self._submit_4918(batch).cancel()
        self._refused_4918(batch, lambda: sepa_file_was_not_sent(batch.name, confirmed=1), "is cancelled")

    def test_it_asks_for_a_confirmation(self):
        _chains, batch, _asked = self._draft_and_file_4918("Confirm")
        self._refused_4918(batch, lambda: sepa_file_was_not_sent(batch.name), "confirm")
        self._refused_4918(batch, lambda: sepa_file_was_not_sent(batch.name, confirmed="0"), "confirm")

    def test_who_may_say_it(self):
        _chains, batch, _asked = self._draft_and_file_4918("Who")
        before = self._in_database_4918(batch)
        for role in ("Verenigingen Staff", "Verenigingen Member"):
            with self.subTest(role=role), self.as_role(role):
                with self.assertRaises(frappe.PermissionError):
                    sepa_file_was_not_sent(batch.name, confirmed=1)
        self.assertEqual(self._in_database_4918(batch), before)

    def test_not_for_a_batch_without_a_file(self):
        _chains, batch = self._draft_4918("NoFile")
        self._refused_4918(batch, lambda: sepa_file_was_not_sent(batch.name, confirmed=1), "has no SEPA file")

    def test_not_after_it_was_submitted_to_the_bank(self):
        _chains, batch, _asked = self._draft_and_file_4918("Sent")
        self._submit_4918(batch)
        process_batch(batch.name)
        self._refused_4918(
            batch,
            lambda: sepa_file_was_not_sent(batch.name, confirmed=1),
            frappe.format(today(), "Date"),
        )

    def test_not_for_an_old_batch_without_the_date_of_submission(self):
        _chains, batch, _asked = self._draft_and_file_4918("SentLongAgo")
        self._submit_4918(batch)
        frappe.db.set_value(BATCH, batch.name, "status", "Submitted")
        self._refused_4918(
            batch, lambda: sepa_file_was_not_sent(batch.name, confirmed=1), "was submitted to the bank."
        )

    def test_not_after_a_payment_was_booked(self):
        def marked_as_paid(chain, batch):
            self.assertEqual(mark_invoices_as_paid(batch.name), 1)

        def returned(chain, batch):
            marked_as_paid(chain, batch)
            self.assertEqual(self._return_4741(chain, 25.0)["status"], "processed")

        def by_hand(chain, batch):
            self._booked_by_hand_4918(chain, batch)

        def by_an_older_version(chain, batch):
            """It wrote the batch only in the reference."""
            self._bank_made_entry_4741(chain, 25, reference_no=batch.name)

        def deposit(chain, batch):
            """Shortcut: what the reconciliation page writes on a deposit that it holds for staff."""
            transaction = frappe.new_doc("Bank Transaction")
            transaction.update({"date": today(), "deposit": 20, "currency": "EUR", "description": "4918"})
            transaction.insert()
            transaction.db_set("custom_sepa_batch", batch.name)

        def refused_by_the_bank(chain, batch):
            """Shortcut: a return before anything was booked leaves only this mark."""
            row = self._row_4741(batch.name, chain).name
            frappe.db.set_value(ROW, row, {"status": "Failed", "result_code": "AC04"})

        for booked in (marked_as_paid, returned, by_hand, by_an_older_version, deposit, refused_by_the_bank):
            with self.subTest(booked=booked.__name__):
                (chain,), batch, _asked = self._draft_and_file_4918("Booked" + booked.__name__.title())
                self._submit_4918(batch)
                booked(chain, batch)
                message = self._refused_4918(
                    batch, lambda b=batch: sepa_file_was_not_sent(b.name, confirmed=1), "was used by the bank"
                )
                self.assertNotIn("cancel batch", message)


class TestAFileIsNotMadeAgain4809(BatchWithAFileBase4918):
    def test_not_after_it_was_submitted_to_the_bank(self):
        """The invoice that was left out would fit now. The second file also repeated the first one."""
        left_out, _control, batch, _asked = self._draft_with_a_row_left_out_4918("Again")
        self._submit_4918(batch)
        process_batch(batch.name)
        (entry,) = frappe.get_all("Payment Entry", {"party": left_out["invoice"].customer, "docstatus": 1})
        frappe.get_doc("Payment Entry", entry.name).cancel()

        message = self._refused_4918(
            batch, frappe.get_doc(BATCH, batch.name).generate_sepa_xml, frappe.format(today(), "Date")
        )
        self.assertIn("new batch", message)
        self.assertEqual(frappe.db.count("SEPA Batch Upload Log", {"batch_name": batch.name}), 1)

        # The way that the message names.
        for screen in (
            sepa_batch_ui_secure.create_sepa_batch_validated_secure,
            sepa_batch_ui.create_sepa_batch_validated,
        ):
            frappe.db.savepoint("screen_4918")
            answer = screen(**self._create_payload_4741(left_out, 25.0))
            answer = answer.get("data") or answer
            self.assertEqual(
                self._generate_4741(answer["batch_name"]),
                ("25.00", {build_end_to_end_id(left_out["invoice"].name): "25.00"}),
            )
            frappe.db.rollback(save_point="screen_4918")

    def test_not_after_a_payment_was_booked_or_returned(self):
        (chain, _other), batch, _asked = self._draft_and_file_4918("PaidA", "PaidB")
        self._submit_4918(batch)
        self.assertEqual(mark_invoices_as_paid(batch.name), 2)
        # Another sign date makes another file, which the check on identical files lets through.
        frappe.db.set_value("SEPA Mandate", chain["mandate"].name, "sign_date", add_days(today(), -40))
        self._refused_4918(batch, frappe.get_doc(BATCH, batch.name).generate_sepa_xml, "was used by the bank")
        self.assertEqual(self._return_4741(chain, 25.0)["status"], "processed")
        self._refused_4918(batch, frappe.get_doc(BATCH, batch.name).generate_sepa_xml, "was used by the bank")

    def test_before_that_it_can_be_made_again(self):
        (chain,), batch, asked = self._draft_and_file_4918("MayAgain")
        self._submit_4918(batch)
        frappe.db.set_value("SEPA Mandate", chain["mandate"].name, "sign_date", add_days(today(), -40))
        self.assertEqual(self._generate_4741(batch.name), asked)


class TwoSessionsBase4918(BatchWithAFileBase4918):
    """What another session committed after this one started to read.

    COMMIT is raw SQL on purpose, as in TestTwoSessions4741: the other session must see the batch, and the
    committed release of these classes deletes it.
    """

    def setUp(self):
        super().setUp()
        # As MariaDB 10.6. Newer versions stop the second session themselves, with error 1020.
        if frappe.db.sql("SHOW VARIABLES LIKE 'innodb_snapshot_isolation'"):
            before = frappe.db.sql("SELECT @@innodb_snapshot_isolation")[0][0]
            frappe.db.sql("SET SESSION innodb_snapshot_isolation = OFF")
            self.addCleanup(frappe.db.sql, f"SET SESSION innodb_snapshot_isolation = {int(before)}")

    def _meanwhile_4918(self, batch, values, doctype=BATCH, name=None):
        """This session has its snapshot; then another one commits ``values``, on the batch if not told else."""
        frappe.db.sql("COMMIT")
        frappe.db.get_value(BATCH, batch.name, "submitted_on")
        site = frappe.local.site
        self._in_another_session_4918(site, doctype, name or batch.name, values)

    @staticmethod
    def _in_another_session_4918(site, doctype, name, values):
        def write():
            frappe.init(site=site)
            frappe.connect()
            try:
                frappe.db.set_value(doctype, name, values)
                frappe.db.sql("COMMIT")
            finally:
                frappe.destroy()

        thread = threading.Thread(target=write)
        thread.start()
        thread.join(timeout=60)


class TestTwoPeopleAtTheSameMoment4918(TwoSessionsBase4918):
    def _submitted_4918(self, name):
        _chains, batch, _asked = self._draft_and_file_4918(name)
        return self._submit_4918(batch)

    def test_one_submits_it_to_the_bank_and_the_other_says_not_sent(self):
        batch = self._submitted_4918("RaceSent")
        self._meanwhile_4918(batch, {"submitted_on": frappe.utils.now()})
        with self.assertRaisesRegex(frappe.ValidationError, "was submitted to the bank"):
            sepa_file_was_not_sent(batch.name, confirmed=1)

    def test_the_log_keeps_what_the_other_wrote(self):
        batch = self._submitted_4918("RaceLog")
        self._meanwhile_4918(batch, {"batch_log": "written by the other"})
        sepa_file_was_not_sent(batch.name, confirmed=1)
        log = frappe.db.get_value(BATCH, batch.name, "batch_log")
        self.assertIn("written by the other", log)
        self.assertIn(batch.sepa_message_id, log)

    def test_one_submits_it_to_the_bank_and_the_other_makes_it_again(self):
        batch = self._submitted_4918("RaceSentAgain")
        doc = frappe.get_doc(BATCH, batch.name)
        self._meanwhile_4918(batch, {"submitted_on": frappe.utils.now()})
        with self.assertRaisesRegex(frappe.ValidationError, "was submitted to the bank"):
            doc.generate_sepa_xml()

    def test_one_says_not_sent_and_the_other_goes_on(self):
        released = {"sepa_file_generated": 0, "sepa_file": None, "sepa_message_id": None, "status": "Draft"}
        self.expectErrorLog("SEPA Direct Debit Batch Processing Error")
        self.expectErrorLog("SEPA Direct Debit Payment Error")

        def to_the_bank(doc):
            doc.process_batch()

        def to_the_bank_with_the_button(doc):
            process_batch(doc.name)

        def booked(doc):
            doc.mark_invoices_as_paid()

        for go_on in (to_the_bank, to_the_bank_with_the_button, booked):
            with self.subTest(go_on=go_on.__name__):
                batch = self._submitted_4918("Race" + go_on.__name__.title().replace("_", ""))
                doc = frappe.get_doc(BATCH, batch.name)
                self._meanwhile_4918(batch, released)
                with self.assertRaisesRegex(frappe.ValidationError, "SEPA file must be generated"):
                    go_on(doc)
                frappe.db.rollback()
                self.assertIsNone(frappe.db.get_value(BATCH, batch.name, "submitted_on"))

    def test_one_says_not_sent_and_the_other_makes_the_file_again(self):
        batch = self._submitted_4918("RaceAgain")
        doc = frappe.get_doc(BATCH, batch.name)
        self._meanwhile_4918(
            batch,
            {
                "sepa_file_generated": 0,
                "sepa_file": None,
                "sepa_message_id": None,
                "sepa_payment_info_id": None,
                "sepa_generation_date": None,
                "status": "Draft",
            },
        )
        doc.generate_sepa_xml()
        self.assertNotEqual(
            frappe.db.get_value(BATCH, batch.name, "sepa_message_id"), batch.sepa_message_id
        )
