"""A first SEPA file leaves out an invoice that another file already asks the bank for (#4741).

Every file here is made by the real generator. Two batches for one invoice are made as staff can make
them: with the form's Duplicate, or by hand.
"""

import re
import threading
from unittest.mock import patch

import frappe

from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.api.sepa_reconciliation import process_individual_return
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
)
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter
from verenigingen.verenigingen_payments.utils.sepa_conflict_detector import SEPAConflictDetector
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id


class TestOneFilePerInvoice4741(SecondDebitBase4741):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("SEPA Direct Debit Batch Error")

    def _sent_4741(self, chain, amount=25):
        """A batch by hand, submitted with its real file."""
        batch = self._another_batch_4741(chain, amount, submit=False)
        batch.submit()
        batch.reload()
        self.assertEqual(batch.status, "Generated")
        return batch

    def _file_asks_4741(self, batch, chain):
        batch.reload()
        content = frappe.get_doc("File", {"file_url": batch.sepa_file}).get_content()
        content = content.decode() if isinstance(content, bytes) else content
        return self._amounts_in_4741(content)[1].get(build_end_to_end_id(chain["invoice"].name))

    def _assert_no_file_4741(self, batch, chain, holder):
        """A batch of only this invoice: the submit is refused, and staff read which batch has it."""
        frappe.db.savepoint("refused_4741")
        with self.assertRaises(frappe.ValidationError) as refused:
            batch.submit()
        frappe.db.rollback(save_point="refused_4741")
        message = str(refused.exception)
        self.assertIn(chain["invoice"].name, message)
        self._assert_holder_stays_4741(message, holder)
        # The refused submit leaves a draft, and a draft cannot be cancelled.
        self.assertNotIn("Cancel", message)

    def _assert_holder_stays_4741(self, message, holder):
        """The holder may be at the bank. Cancelling it lets a second file ask for the same money."""
        warning = f"Do not cancel {holder.name} while the bank can still collect it"
        self.assertIn(warning, message)
        self.assertIn("process the return on that batch first", message)
        rest = message.replace(warning, "")
        self.assertNotRegex(rest, rf"(?i)cancel[^.]*{re.escape(holder.name)}")
        self.assertNotRegex(rest, r"(?i)cancel (it|that|the)\b")

    def _copy_4741(self, batch):
        copy = self._duplicate_4741(batch.name)
        copy.insert()
        return copy

    def test_a_copy_of_a_batch_that_has_its_file(self):
        def generated(batch):
            return "Generated"

        def submitted(batch):
            process_batch(batch.name)
            return "Submitted"

        def failed(batch):
            """Shortcut: nothing could be booked. The bank has the file all the same (#2946)."""
            batch.db_set("status", "Failed")
            row = batch.invoices[0].name
            frappe.db.set_value(
                "Direct Debit Batch Invoice", row, {"status": "Failed", "result_code": "RJCT"}
            )
            return "Failed"

        for state in (generated, submitted, failed):
            with self.subTest(state=state.__name__):
                chain = self._chain_4741("CopySent")
                batch = self._sent_4741(chain)
                expected = state(batch)
                self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), expected)
                self._assert_no_file_4741(self._copy_4741(batch), chain, batch)

    def test_two_copies_of_one_cancelled_batch(self):
        chain = self._chain_4741("CopyTwice")
        original = self._sent_4741(chain)
        original.cancel()
        first, second = self._copy_4741(original), self._copy_4741(original)
        first.submit()
        self.assertEqual(self._file_asks_4741(first, chain), "25.00")
        self._assert_no_file_4741(second, chain, first)

        # The way out: once the first copy is cancelled, the second one collects.
        frappe.get_doc("Direct Debit Batch", first.name).cancel()
        second = frappe.get_doc("Direct Debit Batch", second.name)
        second.submit()
        self.assertEqual(self._file_asks_4741(second, chain), "25.00")

    def test_a_copy_takes_only_the_row_that_the_first_file_left_out(self):
        stale, control, batch, _first = self._left_out_4741()
        copy = self._duplicate_4741(batch.name)
        for row in copy.invoices:
            if row.invoice == stale["invoice"].name:
                row.amount = 15
        copy.insert()
        frappe.clear_messages()
        copy.submit()
        self.assertEqual(self._file_asks_4741(copy, stale), "15.00")
        self.assertIsNone(self._file_asks_4741(copy, control), "the control is asked by two files")
        row = self._row_4741(copy.name, control)
        self.assertEqual(row.status, "Failed")
        self.assertIn(batch.name, row.result_message)
        shown = " ".join(m["message"] for m in frappe.get_message_log())
        self.assertIn(control["invoice"].name, shown)
        self._assert_holder_stays_4741(shown, batch)
        self.assertIn("not collected automatically", shown)
        self.assertIn("add it to a new batch by hand", shown)

    def test_two_batches_by_hand(self):
        chain = self._chain_4741("ByHand")
        first = self._another_batch_4741(chain, 25, submit=False)
        second = self._another_batch_4741(chain, 25, submit=False)
        first.submit()  # a draft without a file does not stop it
        self._assert_no_file_4741(second, chain, first)

    def test_a_file_that_is_made_long_after_the_submit(self):
        """Batch A was submitted without a file; batch B has made one in the meantime."""
        stale, control, batch = self._deferred_batch_4741()
        other = self._sent_4741(control)
        self.expectErrorLog("DD SEPA Generation Error")
        with self.assertRaises(frappe.ValidationError) as refused:
            self._generate_4741(batch.name)
        message = str(refused.exception)
        self.assertIn("only 15.00 is still owed", message)
        self.assertIn(stale["invoice"].name, message)
        # This batch is submitted, has no file and must go; the other one must stay.
        self._assert_holder_stays_4741(message, other)
        self.assertIn(f"Cancel batch {batch.name}", message)

    def test_a_generation_that_stopped_halfway_counts_as_a_file(self):
        """The message id is stored before the file, so a commit in between leaves only the id."""
        chain = self._chain_4741("Halfway")
        first = self._another_batch_4741(chain, 25, submit=False)
        first.db_set("sepa_message_id", "BATCH-4741-HALFWAY")
        self._assert_no_file_4741(self._another_batch_4741(chain, 25, submit=False), chain, first)

    def test_the_rulebook_check_sees_it_too(self):
        chain = self._chain_4741("DryRun")
        first = self._sent_4741(chain)
        second = self._another_batch_4741(chain, 25, submit=False)
        with self.assertRaises(frappe.ValidationError) as refused:
            self._instructed_4741(second)
        self._assert_holder_stays_4741(str(refused.exception), first)
        self.assertNotIn("Cancel", str(refused.exception))

    def test_the_conflict_check_does_not_advise_to_cancel_a_batch_with_a_file(self):
        chain = self._chain_4741("Detector")
        batch = self._another_batch_4741(chain, 25, submit=False)

        def advice():
            (conflict,) = SEPAConflictDetector()._detect_cross_batch_conflicts(
                [{"invoice": chain["invoice"].name}]
            )
            return conflict.suggested_action

        self.assertIn("or cancel that batch", advice(), "control: no file yet")
        # A generation that stopped halfway: only the message id is stored.
        batch.db_set("sepa_message_id", "BATCH-4741-HALFWAY")
        self._assert_holder_stays_4741(advice(), batch)
        batch.submit()
        self._assert_holder_stays_4741(advice(), batch)

    def test_a_released_invoice_is_collected_again(self):
        def returned(chain, batch):
            self.assertEqual(mark_invoices_as_paid(batch.name), 1)
            member_id = frappe.db.get_value("Member", chain["member"].name, "member_id")
            result = process_individual_return(
                {"member_reference": member_id, "amount": 25.0, "return_reason": "x", "return_code": "AM04"}
            )
            self.assertEqual(result["status"], "processed", result)

        def rolled_back(chain, batch):
            self.assertIs(self._rollback_4741(batch.name)["success"], True)

        def cancelled(chain, batch):
            frappe.get_doc("Direct Debit Batch", batch.name).cancel()

        for release in (returned, rolled_back, cancelled):
            with self.subTest(release=release.__name__):
                chain = self._chain_4741("Released")
                release(chain, self._sent_4741(chain))
                self.assertEqual(self._file_asks_4741(self._sent_4741(chain), chain), "25.00")

    def test_the_rest_of_a_debit_that_is_booked(self):
        """Batch A collected and booked 10.00, so 15.00 is owed; undo the booking and A holds again."""
        chain = self._chain_4741("Rest")
        first = self._sent_4741(chain, 10)
        entry = self._bank_made_entry_4741(chain, 10)
        frappe.db.set_value("Payment Entry", entry.name, "custom_sepa_batch", first.name)
        self._mark_collected_4741(first)
        self.assertEqual(self._file_asks_4741(self._sent_4741(chain, 15), chain), "15.00")

        for undo in (self._cancel_entry_4741, self._unreconcile_entry_4741):
            with self.subTest(undo=undo.__name__):
                chain = self._chain_4741("Undone")
                first = self._sent_4741(chain)
                self.assertEqual(mark_invoices_as_paid(first.name), 1)
                undo(frappe.get_last_doc("Payment Entry", {"reference_no": first.name}).name)
                self._assert_no_file_4741(self._another_batch_4741(chain, 25, submit=False), chain, first)

    def test_a_debit_that_is_booked_for_less_than_the_bank_was_asked(self):
        """The bank was asked 25.00. A transfer of 10.00 came first, so only 15.00 was booked."""
        self.expectErrorLog("SEPA Batch - Debited And Booked Amounts Differ")
        chain = self._chain_4741("BookedLess")
        first = self._sent_4741(chain)
        transfer = self._pay_4741(chain["invoice"].name, 10)
        self.assertEqual(mark_invoices_as_paid(first.name), 1)
        self.assertEqual(self._booked_4741(first.name, chain), [15.0])
        self._cancel_entry_4741(transfer.name)
        self.assertEqual(self._invoice_state_4741(chain), ("Partly Paid", 10.0))
        self._assert_no_file_4741(self._another_batch_4741(chain, 10, submit=False), chain, first)

        # The way out in the runbook: the rest of what the bank collected is booked on the batch.
        self._bank_made_entry_4741(chain, 10, custom_sepa_batch=first.name)
        self.assertEqual(SEPAXMLAdapter._other_files_asking([chain["invoice"].name], "none"), {})

    def test_an_entry_over_two_invoices_counts_only_for_its_part(self):
        """One entry of 25.00 for this batch: 15.00 on its invoice and 10.00 on another one."""
        chain = self._chain_4741("SplitEntry")
        first = self._sent_4741(chain)
        other = self._second_invoice_4741(chain, 10)
        parts = [
            {"reference_doctype": "Sales Invoice", "reference_name": name, "allocated_amount": part}
            for name, part in ((chain["invoice"].name, 15), (other.name, 10))
        ]
        entry = self._bank_made_entry_4741(chain, 25, custom_sepa_batch=first.name, references=parts)
        self.assertEqual((entry.docstatus, entry.paid_amount), (1, 25))
        self.assertEqual(self._invoice_state_4741(chain), ("Partly Paid", 10.0))
        self.assertEqual(
            SEPAXMLAdapter._other_files_asking([chain["invoice"].name], "none"),
            {chain["invoice"].name: first.name},
        )

    def test_a_collected_remainder_does_not_ask_for_the_part_that_came_back(self):
        """The bank was asked 15.00 and that is booked. The 10.00 of the member is owed again."""
        chain = self._chain_4741("RestCollected", paid=10)
        first = self._sent_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(first.name), 1)
        (transfer,) = frappe.get_all(
            "Payment Entry",
            {"party": chain["invoice"].customer, "docstatus": 1, "reference_no": ["!=", first.name]},
            pluck="name",
        )
        self._cancel_entry_4741(transfer)
        self.assertEqual(self._file_asks_4741(self._sent_4741(chain, 10), chain), "10.00")

    def test_a_rebuilt_file_repeats_its_rows(self):
        """Two files from before this rule: the bank may have the first one already."""
        chain = self._chain_4741("Repeats")
        first = self._sent_4741(chain)
        self._another_batch_4741(chain, 25)
        self.assertEqual(self._instructed_4741(first)[0], "25.00")


