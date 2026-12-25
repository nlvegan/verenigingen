"""A bank deposit that was not booked for its direct debit batch is not called processed (#4922).

The answer says which invoice stopped it and what to do, nothing half is stored, and the deposit stays on the
list of the page, so that it can be matched again after the correction. Bank lines are submitted, as the
importers do.
"""

import json
from unittest.mock import patch

import frappe
from frappe.utils import flt, today

from verenigingen.api.sepa_duplicate_prevention import (
    ConcurrentOperationError,
    acquire_processing_lock,
    release_processing_lock,
)
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_row_must_be_in_file_4900 import ROW_4900, RowInFileBase4900
from verenigingen.tests.support.sepa_test_company import get_eur_bank_account
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.api import sepa_reconciliation as recon
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
)
from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
    PaymentReconciliationManager,
)
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE

BOOK_ROW_4922 = "_create_payment_entry_atomic"


class DepositBase4922(RowInFileBase4900):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("SEPA Batch Reconciliation")

    def _sent_4922(self, *first_names):
        """(chains, batch) of a batch that was sent to the bank with its file."""
        (*chains, name) = self._with_file_4900(*first_names)
        self._submit_4900(name)
        process_batch(name)  # the page offers a batch from then on
        return (*chains, name)

    def _line_4922(self, name, amount=None):
        line = self._deposit_4900(name, amount)
        line.submit()
        # The code under test rolls back the transaction, which would take the fixture with it.
        frappe.db.commit()
        return line

    def _entries_4922(self, *chains):
        """Submitted Payment Entries on these invoices, one item for each booking."""
        return frappe.get_all(
            "Payment Entry Reference",
            {"reference_name": ["in", [c["invoice"].name for c in chains]], "docstatus": 1},
            pluck="parent",
        )

    def _snapshot_4922(self, line, name, *chains):
        """Everything that a booking changes."""
        return {
            "line": frappe.db.get_value(
                "Bank Transaction",
                line.name,
                ["status", "allocated_amount", "custom_sepa_batch", "custom_processing_status", "modified"],
            ),
            "links": frappe.get_all("Bank Transaction Payments", {"parent": line.name}, pluck="payment_entry"),
            "tasks": frappe.get_all("ToDo", {"reference_name": name}, pluck="name"),
            "batch": frappe.db.get_value("Direct Debit Batch", name, "status"),
            "rows": frappe.get_all(ROW_4900, {"parent": name}, ["name", "status", "result_code"], order_by="name asc"),
            "usage": frappe.get_all(
                "SEPA Mandate Usage",
                {"reference_name": ["in", [c["invoice"].name for c in chains]]},
                ["name", "status"],
                order_by="name asc",
            ),
            "invoices": [self._invoice_state_4741(c) for c in chains],
            "entries": sorted(self._entries_4922(*chains)),
        }

    def _refused_4922(self, name, line, *chains):
        """Match the deposit; it must be refused, stored nowhere, and still be on the list. The answer."""
        before = self._snapshot_4922(line, name, *chains)
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False, response)
        self.assertEqual(self._snapshot_4922(line, name, *chains), before)
        self.assertTrue(self._found_4900(line, name), "the deposit is gone from the list")
        self.assertIn("Nothing was booked", response["error"])
        self.assertIn(name, response["error"])
        return response["error"]

    def _assert_booked_once_4922(self, name, line, *chains):
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], True, response)
        self.assertEqual(response["status"], "Fully Reconciled")
        self.assertEqual(line.custom_sepa_batch, name)
        self.assertEqual((line.allocated_amount, line.unallocated_amount), (line.deposit, 0))
        for chain in chains:
            self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
            self.assertEqual(len(self._entries_4922(chain)), 1)

    def _second_row_4922(self, error):
        """The first row is booked for real, the second one fails with ``error``."""
        real, calls = getattr(recon, BOOK_ROW_4922), []

        def book(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise error
            return real(*args, **kwargs)

        return patch.object(recon, BOOK_ROW_4922, book)


class TestAlreadyPaidByTransfer4922(DepositBase4922):
    """The ordinary case: a member paid by transfer while the direct debit was running."""

    def _paid_meanwhile_4922(self):
        paid, other, name = self._sent_4922("PaidMeanwhile", "NotPaid")
        transfer = self._pay_4741(paid["invoice"].name, 25)
        return paid, other, name, transfer, self._line_4922(name)

    def test_it_is_refused_and_names_the_invoice(self):
        paid, other, name, _transfer, line = self._paid_meanwhile_4922()
        told = self._refused_4922(name, line, paid, other)
        self.assertIn(paid["invoice"].name, told)
        self.assertNotIn(other["invoice"].name, told)
        self.assertIn("already fully paid", told)
        self.assertIn("UnReconcile", told)
        self.assertIn("Mark as Processed", told)

    def test_the_advice_to_take_the_transfer_off_the_invoice_works(self):
        paid, other, name, transfer, line = self._paid_meanwhile_4922()
        self._refused_4922(name, line, paid, other)
        self._unreconcile_entry_4741(transfer.name)
        frappe.db.commit()
        self._assert_booked_once_4922(name, line, paid, other)
        # What the member paid too much stays visible on the member's account.
        self.assertEqual(frappe.db.get_value("Payment Entry", transfer.name, "unallocated_amount"), 25)

    def test_the_advice_to_finish_by_hand_works(self):
        paid, other, name, transfer, line = self._paid_meanwhile_4922()
        self._refused_4922(name, line, paid, other)
        self.expectErrorLog("SEPA Direct Debit Payment Error")
        self.expectErrorLog("Debited And Booked Amounts Differ")

        mark_invoices_as_paid(name)
        booked = frappe.db.get_value("Payment Entry", {"reference_no": name, "docstatus": 1})
        by_hand = frappe.copy_doc(transfer)
        by_hand.update({"reference_no": "BY-HAND-4922", "custom_sepa_batch": name, "references": []})
        by_hand.docstatus = 0  # copy_doc clears it everywhere except in a test
        by_hand.insert()
        by_hand.submit()
        line.reload()
        for entry in (booked, by_hand.name):
            line.append(
                "payment_entries",
                {"payment_document": "Payment Entry", "payment_entry": entry, "allocated_amount": 25},
            )
        line.save()
        line.reload()
        self.assertEqual((line.status, line.unallocated_amount), ("Reconciled", 0))
        self.assertEqual(self._invoice_state_4741(other), ("Paid", 0.0))
        self.assertEqual(by_hand.unallocated_amount, 25)
        self.assertFalse(self._found_4900(line, name), "finished, but still on the list")

        # Someone with an old page open matches it again.
        frappe.db.commit()
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False)
        self.assertIn("already", response["error"])
        self.assertEqual(len(self._entries_4922(paid, other)), 2)

    def test_a_partly_paid_invoice(self):
        paid, other, name = self._sent_4922("PartlyMeanwhile", "NotPartly")
        self._pay_4741(paid["invoice"].name, 10)
        line = self._line_4922(name)
        self.assertIn(paid["invoice"].name, self._refused_4922(name, line, paid, other))


