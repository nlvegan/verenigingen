"""A batch rollback books no correction, and says so to the staff who must judge it (#4885).

The amounts: 25.00 invoiced, 10.00 paid by the member, 15.00 collected by the batch that is rolled back.
Only the mail service and its recipients are replaced.
"""

from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return
from frappe.utils import today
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
        "credit note for at most €15.00, if the invoice is wrong (batch ",
    ),
    "user_requested": ("manual_correction", MANUAL),
    "compliance_issue": ("credit_note", CREDIT_NOTE),
}
MAIL_KINDS = {
    "manual_correction": "check by hand",
    "credit_note": "credit note",
    "account_adjustment": "journal entry",
    "invoice_cancellation": "credit note, because the batch blocks cancelling the invoice",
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
        """Result, message and status call have the texts; the mail has the invoice and the kind only."""
        self.assertIs(result["success"], True, result)
        status = self._status_4885(result)
        (work,), (later,) = result["work_by_hand"], status["work_by_hand"]
        self.assertEqual(work, later)
        for source in (work["text"], result["message"], status["message"]):
            for text in texts:
                self.assertIn(text, source)
        self._assert_mail_4885(mail, work)

    def _assert_mail_4885(self, mail, *work):
        """The totals and, per correction, the invoice and the kind: no member and no other amount."""
        totals, corrections = mail["message"].split("The app has booked no correction")
        self.assertEqual(corrections.count("<li>"), len(work))
        for entry in work:
            self.assertIn(f"<li>Invoice {entry['invoice']}: {MAIL_KINDS[entry['correction']]}</li>", corrections)
            payments = [payment["name"] for payment in entry["payments"]]
            for private in (entry["member"], entry["member_name"], *payments):
                self.assertNotIn(private, mail["message"])
        self.assertNotIn("€", corrections)
        self.assertEqual(totals.count("€"), 1)
        self.assertIn("The amounts are on the invoice, and the treasurer can book the correction", corrections)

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
                    ": " + words + (f"{batch.name} blocks cancelling it)" if kind == "invoice_cancellation" else ""),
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
            ("business_rule_violation", "credit note for at most €10.00, if the invoice is wrong"),
            ("user_requested", MANUAL),
        ):
            with self.subTest(reason=reason):
                (chain,), batch = self._batch_4885(collected=False)
                self._pay_4741(chain["invoice"].name, 5)
                self._assert_named_4885(
                    *self._roll_back_4885(batch, reason), words, "Open now: €10.00 of €25.00"
                )

    def _credit_note_4885(self, chain, amount, own_balance=1):
        """ERPNext's own return; by default it keeps its balance and leaves the invoice open."""
        credit_note = make_sales_return(chain["invoice"].name)
        credit_note.ignore_pricing_rule = 1
        credit_note.items[0].update({"rate": amount, "price_list_rate": amount, "discount_percentage": 0})
        credit_note.insert()
        self.assertEqual(credit_note.grand_total, -amount)
        # After the insert: ERPNext compares the total of the whole invoice first and then sets it to 1.
        credit_note.update_outstanding_for_self = own_balance
        credit_note.submit()
        return credit_note

    def test_a_credit_note_that_exists_is_subtracted(self):
        for reason, words in (
            ("bank_rejection", "credit note for at most €10.00"),
            ("technical_error", "journal entry for at most €10.00"),
            ("business_rule_violation", "credit note for at most €10.00"),
        ):
            with self.subTest(reason=reason):
                (chain,), batch = self._batch_4885(collected=False)
                credit_note = self._credit_note_4885(chain, 5)
                self.assertEqual(self._invoice_state_4741(chain)[1], 15.0)
                self._assert_named_4885(
                    *self._roll_back_4885(batch, reason),
                    words,
                    f"Credit note {credit_note.name} (€5.00) exists, and €5.00 of it is not used yet",
                    "Open now: €15.00 of €25.00",
                )

    def test_a_credit_note_for_all_that_is_open(self):
        (chain,), batch = self._batch_4885()
        result, _mail = self._roll_back_4885(batch, "bank_rejection")
        credit_note = self._credit_note_4885(chain, 15)
        (work,) = self._status_4885(result)["work_by_hand"]
        self.assertIn("no credit note seems needed, because credit notes cover what is open", work["text"])
        self.assertIn(credit_note.name, work["text"])
        self.assertNotIn("at most", work["text"])

    def test_a_credit_note_that_is_used_is_not_subtracted_twice(self):
        """It went off the invoice, so what is open is already less."""
        (chain,), batch = self._batch_4885(collected=False)
        result, _mail = self._roll_back_4885(batch, "bank_rejection")
        credit_note = self._credit_note_4885(chain, 5, own_balance=0)
        self.assertEqual(self._invoice_state_4741(chain)[1], 10.0)
        (work,) = self._status_4885(result)["work_by_hand"]
        self.assertIn("credit note for at most €10.00", work["text"])
        self.assertIn(f"Credit note {credit_note.name} (€5.00) exists.", work["text"])

    def test_a_credit_note_that_is_cancelled_does_not_count(self):
        (chain,), batch = self._batch_4885(collected=False)
        result, _mail = self._roll_back_4885(batch, "bank_rejection")
        credit_note = self._credit_note_4885(chain, 5)
        credit_note.cancel()
        (work,) = self._status_4885(result)["work_by_hand"]
        self.assertIn("credit note for at most €15.00", work["text"])
        self.assertNotIn(credit_note.name, work["text"])

    def test_a_journal_entry_on_the_invoice_is_in_what_is_open(self):
        (chain,), batch = self._batch_4885(collected=False)
        result, _mail = self._roll_back_4885(batch)
        invoice = frappe.get_doc("Sales Invoice", chain["invoice"].name)
        line = {"cost_center": invoice.items[0].cost_center}
        entry = frappe.new_doc("Journal Entry")
        entry.update({"company": invoice.company, "posting_date": today()})
        entry.append(
            "accounts", {**line, "account": invoice.items[0].income_account, "debit_in_account_currency": 5}
        )
        entry.append(
            "accounts",
            {
                **line,
                "account": invoice.debit_to,
                "party_type": "Customer",
                "party": invoice.customer,
                "credit_in_account_currency": 5,
                "reference_type": "Sales Invoice",
                "reference_name": invoice.name,
            },
        )
        entry.insert()
        entry.submit()
        self.assertIn("journal entry for at most €10.00", self._status_4885(result)["message"])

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
                for words_of_an_open_invoice in ("Open now", "at most"):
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
        self._assert_mail_4885(mail, *result["work_by_hand"])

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
                    text = result["message"]
                    self.assertEqual(unknown in text, persistent)
                    self.assertEqual("at most" in text, not persistent)
                    self.assertEqual(payment in text, not persistent)
                    self.assertIn(chain["invoice"].name, text)
                    self.assertIn(f"Invoice {chain['invoice'].name}: journal entry", mail["message"])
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
                    self.assertEqual(frappe.has_permission("Sales Invoice", "read", doc=invoice), reads)
                    status = self._status_4885(result)
                (work,) = status["work_by_hand"]
                self.assertIn(work["text"], status["message"])
                self.assertIn(invoice, work["text"])
                self.assertIn("credit note", work["text"])
                for detail in (payment, "€15.00", "Open now"):
                    self.assertEqual(detail in status["message"], reads, detail)
                self.assertEqual("ask the treasurer" in work["text"], not reads)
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
        self.assertIn("ask the treasurer", result["message"])
        self.assertNotIn("€15.00", result["message"])

    def test_a_right_that_cannot_be_checked(self):
        """The rollback is done, so it keeps its result; the books are not shown."""
        _chains, batch = self._batch_4885(collected=False)
        # Mock justified: the check reads nothing from the database for Administrator.
        with patch.object(srm.frappe, "has_permission", side_effect=frappe.QueryTimeoutError):
            result, mail = self._roll_back_4885(batch)
        self.assertIs(result["success"], True, result)
        self.assertIn("ask the treasurer", result["message"])
        self.assertIn("journal entry", mail["message"])

    def test_the_right_to_read_payments_counts_too(self):
        _chains, batch = self._batch_4885()
        result, _mail = self._roll_back_4885(batch)
        allowed = frappe.has_permission
        with patch.object(
            frappe,
            "has_permission",
            lambda doctype, *args, **kwargs: doctype != "Payment Entry" and allowed(doctype, *args, **kwargs),
        ):
            self.assertIn("ask the treasurer", self._status_4885(result)["message"])

    def test_the_right_to_read_every_document_counts(self):
        """Two payments and a credit note: one that may not be read is enough to leave the books out."""
        (chain,), batch = self._batch_4885()
        first = self._payment_of_4885(batch)
        result, _mail = self._roll_back_4885(batch)
        second = self._bank_made_entry_4741(chain, 5, custom_sepa_batch=batch.name).name
        credit_note = self._credit_note_4885(chain, 5).name
        allowed = frappe.has_permission
        for refused in (None, first, second, credit_note):
            with (
                self.subTest(refused=refused),
                patch.object(
                    frappe,
                    "has_permission",
                    lambda *args, doc=None, **kwargs: (not refused or doc != refused)
                    and allowed(*args, doc=doc, **kwargs),
                ),
            ):
                text = self._status_4885(result)["message"]
                self.assertEqual("ask the treasurer" in text, bool(refused))
                for name in (first, second, credit_note):
                    self.assertEqual(name in text, not refused)

    def _user_with_profile_4885(self, profile):
        email = f"by-hand-{frappe.generate_hash(length=8)}@test.invalid"
        user = self.create_test_user_with_roles(email, roles=["Verenigingen Member"])
        grant_matching_role_profiles(user.name, profile)
        return user.name