class TestTwoSessions4741(SecondDebitBase4741):
    """Two connections, both past their last check before either has a file.

    COMMIT is raw SQL on purpose, as in test_history_lock_before_read_4597: the sessions must see each
    other's rows, and the committed release of these classes deletes them.
    """

    @staticmethod
    def _submit_in_a_session_4741(site, batch_name, start, outcome):
        frappe.init(site=site)
        frappe.connect()
        try:
            batch = frappe.get_doc("Direct Debit Batch", batch_name)
            start.wait(timeout=60)
            batch.submit()
            frappe.db.sql("COMMIT")
            outcome[batch_name] = "file"
        except Exception as e:
            frappe.db.rollback()
            outcome[batch_name] = e
        finally:
            frappe.destroy()

    def _submit_at_once_4741(self, batches):
        """Returns each session's outcome, and the batches that passed the check.

        Both sessions stand at the check of their row at the same time, unless one waits for a lock. The
        outcome alone proves nothing: the upload log's name series can also stop one of two sessions.
        """
        frappe.db.sql("COMMIT")
        both_inside = threading.Barrier(2)
        real = SEPAXMLAdapter._refuse_a_second_debit

        def meet_then_check(adapter, batch_doc, row):
            try:
                both_inside.wait(timeout=8)
            except threading.BrokenBarrierError:
                pass  # the other session waits for a lock
            real(adapter, batch_doc, row)
            passed.append(batch_doc.name)

        start, outcome, passed = threading.Barrier(2), {}, []
        threads = [
            threading.Thread(
                target=self._submit_in_a_session_4741, args=(frappe.local.site, b.name, start, outcome)
            )
            for b in batches
        ]
        with patch.object(SEPAXMLAdapter, "_refuse_a_second_debit", meet_then_check):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=120)
        frappe.db.rollback()  # a new snapshot, to see what the sessions committed
        self.assertEqual(sorted(outcome), sorted(b.name for b in batches), "a session did not end")
        return outcome, passed, both_inside.broken

    def test_only_one_of_them_gets_the_invoice(self):
        self.expectErrorLog("SEPA Direct Debit Batch Error")
        chain = self._chain_4741("Sessions")
        batches = [self._another_batch_4741(chain, 25, submit=False) for _ in range(2)]
        outcome, passed, _waited = self._submit_at_once_4741(batches)

        self.assertEqual(len(passed), 1, outcome)
        got = [name for name, result in outcome.items() if result == "file"]
        self.assertEqual(got, passed, outcome)
        (lost,) = [b for b in batches if b.name not in got]
        self.assertIsInstance(outcome[lost.name], (frappe.ValidationError, *NON_RESUMABLE_DB_ERRORS))

        # Trying again says why.
        with self.assertRaises(frappe.ValidationError) as refused:
            frappe.get_doc("Direct Debit Batch", lost.name).submit()
        self.assertIn(got[0], str(refused.exception))

    def test_batches_without_a_shared_invoice_do_not_wait_for_each_other(self):
        batches = [
            self._another_batch_4741(self._chain_4741(name), 25, submit=False) for name in ("Left", "Right")
        ]
        outcome, passed, waited = self._submit_at_once_4741(batches)
        self.assertFalse(waited, "one session waited for a lock of the other")
        self.assertEqual(sorted(passed), sorted(b.name for b in batches), outcome)