class TestEveryResult4922(DepositBase4922):
    def test_an_invoice_that_does_not_pass_the_check(self):
        """No customer on the member; matched again once that is corrected."""
        bad, good, name = self._sent_4922("NoCustomer", "HasCustomer")
        customer = frappe.db.get_value("Member", bad["member"].name, "customer")
        frappe.db.set_value("Member", bad["member"].name, "customer", None)
        line = self._line_4922(name)
        told = self._refused_4922(name, line, bad, good)
        self.assertIn(bad["invoice"].name, told)
        self.assertIn("No customer", told)
        self.assertNotIn(good["invoice"].name, told)
        frappe.db.set_value("Member", bad["member"].name, "customer", customer)
        frappe.db.commit()
        self._assert_booked_once_4922(name, line, bad, good)

    def test_an_error_after_the_rows_were_booked(self):
        one, two, name = self._sent_4922("ErrorOne", "ErrorTwo")
        line = self._line_4922(name)
        # Mock justified: fault injection, there is no ordinary way to make this step fail.
        with patch.object(
            recon, "_save_bank_transaction_with_payment_entries", side_effect=ValueError("forced 4922")
        ):
            self.assertIn("forced 4922", self._refused_4922(name, line, one, two))
        self._assert_booked_once_4922(name, line, one, two)

    def test_an_error_after_the_bank_line_was_saved(self):
        """The bank line was saved in the transaction that is rolled back."""
        one, two, name = self._sent_4922("LateOne", "LateTwo")
        self._break_file_4900(name, "not XML")  # then a comment is written as the last step
        line = self._line_4922(name)
        with patch.object(recon, "not_checked_message", side_effect=ValueError("forced 4922")):
            told = self._refused_4922(name, line, one, two)
        self.assertIn("forced 4922", told)
        self.assertNotIn("UnReconcile", told)  # no invoice is the cause
        self._assert_booked_once_4922(name, line, one, two)

    def test_another_process_works_on_the_second_row(self):
        one, two, name = self._sent_4922("BusyOne", "BusyTwo")
        line = self._line_4922(name)
        with self._second_row_4922(ConcurrentOperationError("Operation in progress 4922")):
            told = self._refused_4922(name, line, one, two)
        self.assertIn("Operation in progress 4922", told)
        self.assertIn("again", told)
        self._assert_booked_once_4922(name, line, one, two)

    def test_a_result_that_is_not_known(self):
        chain, name = self._sent_4922("Unknown")
        line = self._line_4922(name)
        for answer in ({"type": "new_kind_4922"}, {}):
            with self.subTest(answer=answer), patch.object(
                recon, "reconcile_full_sepa_batch", return_value=answer
            ):
                self._refused_4922(name, line, chain)

    def test_a_batch_without_an_invoice_to_book(self):
        chain, name = self._sent_4922("AllLeftOut")
        row = self._row_4741(name, chain).name
        frappe.db.set_value(ROW_4900, row, {"status": "Failed", "result_code": ROW_NOT_IN_FILE_CODE})
        line = self._line_4922(name)
        self.assertIn("no invoice", self._refused_4922(name, line, chain))

    def test_a_mandate_that_ended_meanwhile(self):
        ended, active, name = self._sent_4922("Ended", "StillActive")
        frappe.db.set_value("SEPA Mandate", ended["mandate"].name, {"status": "Cancelled", "is_active": 0})
        line = self._line_4922(name)
        told = self._refused_4922(name, line, ended, active)
        self.assertIn(ended["invoice"].name, told)
        self.assertNotIn(active["invoice"].name, told)
        self.assertIn("mandate", told)
        self.assertIn("Mark as Processed", told)
        self.assertEqual(mark_invoices_as_paid(name), 2)  # the advice

    def test_the_reason_is_plain_text_without_a_complete_iban(self):
        one, two, name = self._sent_4922("PlainOne", "PlainTwo")
        line = self._line_4922(name)
        for iban in ("NL91ABNA0417164300", "NL91 ABNA 0417 1643 00", "DE89 3704 0044 0532 0130 00"):
            error = frappe.ValidationError(f"<strong>Account</strong> {iban} is refused")
            with self.subTest(iban=iban), self._second_row_4922(error):
                before = frappe.db.count("Error Log")
                response = self._process_deposit_4900(name, line)
                self.assertIn("Account", response["error"])
                self.assertIn(iban[-4:].replace(" ", "")[-2:], response["error"])
                self.assertIn("is refused", response["error"])
                self.assertNotIn("<strong>", response["error"])
                self.assertNotIn(iban, json.dumps(response, default=str))
                logged = frappe.get_all(
                    "Error Log", pluck="error", limit=frappe.db.count("Error Log") - before or 1
                )
                self.assertFalse([text for text in logged if iban in text])

    def test_control_a_lock_error_or_timeout_at_the_second_row(self):
        """It is not an answer: the request fails, and its transaction is rolled back."""
        for code in (1213, 1205):
            with self.subTest(code=code):
                one, two, name = self._sent_4922(f"LockOne{code}", f"LockTwo{code}")
                line = self._line_4922(name)
                before = self._snapshot_4922(line, name, one, two)
                with driver_fault(
                    code, match="INSERT INTO `tabPayment Entry`", skip=1, rollback_sql="ROLLBACK"
                ) as fired:
                    with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                        self._process_deposit_4900(name, line)
                self.assertTrue(fired, "the fault never fired")
                frappe.db.rollback()  # as the request does
                self.assertEqual(self._snapshot_4922(line, name, one, two), before)
                self.assertTrue(self._found_4900(line, name))
                self._assert_booked_once_4922(name, line, one, two)


