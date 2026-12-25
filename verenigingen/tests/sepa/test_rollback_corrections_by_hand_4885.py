"""A batch rollback books no correction, and says so to the staff who must judge it (#4885).

The amounts: 25.00 invoiced, 10.00 paid by the member, 15.00 collected by the batch that is rolled back.
Only the mail service and its recipients are replaced.
"""

from unittest.mock import patch

import frappe
from MySQLdb import ProgrammingError

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.verenigingen_payments.utils import sepa_rollback_manager as srm

CREDIT_NOTE = "credit note for at most €15.00, if the member does not have to pay that"
MANUAL = "check whether anything is still wrong"
KINDS = {
    "batch_processing_failed": ("manual_correction", MANUAL),
    "bank_rejection": ("credit_note", CREDIT_NOTE),
    "validation_errors": ("manual_correction", MANUAL),
    "mandate_issues": ("manual_correction", MANUAL),
    "technical_error": ("account_adjustment", "journal entry for at most €15.00, if an account is still wrong"),
    "business_rule_violation": (
        "invoice_cancellation",
        "cancellation of the whole invoice of €25.00, if the invoice itself is wrong. "
        "Decide first what happens with the €10.00 that is already paid or credited",
    ),
    "user_requested": ("manual_correction", MANUAL),
    "compliance_issue": ("credit_note", CREDIT_NOTE),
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
                    ": " + words,
                    "The batch collected €15.00",
                    f"Already cancelled, do not reverse it again: payment {payment} (€15.00)",
                    "Open now: €15.00 of €25.00",
                )
                for text in (result["message"], mail["message"], self._status_4885(result)["message"]):
                    self.assertIn("The app has booked no correction", text)
                for text in (mail["subject"], mail["message"]):
                    self.assertIn("Completed (corrections by hand)", text)

    def test_a_batch_that_was_not_collected_has_no_cancelled_payment(self):
        _chains, batch = self._batch_4885(collected=False)
        self._assert_named_4885(
            *self._roll_back_4885(batch),
            "The batch asked for €15.00, and it is not marked as collected",
            "The books show no payment of this batch on this invoice",
            "Open now: €15.00",
        )

    def test_a_payment_that_does_not_name_the_batch(self):
        """The bank matcher books it with the bank's own reference."""
        chain = self._chain_4741("ByHandBank", paid=10)
        batch = self._another_batch_4741(chain, 15)
        entry = self._bank_made_entry_4741(chain, 15)
        self._mark_collected_4741(batch)
        self._assert_named_4885(
            *self._roll_back_4885(batch),
            f"Already cancelled, do not reverse it again: payment {entry.name} (€15.00)",
        )

    def test_a_transfer_booked_as_direct_debit_is_not_named(self):
        """The bank matcher gives the member's own transfer the same mode of payment; it stays booked."""
        chain = self._chain_4741("ByHandTransfer")
        transfer = self._bank_made_entry_4741(chain, 10)
        batch = self._another_batch_4741(chain, 15)
        batch.mark_invoices_as_paid()
        result, _mail = self._roll_back_4885(batch)
        self.assertEqual(self._docstatus_4741(transfer.name), 1)
        self.assertNotIn(transfer.name, result["message"])

    def test_a_payment_that_staff_cancelled_before(self):
        _chains, batch = self._batch_4885()
        payment = self._payment_of_4885(batch)
        self._cancel_entry_4741(payment)
        self._assert_named_4885(*self._roll_back_4885(batch), f"payment {payment} (€15.00)")

    def test_a_cancelled_payment_that_names_the_batch_in_its_own_field(self):
        """As SEPA reconciliation books it; staff cancelled it before the rollback."""
        chain = self._chain_4741("ByHandField", paid=10)
        batch = self._another_batch_4741(chain, 15)
        entry = self._bank_made_entry_4741(chain, 15, custom_sepa_batch=batch.name)
        self._mark_collected_4741(batch)
        self._cancel_entry_4741(entry.name)
        self._assert_named_4885(
            *self._roll_back_4885(batch), f"Already cancelled, do not reverse it again: payment {entry.name}"
        )

    def test_a_payment_without_the_batch_that_staff_cancelled_before(self):
        """Nothing links the bank matcher's entry to the batch, so the text says what the books show."""
        chain = self._chain_4741("ByHandEarlier", paid=10)
        batch = self._another_batch_4741(chain, 15)
        entry = self._bank_made_entry_4741(chain, 15)
        self._mark_collected_4741(batch)
        self._cancel_entry_4741(entry.name)
        self._assert_named_4885(
            *self._roll_back_4885(batch),
            "The books show no payment of this batch on this invoice",
            f"Cancelled, and possibly of this batch: payment {entry.name} (€15.00)",
        )

    def test_a_cancelled_payment_of_another_batch_is_not_named(self):
        chain = self._chain_4741("ByHandOther", paid=10)
        batch = self._another_batch_4741(chain, 15)
        with self._before_1222_4741():
            other = self._another_batch_4741(chain, 15)
        for fields in ({"custom_sepa_batch": other.name}, {"reference_no": other.name}):
            entry = self._bank_made_entry_4741(chain, 15, **fields)
            self._cancel_entry_4741(entry.name)
        transfer = self._pay_4741(chain["invoice"].name, 5)
        self._cancel_entry_4741(transfer.name)
        result, _mail = self._roll_back_4885(batch)
        self.assertNotIn("payment ACC", result["message"])
        self.assertIn("The books show no payment of this batch", result["message"])

    def test_a_payment_of_the_batch_that_is_booked_again(self):
        """After the rollback; the text must not call it cancelled."""
        (chain,), batch = self._batch_4885()
        result, _mail = self._roll_back_4885(batch)
        entry = self._bank_made_entry_4741(chain, 15, custom_sepa_batch=batch.name)
        text = self._status_4885(result)["work_by_hand"][0]["text"]
        self.assertIn(f"Booked, and not cancelled: payment {entry.name} (€15.00)", text)
        self.assertNotIn("The books show no payment", text)
        cancelled = text.split("do not reverse it again: ")[1].split(". ")[0]
        self.assertNotIn(entry.name, cancelled)

    def test_the_correction_follows_what_is_open(self):
        """The batch asked for 15.00, and the member paid 5.00 of that meanwhile."""
        for reason, words in (
            ("bank_rejection", "credit note for at most €10.00"),
            ("technical_error", "journal entry for at most €10.00"),
            ("business_rule_violation", "the €15.00 that is already paid or credited"),
            ("user_requested", MANUAL),
        ):
            with self.subTest(reason=reason):
                (chain,), batch = self._batch_4885(collected=False)
                self._pay_4741(chain["invoice"].name, 5)
                self._assert_named_4885(
                    *self._roll_back_4885(batch, reason), words, "Open now: €10.00 of €25.00"
                )

    def test_a_whole_invoice_has_no_other_payment_to_decide_on(self):
        chain = self._chain_4741("ByHandWhole")
        batch = self._another_batch_4741(chain, 25)
        result, mail = self._roll_back_4885(batch, "business_rule_violation")
        self._assert_named_4885(result, mail, "cancellation of the whole invoice of €25.00")
        self.assertNotIn("Decide first", result["message"])

    def test_nothing_is_open(self):
        """The member paid in another way: no correction of 15.00 may be booked."""
        for reason, words in (
            ("bank_rejection", "no credit note seems needed"),
            ("technical_error", "no journal entry seems needed"),
            ("business_rule_violation", "no cancellation of the invoice seems needed"),
            ("user_requested", "no correction seems needed"),
        ):
            with self.subTest(reason=reason):
                (chain,), batch = self._batch_4885(collected=False)
                self._pay_4741(chain["invoice"].name, 15)
                result, mail = self._roll_back_4885(batch, reason)
                self._assert_named_4885(
                    result,
                    mail,
                    f"{words}, because nothing is open on the invoice",
                    "Check that the payments and credit notes on it are right",
                )
                self.assertNotIn("at most", result["message"])
                self.assertNotIn("whole invoice", result["message"])

    def test_an_invoice_that_is_cancelled(self):
        for reason, words in (
            ("bank_rejection", "no credit note is needed"),
            ("business_rule_violation", "no cancellation of the invoice is needed"),
        ):
            with self.subTest(reason=reason):
                (chain,), batch = self._batch_4885(collected=False)
                result, _mail = self._roll_back_4885(batch, reason)
                invoice = frappe.get_doc("Sales Invoice", chain["invoice"].name)
                invoice.flags.ignore_links = True  # the batch still names it
                invoice.cancel()
                (work,) = self._status_4885(result)["work_by_hand"]
                self.assertIn(f"{words}, because the invoice is cancelled", work["text"])
                for words_of_an_open_invoice in ("Open now", "at most", "whole invoice"):
                    self.assertNotIn(words_of_an_open_invoice, work["text"])
                self.assertIsNone(work["outstanding"])

    def test_an_invoice_that_does_not_exist_any_more(self):
        """Shortcut: the stored rollback is pointed at another name."""
        _chains, batch = self._batch_4885()
        result, _mail = self._roll_back_4885(batch, "bank_rejection")
        frappe.db.sql(
            "UPDATE `tabSEPA_Rollback_Operation` SET affected_invoices = %s WHERE operation_id = %s",
            ('["NO-SUCH-4885"]', result["operation_id"]),
        )
        (work,) = self._status_4885(result)["work_by_hand"]
        self.assertIn("no credit note is needed, because the invoice does not exist any more", work["text"])

    def test_a_collection_that_the_bank_returned(self):
        chain = self._chain_4741("ByHandReturned", paid=10)
        batch = self._another_batch_4741(chain, 15)
        batch.mark_invoices_as_paid()
        self._return_4741(chain)
        self.assertEqual(self._row_4741(batch.name, chain).status, "Failed")
        self._assert_named_4885(
            *self._roll_back_4885(batch),
            "The batch asked for €15.00, and the bank returned it",
            "Already cancelled, do not reverse it again",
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
        frames = {"_payments_in_books"}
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
                    unknown = "book nothing before you have looked at the invoice and the payment of this batch"
                    for text in (result["message"], mail["message"]):
                        self.assertEqual(unknown in text, persistent)
                        self.assertEqual("at most" in text, not persistent)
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
        self._assert_named_4885(result, mail, chain["invoice"].name, "journal entry for at most €15.00")
        self.assertIn("Completed (records missing, corrections by hand)", mail["subject"])

    def test_an_older_row_that_says_completed(self):
        for collected, *words in (
            (True, "Already cancelled", "The batch collected €15.00"),
            (False, "The books show no payment", "The batch row says €15.00"),
        ):
            with self.subTest(collected=collected):
                (chain,), batch = self._batch_4885(collected=collected)
                result, _mail = self._roll_back_4885(batch, "bank_rejection")
                frappe.db.sql(
                    """UPDATE `tabSEPA_Compensation_Transaction` SET status = 'completed', metadata = NULL
                    WHERE operation_id = %s""",
                    result["operation_id"],
                )
                (work,) = self._status_4885(result)["work_by_hand"]
                for text in (chain["invoice"].name, CREDIT_NOTE, *words):
                    self.assertIn(text, work["text"])

    def test_the_list_counts_the_corrections(self):
        lock_error = {"code": 1213, "rollback_sql": "ROLLBACK", "persistent": True}
        for match, status in (
            ("INSERT INTO `tabSEPA_Compensation_Transaction`", "completed"),
            ("UPDATE `tabSEPA_Rollback_Operation`", "pending"),
        ):
            with self.subTest(match=match):
                _chains, batch = self._batch_4885(invoices=2)
                with driver_fault(match=match, **lock_error) as fired:
                    self._roll_back_4885(batch)
                self.assertTrue(fired, "the fault was never reached")
                (listed,) = srm.list_rollback_operations(batch_name=batch.name)["operations"]
                self.assertEqual((listed["status"], listed["corrections_by_hand"]), (status, 2))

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

    def test_the_books_are_shown_to_who_may_read_them(self):
        (chain,), batch = self._batch_4885()
        payment = self._payment_of_4885(batch)
        result, _mail = self._roll_back_4885(batch, "bank_rejection")
        invoice = chain["invoice"].name
        for profile, reads in (
            ("Verenigingen National Board Member", False),
            ("Verenigingen Treasurer", True),
            ("Verenigingen Administrator", True),
            ("Verenigingen System Administrator", False),
        ):
            with self.subTest(profile=profile):
                with self.as_user(self._user_with_profile_4885(profile)):
                    self.assertEqual(frappe.has_permission("Sales Invoice", "read"), reads)
                    status = self._status_4885(result)
                (work,) = status["work_by_hand"]
                self.assertIn(work["text"], status["message"])
                self.assertIn(invoice, work["text"])
                self.assertIn("credit note", work["text"])
                for detail in (payment, "€15.00", "Open now"):
                    self.assertEqual(detail in status["message"], reads, detail)
                self.assertEqual("Ask the treasurer" in work["text"], not reads)
                if not reads:
                    self.assertEqual(set(work), {"invoice", "correction", "text"})

    def test_the_result_shows_the_books_to_who_may_read_them(self):
        """Not collected: this user may not cancel a payment, so the rollback would fail."""
        (chain,), batch = self._batch_4885(collected=False)
        with self.as_user(self._user_with_profile_4885("Verenigingen System Administrator")):
            result, _mail = self._roll_back_4885(batch, "bank_rejection")
        self.assertIs(result["success"], True, result)
        (work,) = result["work_by_hand"]
        self.assertEqual(set(work), {"invoice", "correction", "text"})
        self.assertIn(chain["invoice"].name, result["message"])
        self.assertIn("Ask the treasurer", result["message"])
        self.assertNotIn("€15.00", result["message"])

    def test_a_right_that_cannot_be_checked(self):
        """The rollback is done, so it keeps its result; the books are not shown."""
        _chains, batch = self._batch_4885(collected=False)
        # Mock justified: the check reads nothing from the database for Administrator.
        with patch.object(srm.frappe, "has_permission", side_effect=frappe.QueryTimeoutError):
            result, mail = self._roll_back_4885(batch)
        self.assertIs(result["success"], True, result)
        self.assertIn("Ask the treasurer", result["message"])
        self.assertIn("journal entry for at most €15.00", mail["message"])

    def test_the_right_to_read_payments_counts_too(self):
        _chains, batch = self._batch_4885()
        result, _mail = self._roll_back_4885(batch)
        allowed = frappe.has_permission
        with patch.object(
            frappe,
            "has_permission",
            lambda doctype, *args, **kwargs: doctype != "Payment Entry" and allowed(doctype, *args, **kwargs),
        ):
            self.assertIn("Ask the treasurer", self._status_4885(result)["message"])

    def _user_with_profile_4885(self, profile):
        email = f"by-hand-{frappe.generate_hash(length=8)}@test.invalid"
        user = self.create_test_user_with_roles(email, roles=["Verenigingen Member"])
        grant_matching_role_profiles(user.name, profile)
        return user.name
