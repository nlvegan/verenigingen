"""A batch rollback books no correction, and says so to the staff who must judge it (#4885).

The amounts: 25.00 invoiced, 10.00 paid by the member, 15.00 collected by the batch that is rolled back.
Only the mail service and its recipients are replaced.
"""

from unittest.mock import patch

import frappe
from MySQLdb import ProgrammingError

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.verenigingen_payments.utils import sepa_rollback_manager as srm

KINDS = {
    "batch_processing_failed": ("manual_correction", "check whether anything is still wrong"),
    "bank_rejection": ("credit_note", "credit note, if"),
    "validation_errors": ("manual_correction", "check whether anything is still wrong"),
    "mandate_issues": ("manual_correction", "check whether anything is still wrong"),
    "technical_error": ("account_adjustment", "journal entry, if"),
    "business_rule_violation": ("invoice_cancellation", "cancellation of the invoice, if"),
    "user_requested": ("manual_correction", "check whether anything is still wrong"),
    "compliance_issue": ("credit_note", "credit note, if"),
}
BOOKED = ("Journal Entry", "Sales Invoice", "Payment Entry")


class TestRollbackCorrectionsByHand4885(SecondDebitBase4741):
    def _batch_4885(self, collected=True, invoices=1):
        """(chains, batch) of partly paid invoices; collected by the batch or not yet."""
        earlier, self._customers_4741 = self._customers_4741, []
        try:
            chains = [self._chain_4741(f"ByHand{n}", paid=10) for n in range(invoices)]
            batch = self._submitted_batch_4741(*chains)
        finally:
            self._customers_4741 = earlier + self._customers_4741
        if collected:
            batch.mark_invoices_as_paid()
        return chains, batch

    def _roll_back_4885(self, batch, reason="technical_error", scope="full_batch", invoices=None):
        """(result, the one mail)"""
        mails = []
        with (
            patch.object(srm, "get_email_service") as service,
            patch.object(
                srm.SEPARollbackManager, "_get_notification_recipients", return_value=["a4885@test.invalid"]
            ),
        ):
            service.return_value.send_simple_email.side_effect = lambda **mail: mails.append(mail)
            result = srm.initiate_sepa_batch_rollback(batch.name, reason, scope, invoices)
        (mail,) = mails
        return result, mail

    def _status_4885(self, result):
        status = srm.get_rollback_operation_status(result["operation_id"])
        self.assertIs(status["success"], True, status)
        return status

    def _rows_4885(self, result):
        return frappe.db.sql(
            """SELECT action_type, status, original_invoice FROM `tabSEPA_Compensation_Transaction`
            WHERE operation_id = %s""",
            result["operation_id"],
            as_dict=True,
        )

    def _payment_of_4885(self, batch):
        return frappe.get_last_doc("Payment Entry", {"reference_no": batch.name}).name

    def _assert_named_4885(self, result, mail, *texts):
        """Every reader of the rollback finds the texts: result, message, mail and status call."""
        self.assertIs(result["success"], True, result)
        status = self._status_4885(result)
        (work,), (later,) = result["work_by_hand"], status["work_by_hand"]
        self.assertEqual(work, later)
        for source in (work["text"], result["message"], mail["message"], status["message"]):
            for text in texts:
                self.assertIn(text, source)

    def test_every_reason_leaves_its_correction_to_staff(self):
        self.assertEqual(set(KINDS), {reason.value for reason in srm.RollbackReason})
        for reason, (kind, words) in KINDS.items():
            with self.subTest(reason=reason):
                (chain,), batch = self._batch_4885()
                payment = self._payment_of_4885(batch)
                before = {doctype: frappe.db.count(doctype) for doctype in BOOKED}
                result, mail = self._roll_back_4885(batch, reason)

                # The books: the payment is cancelled, the invoice is open again, nothing else is booked.
                self.assertEqual({doctype: frappe.db.count(doctype) for doctype in BOOKED}, before)
                self.assertEqual(self._docstatus_4741(payment), 2)
                self.assertEqual(self._invoice_state_4741(chain), ("Partly Paid", 15.0))

                (row,) = self._rows_4885(result)
                self.assertEqual((row.action_type, row.status), (kind, "requires_manual_action"))
                self.assertEqual(result["work_by_hand"][0]["correction"], kind)
                self._assert_named_4885(
                    result,
                    mail,
                    chain["invoice"].name,
                    chain["member"].name,
                    "€15.00: " + words,
                    f"Already cancelled, do not reverse it again: payment {payment} (€15.00)",
                    "The invoice is now Partly Paid, with €15.00 open",
                )
                for text in (result["message"], mail["message"], self._status_4885(result)["message"]):
                    self.assertIn("The app has booked no correction", text)
                for text in (mail["subject"], mail["message"]):
                    self.assertIn("Completed (corrections by hand)", text)

    def test_a_batch_that_was_not_collected_has_no_cancelled_payment(self):
        _chains, batch = self._batch_4885(collected=False)
        self._assert_named_4885(
            *self._roll_back_4885(batch), "No payment of this batch was cancelled", "€15.00 open"
        )

    def test_a_payment_that_does_not_name_the_batch(self):
        """The bank matcher books it with the bank's own reference."""
        chain = self._chain_4741("ByHandBank", paid=10)
        batch = self._another_batch_4741(chain, 15)
        entry = self._bank_made_entry_4741(chain, 15)
        self._mark_collected_4741(batch)
        self._assert_named_4885(*self._roll_back_4885(batch), f"payment {entry.name} (€15.00)")

    def test_a_payment_that_staff_cancelled_before(self):
        _chains, batch = self._batch_4885()
        payment = self._payment_of_4885(batch)
        self._cancel_entry_4741(payment)
        self._assert_named_4885(*self._roll_back_4885(batch), f"payment {payment} (€15.00)")

    def test_the_status_call_says_what_is_open_now(self):
        (chain,), batch = self._batch_4885()
        result, _mail = self._roll_back_4885(batch)
        self._pay_4741(chain["invoice"].name, 15)
        self.assertIn(
            "The invoice is now Paid, with €0.00 open", self._status_4885(result)["work_by_hand"][0]["text"]
        )

    def test_every_invoice_has_its_own_line(self):
        chains, batch = self._batch_4885(invoices=2)
        result, mail = self._roll_back_4885(batch)
        names = {chain["invoice"].name for chain in chains}
        for work in (result["work_by_hand"], self._status_4885(result)["work_by_hand"]):
            self.assertEqual({entry["invoice"] for entry in work}, names)
        self.assertEqual(mail["message"].count("<li>"), 2)

    def test_an_invoice_that_is_named_twice_needs_one_correction(self):
        (chain, _other), batch = self._batch_4885(invoices=2)
        name = chain["invoice"].name
        result, mail = self._roll_back_4885(batch, scope="partial_batch", invoices=f"{name},{name}")
        self.assertEqual([row.original_invoice for row in self._rows_4885(result)], [name])
        self._assert_named_4885(result, mail, name)

    def test_books_that_cannot_be_read(self):
        """The rollback is done and committed, so it keeps its result; staff check the payment first."""
        frames = {"_cancelled_payments_in_books"}
        for error in ({"code": 1213, "rollback_sql": "ROLLBACK"}, {"code": 1146, "error_class": ProgrammingError}):
            for persistent in (False, True):
                with self.subTest(code=error["code"], persistent=persistent):
                    (chain,), batch = self._batch_4885()
                    payment = self._payment_of_4885(batch)
                    with driver_fault(frames=frames, persistent=persistent, **error) as fired:
                        result, mail = self._roll_back_4885(batch)
                    self.assertTrue(fired, "the fault was never reached")
                    self.assertIs(result["success"], True, result)
                    self.assertEqual(len(result["missing_records"]), int(persistent))
                    unknown = "Check first whether the payment of this batch is cancelled"
                    for text in (result["message"], mail["message"]):
                        self.assertEqual(unknown in text, persistent)
                        self.assertEqual(payment in text, not persistent)
                        self.assertIn(chain["invoice"].name, text)
                    self.assertEqual("records missing" in mail["subject"], persistent)
                    self.assertIn("corrections by hand", mail["subject"])
                    # Readable again, and this entry names its batch.
                    self.assertIn(payment, self._status_4885(result)["message"])

    def test_a_correction_without_a_row_is_still_named(self):
        (chain,), batch = self._batch_4885()
        with driver_fault(
            match="INSERT INTO `tabSEPA_Compensation_Transaction`",
            code=1213,
            rollback_sql="ROLLBACK",
            persistent=True,
        ) as fired:
            result, mail = self._roll_back_4885(batch)
        self.assertTrue(fired, "the fault was never reached")
        self.assertEqual(self._rows_4885(result), [])
        self._assert_named_4885(result, mail, chain["invoice"].name, "€15.00: journal entry")
        self.assertIn("Completed (records missing, corrections by hand)", mail["subject"])

    def test_an_older_row_that_says_completed(self):
        for collected, words in ((True, "Already cancelled"), (False, "Check first whether the payment")):
            with self.subTest(collected=collected):
                (chain,), batch = self._batch_4885(collected=collected)
                result, _mail = self._roll_back_4885(batch, "bank_rejection")
                frappe.db.sql(
                    """UPDATE `tabSEPA_Compensation_Transaction` SET status = 'completed', metadata = NULL
                    WHERE operation_id = %s""",
                    result["operation_id"],
                )
                (work,) = self._status_4885(result)["work_by_hand"]
                for text in (chain["invoice"].name, "€15.00: credit note", words):
                    self.assertIn(text, work["text"])

    def test_the_list_counts_the_corrections(self):
        _chains, batch = self._batch_4885(invoices=2)
        self._roll_back_4885(batch)
        (listed,) = srm.list_rollback_operations(batch_name=batch.name)["operations"]
        self.assertEqual((listed["status"], listed["corrections_by_hand"]), ("completed", 2))

    def test_a_failed_rollback_asks_for_no_correction(self):
        _chains, batch = self._batch_4885()
        with driver_fault(frames={"_rollback_batch_status"}, code=1205) as fired:
            result, mail = self._roll_back_4885(batch)
        self.assertTrue(fired, "the fault was never reached")
        self.assertEqual((result["success"], result["work_by_hand"]), (False, []))
        self.assertNotIn("by hand", mail["subject"] + mail["message"] + result["message"])
        self.assertEqual(self._status_4885(result)["work_by_hand"], [])
        (listed,) = srm.list_rollback_operations(batch_name=batch.name)["operations"]
        self.assertEqual((listed["status"], listed["corrections_by_hand"]), ("failed", 0))

    def test_a_member_name_is_text_in_the_mail(self):
        _chains, batch = self._batch_4885()
        frappe.db.set_value(
            "Direct Debit Batch Invoice", batch.invoices[0].name, "member_name", "<b>Jan</b> 4885"
        )
        _result, mail = self._roll_back_4885(batch)
        self.assertIn("&lt;b&gt;Jan&lt;/b&gt; 4885", mail["message"])
        self.assertNotIn("<b>Jan", mail["message"])

    def test_the_status_call_names_members_only_to_who_may_see_the_batch(self):
        """More roles can call it than can read a batch; those who can start a rollback get everything."""
        (chain,), batch = self._batch_4885()
        result, _mail = self._roll_back_4885(batch)
        for role, lines in (
            ("Verenigingen Volunteer", 0),
            ("Verenigingen Staff", 1),
            ("Verenigingen Administrator", 1),
        ):
            with self.subTest(role=role):
                user = self.create_test_user_with_roles(
                    f"by-hand-{frappe.generate_hash(length=8)}@test.invalid", roles=[role]
                )
                with self.as_user(user.name):
                    status = srm.SEPARollbackManager().get_rollback_status(result["operation_id"])
                self.assertEqual(len(status["work_by_hand"]), lines)
                self.assertEqual(chain["member"].full_name in status["message"], bool(lines))
                self.assertIn("Corrections that staff must judge by hand: 1", status["message"])