class TestTwoStaff4922(DepositBase4922):
    def test_a_deposit_that_is_booked_is_not_booked_for_another_batch(self):
        """An old page still offers the deposit for the second batch, which has the same total."""
        first, name = self._sent_4922("FirstBatch")
        second, other = self._sent_4922("SecondBatch")
        line = self._line_4922(name)
        self._assert_booked_once_4922(name, line, first)
        response = self._process_deposit_4900(other, line)
        self.assertIs(response["success"], False, response)
        for text in ("Nothing was booked", "already", line.name):
            self.assertIn(text, response["error"])
        self.assertEqual(self._entries_4922(second), [])
        self.assertEqual(line.custom_sepa_batch, name)

    def test_a_deposit_that_staff_finished_by_hand(self):
        """Linked to a payment in the form, or booked with chosen rows that are more than the deposit."""
        one, two, name = self._sent_4922("HandOne", "HandTwo")
        third, other = self._sent_4922("HandThird")
        linked = self._line_4922(other)
        payment = self._pay_4741(one["invoice"].name, 25).name
        linked.append(
            "payment_entries",
            {"payment_document": "Payment Entry", "payment_entry": payment, "allocated_amount": 25},
        )
        linked.save()
        self.assertFalse(linked.custom_processing_status)

        chosen = self._line_4922(other)
        items = [{"reconcile": True, "member": two["member"].name, "invoice": two["invoice"].name, "amount": 25}]
        response = recon.manual_sepa_reconciliation(chosen.name, json.dumps(items))
        self.assertIs(response["success"], True, response)
        # Shortcut: the state of a deposit whose chosen rows are more than its amount (#3713).
        frappe.db.delete("Bank Transaction Payments", {"parent": chosen.name})
        frappe.db.commit()

        for line in (linked, chosen):
            response = self._process_deposit_4900(other, line)
            self.assertIs(response["success"], False, response)
            self.assertIn("already linked", response["error"])
        self.assertEqual(self._entries_4922(third), [])

    def test_the_same_deposit_twice(self):
        chain, name = self._sent_4922("Twice")
        line = self._line_4922(name)
        self._assert_booked_once_4922(name, line, chain)
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False, response)
        self.assertIn("already", response["error"])
        self.assertEqual(len(self._entries_4922(chain)), 1)
        self.assertEqual(line.custom_processing_status, "Fully Reconciled")

    def test_a_batch_with_a_payment_that_staff_booked_by_hand(self):
        """Such an entry names no bank line."""
        chain, other, name = self._sent_4922("ByHand", "NotByHand")
        self._book_by_hand_4900(name, chain)
        line = self._line_4922(name)
        entry = self._entries_4922(chain)[0]
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False, response)
        self.assertIn(entry, response["error"])
        self.assertEqual(self._entries_4922(other), [])

    def test_the_bank_line_is_changed_by_a_colleague_meanwhile(self):
        chain, name = self._sent_4922("Changed")
        line = self._line_4922(name)
        check = recon.check_rows_against_file

        def colleague(*args):
            frappe.db.set_value("Bank Transaction", line.name, "description", f"SEPA {name} changed")
            return check(*args)

        # Mock justified: the real check runs; this only puts the colleague's change in between.
        with patch.object(recon, "check_rows_against_file", colleague):
            response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False, response)
        self.assertIn("again", response["error"])
        self.assertEqual(self._entries_4922(chain), [])
        self._assert_booked_once_4922(name, line, chain)

    def test_control_a_colleague_is_working_on_the_batch(self):
        chain, name = self._sent_4922("Colleague")
        line = self._line_4922(name)
        self.assertTrue(acquire_processing_lock("sepa_batch", name))
        try:
            response = self._process_deposit_4900(name, line)
        finally:
            release_processing_lock("sepa_batch", name)
        self.assertIs(response["success"], False)
        self._assert_booked_once_4922(name, line, chain)


