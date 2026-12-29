"""A SEPA file is only made again when it can repeat every row of the file that exists (#4741).

The existing file can be at the bank. A rebuilt file without one of its rows would free that invoice,
and the member could be debited by the first file and by a new batch.
"""

from unittest.mock import patch

import frappe
from frappe.email.doctype.email_queue.email_queue import EmailQueue
from frappe.utils import CallbackManager
from MySQLdb import ProgrammingError
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.tests.test_mail_body_escaping_2307 import MailBodyEscapingBase
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    sepa_file_was_not_sent,
)
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import BatchValidationSummary, SEPAXMLAdapter
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id

# Without the batch on it, a later bank return cannot find the payment and the invoice stays paid.
BOOK_BY_HAND_4741 = "by hand, each with {0} in the field 'SEPA Batch' before it is submitted"


class TestRebuildWithABrokenRow4741(SecondDebitBase4741):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("SEPA Direct Debit Batch Error")

    def _sent_with_two_rows_4741(self):
        """(the row that breaks, a control, their batch): submitted with a real file.

        Not marked as submitted to the bank: after that the file is never made again (#4809).
        """
        broken, control = self._chain_4741("BreaksLater"), self._chain_4741("StaysGood")
        (name,) = self._optimizer_batches_4741()
        frappe.get_doc("Direct Debit Batch", name).submit()
        return broken, control, name

    def _state_4741(self, batch_name):
        batch = frappe.get_doc("Direct Debit Batch", batch_name)
        rows = [(r.invoice, r.status, r.result_code, r.result_message) for r in batch.invoices]
        return batch.status, batch.sepa_file, batch.sepa_message_id, batch.total_amount, batch.batch_log, rows

    def _break_mandate_4741(self, chain):
        """Shortcut: no form stores this IBAN."""
        frappe.db.set_value("SEPA Mandate", chain["mandate"].name, "iban", "NL00BANK0000000000")

    def _assert_refused_4741(self, broken, batch_name, reason):
        before = self._state_4741(batch_name)
        with self.assertRaises(frappe.ValidationError) as refused:
            frappe.get_doc("Direct Debit Batch", batch_name).generate_sepa_xml()
        message = str(refused.exception)
        invoice = broken["invoice"].name
        for fact in (batch_name, invoice, reason, "do not make or upload another one"):
            self.assertIn(fact, message)
        self.assertNotIn("add it to a new batch by hand", message)
        self.assertEqual(self._state_4741(batch_name), before)
        self.assertEqual(SEPAXMLAdapter._other_files_asking([invoice], "none"), {invoice: batch_name})

    def test_the_file_is_not_made_without_the_row(self):
        broken, control, name = self._sent_with_two_rows_4741()
        self._break_mandate_4741(broken)
        self._assert_refused_4741(broken, name, "Invalid debtor IBAN")

        # Repaired, the row is in the next file.
        frappe.db.set_value("SEPA Mandate", broken["mandate"].name, "iban", broken["mandate"].iban)
        total, asked = self._rebuilt_4741(name)
        self.assertEqual(total, "50.00")
        self.assertEqual(asked.keys(), {build_end_to_end_id(c["invoice"].name) for c in (broken, control)})

    def test_an_error_while_reading_the_row_does_not_free_it(self):
        broken, _control, name = self._sent_with_two_rows_4741()
        with driver_fault(
            1064,
            frames={"_refuse_a_second_debit"},
            match=broken["invoice"].name,
            error_class=ProgrammingError,
        ) as fired:
            self._assert_refused_4741(broken, name, "injected 1064")
        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(self._rebuilt_4741(name)[0], "50.00")

    def test_the_debit_of_the_first_file_is_booked_and_can_come_back(self):
        broken, control, name = self._sent_with_two_rows_4741()
        self._break_mandate_4741(broken)
        self._assert_refused_4741(broken, name, "Invalid debtor IBAN")

        self.assertEqual(mark_invoices_as_paid(name), 2)
        for chain in (broken, control):
            self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
        # Collected rows are repeated too, so they stop the rebuild as well.
        before = self._state_4741(name)
        with self.assertRaisesRegex(frappe.ValidationError, "was used by the bank"):
            frappe.get_doc("Direct Debit Batch", name).generate_sepa_xml()
        self.assertEqual(self._state_4741(name), before)

        result = self._return_4741(broken, 25.0)
        self.assertEqual(result["status"], "processed", result)
        self.assertEqual(self._invoice_state_4741(broken)[1], 25.0)

    def _refusal_4741(self, batch_name, action=None):
        with self.assertRaises(frappe.ValidationError) as refused:
            (action or frappe.get_doc("Direct Debit Batch", batch_name).generate_sepa_xml)()
        message = str(refused.exception)
        # Nothing about another file or batch comes before its condition.
        may_be_used, _sep, not_used = message.partition("Only if the existing file was not sent")
        for advice in ("make a new file", "new batch", "or cancel batch"):
            self.assertNotIn(advice, may_be_used)
        return may_be_used, not_used

    def test_the_way_out_of_a_submitted_batch(self):
        broken, _control, name = self._sent_with_two_rows_4741()
        self._break_mandate_4741(broken)
        may_be_used, not_used = self._refusal_4741(name)

        frappe.db.savepoint("way_out_4741")
        self.assertIn("choose 'The file was not sent to the bank' on the batch", not_used)
        sepa_file_was_not_sent(name, confirmed=1)
        self.assertIn("solve the reasons above and make a new file", not_used)
        frappe.db.set_value("SEPA Mandate", broken["mandate"].name, "iban", broken["mandate"].iban)
        self.assertEqual(self._generate_4741(name)[0], "50.00")

        # Or a new batch.
        self.assertIn(f"or cancel batch {name} and collect its invoices in a new batch", not_used)
        frappe.get_doc("Direct Debit Batch", name).cancel()
        broken["mandate"].reload()
        self._another_batch_4741(broken, 25)

        # The bank has the file.
        frappe.db.rollback(save_point="way_out_4741")
        self.assertIn(f"Mark batch {name} as paid, or process the returns on it", may_be_used)
        self.assertEqual(mark_invoices_as_paid(name), 2)

    def test_the_way_out_of_a_draft_with_a_file(self):
        """trigger_sepa_generation makes the file of a draft too. A draft cannot be cancelled."""
        chain = self._chain_4741("DraftFile")
        batch = self._another_batch_4741(chain, 25, submit=False)
        batch.generate_sepa_xml()
        self._break_mandate_4741(chain)
        may_be_used, not_used = self._refusal_4741(batch.name)
        self.assertNotIn("cancel", not_used.lower())
        self.assertIn("solve the reasons above and make a new file", not_used)

        self.assertIn("the IBAN on its row in this batch, and submit the batch first", may_be_used)
        frappe.db.set_value("SEPA Mandate", chain["mandate"].name, "iban", chain["mandate"].iban)
        batch = frappe.get_doc("Direct Debit Batch", batch.name)
        batch.submit()
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)

    def test_the_way_out_when_rows_are_booked_or_returned(self):
        """The file is not made again then (#4809), but the rulebook check still says what to do."""
        broken, _control, name = self._sent_with_two_rows_4741()
        self._break_mandate_4741(broken)
        self.assertEqual(mark_invoices_as_paid(name), 2)

        def check():
            self._instructed_4741(frappe.get_doc("Direct Debit Batch", name))

        may_be_used, not_used = self._refusal_4741(name, check)
        self.assertEqual(not_used, "")
        self.assertIn(f"Do not cancel batch {name}", may_be_used)

        # A returned debit proves that the bank used the file.
        self.assertEqual(self._return_4741(broken, 25.0)["status"], "processed")
        may_be_used, not_used = self._refusal_4741(name, check)
        self.assertEqual(not_used, "")
        self.assertIn("The bank returned a debit of this file, so it was used", may_be_used)

        # Marking as paid books the returned invoice too, although the bank gave the money back (#4717).
        self.assertNotIn(f"Mark batch {name} as paid", may_be_used)
        self.assertIn(f"Do not mark batch {name} as paid", may_be_used)
        self.assertIn(f"Process the returns on batch {name}", may_be_used)
        self.assertIn(BOOK_BY_HAND_4741.format(name), may_be_used)

    def test_the_rulebook_check_refuses_too(self):
        broken, _control, name = self._sent_with_two_rows_4741()
        self._break_mandate_4741(broken)
        with self.assertRaisesRegex(frappe.ValidationError, "cannot be made again"):
            self._instructed_4741(frappe.get_doc("Direct Debit Batch", name))

    def test_a_collected_row_of_a_batch_without_a_file_stays_collected(self):
        """Shortcut: a row booked before #1242, when marking as paid did not ask for a file."""
        chain, control = self._chain_4741("NoFileBooked"), self._chain_4741("NoFileControl")
        (name,) = self._optimizer_batches_4741()
        with patch(XML_GENERATION_4741):
            frappe.get_doc("Direct Debit Batch", name).submit()
        row = self._row_4741(name, chain).name
        frappe.db.set_value("Direct Debit Batch Invoice", row, "status", "Successful")
        self._break_mandate_4741(chain)
        self.assertEqual(self._generate_4741(name)[1].keys(), {build_end_to_end_id(control["invoice"].name)})
        self.assertEqual(self._row_4741(name, chain).status, "Successful")

    def test_a_row_that_was_never_in_a_file_keeps_its_own_advice(self):
        """Batch with a file; the row it left out is broken again. Nobody asked the bank for that one."""
        stale, control, batch, first = self._left_out_4741()
        self._break_mandate_4741(stale)
        self.assertEqual(self._rebuilt_4741(batch.name), first)
        self.assertEqual(self._row_4741(batch.name, stale).status, "Failed")
        self.assertEqual(SEPAXMLAdapter._other_files_asking([stale["invoice"].name], "none"), {})

        self._break_mandate_4741(control)
        self._assert_refused_4741(control, batch.name, "Invalid debtor IBAN")


