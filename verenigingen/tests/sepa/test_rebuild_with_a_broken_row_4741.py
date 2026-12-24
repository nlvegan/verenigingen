"""A SEPA file is only made again when it can repeat every row of the file that exists (#4741).

The existing file can be at the bank. A rebuilt file without one of its rows would free that invoice,
and the member could be debited by the first file and by a new batch.
"""

import frappe
from frappe.email.doctype.email_queue.email_queue import EmailQueue
from MySQLdb import ProgrammingError
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.test_mail_body_escaping_2307 import MailBodyEscapingBase
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
)
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import BatchValidationSummary, SEPAXMLAdapter
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id


class TestRebuildWithABrokenRow4741(SecondDebitBase4741):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("SEPA Direct Debit Batch Error")

    def _sent_with_two_rows_4741(self):
        """(the row that breaks, a control, their batch): submitted with a real file, then processed."""
        broken, control = self._chain_4741("BreaksLater"), self._chain_4741("StaysGood")
        (name,) = self._optimizer_batches_4741()
        frappe.get_doc("Direct Debit Batch", name).submit()
        process_batch(name)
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
        for fact in (batch_name, invoice, reason, "Do not collect them again until you know at the bank"):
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
        with self.assertRaises(frappe.ValidationError):
            self._rebuilt_4741(name)
        self.assertEqual(self._state_4741(name), before)

        result = self._return_4741(broken, 25.0)
        self.assertEqual(result["status"], "processed", result)
        self.assertEqual(self._invoice_state_4741(broken)[1], 25.0)

    def test_a_row_that_was_never_in_a_file_keeps_its_own_advice(self):
        """Batch with a file; the row it left out is broken again. Nobody asked the bank for that one."""
        stale, control, batch, first = self._left_out_4741()
        self._break_mandate_4741(stale)
        self.assertEqual(self._rebuilt_4741(batch.name), first)
        self.assertEqual(self._row_4741(batch.name, stale).status, "Failed")
        self.assertEqual(SEPAXMLAdapter._other_files_asking([stale["invoice"].name], "none"), {})

        self._break_mandate_4741(control)
        self._assert_refused_4741(control, batch.name, "Invalid debtor IBAN")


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
        self._alert_4741()
        self.assertEqual(frappe.db.count("Email Queue Recipient", {"recipient": "alert-4741@example.org"}), 1)
        EmailQueue.send.assert_not_called()