class TestAmountsDiffer4922(DepositBase4922):
    def test_no_task_is_left_when_the_bank_line_cannot_be_saved(self):
        for difference in (-10, 10):
            with self.subTest(difference=difference):
                chain, name = self._sent_4922(f"Differs{abs(difference)}{difference > 0}")
                line = self._line_4922(name, 25 + difference)
                before = self._snapshot_4922(line, name, chain)
                self.expectErrorLog("Error processing SEPA transaction")
                with patch.object(
                    recon, "_save_bank_transaction_with_payment_entries", side_effect=ValueError("forced 4922")
                ):
                    response = self._process_deposit_4900(name, line)
                self.assertIs(response["success"], False)
                self.assertIn("forced 4922", response["error"])
                self.assertEqual(self._snapshot_4922(line, name, chain), before)


class TestAutomaticMatching4922(DepositBase4922):
    """The daily job. A deposit that it gives up on stays on the list of the page."""

    def _collected_4922(self, *first_names):
        (*chains, name) = self._sent_4922(*first_names)
        for chain in chains:
            frappe.db.set_value(ROW_4900, self._row_4741(name, chain).name, "status", "Successful")
        return (*chains, name)

    def _match_4922(self, name, line):
        frappe.clear_messages()
        match = {"type": "batch", "reference": name, "confidence": 1.0, "match_reason": "4922"}
        self.expectErrorLog("SEPA Batch Reconciliation")
        answer = PaymentReconciliationManager().create_reconciliation(line.as_dict(), match)
        line.reload()
        return answer

    def _fail_second_4922(self, error):
        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        real, invoices = payment_entry_service.create_payment_entry_from_invoice, []

        def create(**kwargs):
            invoices.append(kwargs["invoice_name"])
            if len(invoices) == 2:
                raise error
            return real(**kwargs)

        return patch.object(payment_entry_service, "create_payment_entry_from_invoice", create), invoices

    def test_a_row_that_fails_leaves_nothing_booked(self):
        for error in (frappe.ValidationError("forced 4922"), ValueError("forced 4922")):
            with self.subTest(error=type(error).__name__):
                prefix = type(error).__name__
                one, two, name = self._collected_4922(f"{prefix}One", f"{prefix}Two")
                line = self._line_4922(name)
                fault, invoices = self._fail_second_4922(error)
                with fault:
                    self.assertIs(self._match_4922(name, line), False)
                self.assertEqual(self._entries_4922(one, two), [])
                self.assertEqual(line.payment_entries, [])
                (comment,) = self._comments_4900(line)
                self.assertIn(invoices[1], comment)
                self.assertNotIn(invoices[0], comment)
                self.assertIn("forced 4922", comment)
                self.assertTrue(self._found_4900(line, name))
                # Staff match it on the page once the cause is gone.
                self._assert_booked_once_4922(name, line, one, two)

    def test_a_bank_line_that_cannot_be_saved_leaves_nothing_booked(self):
        chain, name = self._collected_4922("LineRefused")
        line = self._line_4922(name)
        real, failed = frappe.model.document.Document.save, []

        def save(doc, *args, **kwargs):
            if doc.doctype == "Bank Transaction" and not failed:
                failed.append(1)
                raise ValueError("forced 4922")
            return real(doc, *args, **kwargs)

        with patch.object(frappe.model.document.Document, "save", save):
            self.assertIs(self._match_4922(name, line), False)
        self.assertTrue(failed)
        self.assertEqual(self._entries_4922(chain), [])
        self._assert_booked_once_4922(name, line, chain)

    def test_an_invoice_that_already_has_a_payment_is_named(self):
        paid, other, name = self._collected_4922("AutoPaid", "AutoOther")
        self._pay_4741(paid["invoice"].name, 25)
        line = self._line_4922(name)
        self.assertIs(self._match_4922(name, line), False)
        self.assertEqual(len(self._entries_4922(other)), 1)
        self.assertEqual(line.unallocated_amount, 25)
        told = " ".join(self._comments_4900(line))
        self.assertIn(paid["invoice"].name, told)
        self.assertNotIn(other["invoice"].name, told)

    def test_control_everything_is_booked(self):
        one, two, name = self._collected_4922("AutoOne", "AutoTwo")
        line = self._line_4922(name)
        self.assertIs(self._match_4922(name, line), True)
        self.assertEqual((line.custom_processing_status, line.unallocated_amount), ("Fully Reconciled", 0))
        self.assertEqual(len(self._entries_4922(one, two)), 2)

        # The page still offers it, because the job does not write the batch on the line.
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False, response)
        self.assertIn("already", response["error"])
        self.assertEqual(line.custom_processing_status, "Fully Reconciled")
        self.assertEqual(len(self._entries_4922(one, two)), 2)