class TestStrictModePassesErrorsOn4741(EnhancedTestCase):
    """Read as "not strict", an interrupted lookup made a file with invented sign dates."""

    def _strict_4741(self, code, error_class=None):
        frappe.clear_document_cache("Verenigingen Settings", "Verenigingen Settings")
        frappe.db.value_cache.clear()
        with driver_fault(code, frames={"_is_strict_mode"}, error_class=error_class) as fired:
            try:
                return SEPAXMLAdapter()._is_strict_mode()
            finally:
                self.assertTrue(fired, "the fault never fired")

    def test_a_lock_error_or_the_end_of_the_job(self):
        for expected, code, error_class in (
            (frappe.QueryDeadlockError, 1213, None),
            (frappe.QueryTimeoutError, 1205, None),
            (JobTimeoutException, 0, JobTimeoutException),
        ):
            with self.subTest(expected=expected.__name__), self.assertRaises(expected):
                self._strict_4741(code, error_class)


class TestAlertPassesErrorsOn4741(MailBodyEscapingBase):
    """A deadlock in the alert undoes the whole generation, so it may not end as an Error Log row."""

    TITLE = "SEPA validation alert failed"

    def setUp(self):
        super().setUp()
        frappe.db.set_single_value(
            "Verenigingen Settings", "stuck_schedule_notification_emails", "alert-4741@example.org"
        )

    def _alert_4741(self):
        summary = BatchValidationSummary(total_invoices=1)
        summary.add_skipped("INV-4741", "x")
        SEPAXMLAdapter()._send_validation_alert("DDB-4741", summary)

    def _faulty_alert_4741(self, expected, code, **fault):
        with driver_fault(code, match="tabEmail Queue", write_only=True, **fault) as fired:
            with self.assertRaises(expected):
                self._alert_4741()
        self.assertTrue(fired, "the fault never fired")

    def test_a_deadlock(self):
        self._faulty_alert_4741(frappe.QueryDeadlockError, 1213, rollback_sql="ROLLBACK")

    def test_a_lock_wait_timeout(self):
        self._faulty_alert_4741(frappe.QueryTimeoutError, 1205)

    def test_the_end_of_the_job(self):
        self._faulty_alert_4741(JobTimeoutException, 0, error_class=JobTimeoutException)

    def test_any_other_error_does_not_stop_the_file(self):
        self.expectErrorLog(self.TITLE)
        with driver_fault(1064, match="tabEmail Queue", write_only=True, error_class=ProgrammingError) as fired:
            self._alert_4741()
        self.assertTrue(fired, "the fault never fired")

    def test_the_mail_waits_for_the_commit(self):
        """Sending commits, so it must not happen while the file is still being made."""
        mine = {"recipient": "alert-4741@example.org"}
        before = frappe.get_all("Email Queue Recipient", filters=mine, pluck="parent")
        self._alert_4741()
        queued = set(frappe.get_all("Email Queue Recipient", filters=mine, pluck="parent")) - set(before)
        for name in queued:  # a cleanup of the base commits
            self.addCleanup(frappe.delete_doc, "Email Queue", name, force=True)
        self.assertEqual(len(queued), 1)
        EmailQueue.send.assert_not_called()

    def test_an_alert_that_is_undone_with_its_file_is_not_sent(self):
        """#5010: a refused file goes back to a savepoint, and that keeps what waits for the commit."""
        for undone in (False, True):
            with self.subTest(undone=undone):
                waiting = CallbackManager()
                frappe.db.savepoint("alert_5010")
                with patch.object(frappe.db, "after_commit", waiting):
                    self._alert_4741()
                if undone:
                    frappe.db.rollback(save_point="alert_5010")
                EmailQueue.send.reset_mock()
                waiting.run()
                self.assertEqual(EmailQueue.send.call_count, 0 if undone else 1)
                frappe.db.rollback(save_point="alert_5010")