class TestChosenRows4922(DepositBase4922):
    """The API in which staff choose the rows. No page calls it."""

    def _choose_4922(self, line, *chosen):
        items = [
            {"reconcile": reconcile, "member": c["member"].name, "invoice": c["invoice"].name, "amount": 25}
            for c, reconcile in chosen
        ]
        self.expectErrorLog("Error in manual SEPA reconciliation")
        response = recon.manual_sepa_reconciliation(line.name, json.dumps(items))
        line.reload()
        return response

    def test_nothing_chosen(self):
        chain, name = self._sent_4922("NotChosen")
        line = self._line_4922(name)
        before = self._snapshot_4922(line, name, chain)
        response = self._choose_4922(line, (chain, False))
        self.assertIs(response["success"], False, response)
        self.assertIn("Nothing was booked", response["error"])
        self.assertEqual(self._snapshot_4922(line, name, chain), before)

    def test_the_invoice_that_stopped_it_is_named(self):
        good, paid, name = self._sent_4922("ChosenGood", "ChosenPaid")
        self._pay_4741(paid["invoice"].name, 25)
        line = self._line_4922(name)
        before = self._snapshot_4922(line, name, good, paid)
        response = self._choose_4922(line, (good, True), (paid, True))
        self.assertIs(response["success"], False)
        self.assertIn(paid["invoice"].name, response["error"])
        self.assertNotIn(good["invoice"].name, response["error"])
        self.assertEqual(self._snapshot_4922(line, name, good, paid), before)

    def test_the_reason_has_no_complete_iban_and_names_the_invoice(self):
        chain, name = self._sent_4922("ChosenIban")
        line = self._line_4922(name)
        error = frappe.ValidationError("<b>NL91 ABNA 0417 1643 00</b> is refused")
        with patch.object(recon, "insert_and_submit_atomically", side_effect=error):
            response = self._choose_4922(line, (chain, True))
        self.assertIn(chain["invoice"].name, response["error"])
        self.assertIn("4300 is refused", response["error"])
        self.assertNotIn("ABNA", response["error"])
