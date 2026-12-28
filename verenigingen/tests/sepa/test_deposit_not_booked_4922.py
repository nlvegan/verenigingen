"""A bank deposit that was not booked for its direct debit batch is not called processed (#4922).

The answer says which invoice stopped it and what to do, nothing half is stored, and the deposit stays on the
list of the page, so that it can be matched again after the correction. Bank lines are submitted, as the
importers do.
"""

import json
import threading
from collections import UserDict
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import flt, today
from rq.timeouts import JobTimeoutException

from verenigingen.api import sepa_duplicate_prevention as prevention
from verenigingen.api.sepa_duplicate_prevention import (
    ConcurrentOperationError,
    acquire_processing_lock,
    release_processing_lock,
)
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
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
    stored_allocations,
)
from verenigingen.verenigingen_payments.utils.bank_transaction_status import pool_filters
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE

BOOK_ROW_4922 = "_create_payment_entry_atomic"
IBANS_4922 = ("NL91ABNA0417164300", "NL91 ABNA 0417 1643 00", "DE89 3704 0044 0532 0130 00")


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

    @staticmethod
    def _create_stored_state_4922():
        """What the test made so far, as an earlier request leaves it: stored.

        Needed, because the code under test rolls its transaction back and would take the fixture with it.
        ``_release_committed_batches`` deletes it again.
        """
        frappe.db.commit()

    def _line_4922(self, name, amount=None):
        line = self._deposit_4900(name, amount)
        line.submit()
        self._create_stored_state_4922()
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

    def _cancel_4922(self, *entries):
        """Staff cancel these Payment Entries, in the form."""
        for entry in entries:
            frappe.get_doc("Payment Entry", entry).cancel()
        self._create_stored_state_4922()

    def _reconciled_tab_4922(self):
        """The deposits under "Reconciled" on the page."""
        response = recon.get_sepa_reconciliation_dashboard()
        return [row["name"] for row in (response.get("data") or response)["linked_transactions"]]

    def _second_row_4922(self, error):
        """The first row is booked for real, the second one fails with ``error``."""
        real, calls = getattr(recon, BOOK_ROW_4922), []

        def book(*args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise error
            return real(*args, **kwargs)

        return patch.object(recon, BOOK_ROW_4922, book)

    def _collected_4922(self, *first_names):
        """As ``_sent_4922``, and the rows are Successful: only then does the daily job book them."""
        (*chains, name) = self._sent_4922(*first_names)
        for chain in chains:
            frappe.db.set_value(ROW_4900, self._row_4741(name, chain).name, "status", "Successful")
        return (*chains, name)

    def _match_4922(self, name, line):
        """The daily job matches the deposit with the batch."""
        frappe.clear_messages()
        self.expectErrorLog("SEPA Batch Reconciliation")
        answer = _daily_4922(line.name, name)
        line.reload()
        return answer

    @contextmanager
    def _new_error_logs_4922(self):
        """A list that gets the texts of the Error Log rows that were made in the block."""
        before, texts = set(frappe.get_all("Error Log", pluck="name")), []
        yield texts
        for row in frappe.get_all("Error Log", {"name": ["not in", before]}, ["method", "error"]):
            texts.append(f"{row.method} {row.error}")


def _daily_4922(line_name, batch_name, match_type="batch"):
    match = {"type": match_type, "reference": batch_name, "confidence": 1.0, "match_reason": "4922"}
    line = frappe.get_doc("Bank Transaction", line_name)
    return PaymentReconciliationManager().create_reconciliation(line.as_dict(), match)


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
        self._create_stored_state_4922()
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
        self._create_stored_state_4922()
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
        self._create_stored_state_4922()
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
        """Also in the messages that Frappe itself shows, and in the Error Log."""
        one, two, name = self._sent_4922("PlainOne", "PlainTwo")
        line = self._line_4922(name)
        real = getattr(recon, BOOK_ROW_4922)
        for iban in IBANS_4922:
            calls = []

            def book(*args, iban=iban, calls=calls, **kwargs):
                calls.append(1)
                if len(calls) == 2:
                    frappe.throw(f"<strong>Account</strong> {iban} is refused")
                return real(*args, **kwargs)

            frappe.clear_messages()
            with self.subTest(iban=iban), patch.object(recon, BOOK_ROW_4922, book):
                with self._new_error_logs_4922() as logs:
                    response = self._process_deposit_4900(name, line)
                self.assertIn("Account", response["error"])
                self.assertIn(iban[-2:], response["error"])
                self.assertIn("is refused", response["error"])
                self.assertNotIn("<strong>", response["error"])
                popups = json.dumps(frappe.local.message_log)
                self.assertIn("is refused", popups)
                for text in (json.dumps(response, default=str), popups, *logs):
                    self.assertNotIn(iban, text)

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


class TestHalfBooking4922(DepositBase4922):
    """A deadlock takes everything back that was booked before it. Then nothing may be reported as booked."""

    # What the database must refuse once: a table that is written after the first invoice was booked.
    WRITES = (
        "UPDATE `tabSEPA Mandate Usage`",
        "INSERT INTO `tabAPI Audit Log`",
    )

    def _fault_after_first_4922(self, code, statement):
        """One lock error at ``statement``, once there is a Payment Entry in this transaction."""
        booked = []

        def later(text, args):
            if "INSERT INTO `tabPayment Entry`" in text:
                booked.append(1)
            return bool(booked) and text.strip().startswith(statement)

        return driver_fault(code, predicate=later, rollback_sql="ROLLBACK")

    def test_a_lock_error_in_what_is_written_along_with_the_payment(self):
        one, two, name = self._sent_4922("AlongOne", "AlongTwo")
        line = self._line_4922(name)
        before = self._snapshot_4922(line, name, one, two)
        for code in (1213, 1205):
            for statement in self.WRITES:
                with self.subTest(code=code, statement=statement):
                    with self._fault_after_first_4922(code, statement) as fired:
                        try:
                            response = self._process_deposit_4900(name, line)
                        except NON_RESUMABLE_DB_ERRORS:
                            response = {"success": False}
                    self.assertTrue(fired, "the fault never fired")
                    self.assertIs(response["success"], False, response)
                    frappe.db.rollback()  # as the request does
                    self.assertEqual(self._snapshot_4922(line, name, one, two), before)
        self._assert_booked_once_4922(name, line, one, two)

    def test_a_lock_error_just_after_the_batch_was_claimed(self):
        """The audit row is written after the lock on the batch was taken. The lock must not stay behind."""
        chain, name = self._sent_4922("Claimed")
        line = self._line_4922(name)

        def audit_of_the_claim(text, args):
            return "INSERT INTO `tabAPI Audit Log`" in text and "acquire_processing_lock" in str(args)

        with driver_fault(
            1213, predicate=audit_of_the_claim, rollback_sql="ROLLBACK"
        ) as fired, self.assertRaises(NON_RESUMABLE_DB_ERRORS):
            self._process_deposit_4900(name, line)
        self.assertTrue(fired, "the fault never fired")
        frappe.db.rollback()
        self._assert_booked_once_4922(name, line, chain)

        # A colleague who has the lock keeps it.
        other, name = self._sent_4922("ClaimedElsewhere")
        self.assertTrue(acquire_processing_lock("sepa_batch", name))
        self.addCleanup(release_processing_lock, "sepa_batch", name)
        with driver_fault(1213, match="INSERT INTO `tabAPI Audit Log`", rollback_sql="ROLLBACK") as fired:
            with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                acquire_processing_lock("sepa_batch", name)
        self.assertTrue(fired, "the fault never fired")
        self.assertFalse(acquire_processing_lock("sepa_batch", name))

    def test_a_deadlock_that_is_swallowed_somewhere_else(self):
        """The last check reads from the database what is stored."""
        one, two, name = self._sent_4922("SwallowOne", "SwallowTwo")
        line = self._line_4922(name)
        real, calls = getattr(recon, BOOK_ROW_4922), []

        def book(*args, **kwargs):
            result = real(*args, **kwargs)
            if not calls:
                frappe.db.sql("ROLLBACK")  # what the server does; nobody noticed
            calls.append(1)
            return result

        with patch.object(recon, BOOK_ROW_4922, book):
            told = self._refused_4922(name, line, one, two)
        self.assertEqual(len(calls), 2)
        self.assertTrue(one["invoice"].name in told or two["invoice"].name in told, told)
        self._assert_booked_once_4922(name, line, one, two)

    def test_only_a_submitted_payment_counts_as_stored(self):
        chain, name = self._sent_4922("Counts")
        payment = frappe.copy_doc(self._pay_4741(chain["invoice"].name, 10))
        payment.docstatus = 0  # copy_doc clears it everywhere except in a test
        payment.insert()
        (submitted,) = self._entries_4922(chain)
        self.assertEqual(stored_allocations([payment.name]), {})
        self.assertEqual(stored_allocations([]), {})
        self.assertEqual(stored_allocations([submitted, payment.name]), {chain["invoice"].name: 10})

    def test_the_booked_invoices_are_not_more_than_the_deposit(self):
        one, two, name = self._sent_4922("MoreOne", "MoreTwo")
        frappe.db.set_value("Direct Debit Batch", name, "total_amount", 40)
        line = self._line_4922(name, 40)
        told = self._refused_4922(name, line, one, two)
        self.assertIn("50.0", told)
        self.assertIn("40.0", told)

    def test_the_daily_job_does_not_go_on_after_a_deadlock_that_was_swallowed(self):
        from verenigingen.verenigingen_payments.services.payment import payment_entry_service

        one, two, name = self._collected_4922("DailyLostOne", "DailyLostTwo")
        line = self._line_4922(name)
        real, calls = payment_entry_service.create_payment_entry_from_invoice, []

        def create(**kwargs):
            result = real(**kwargs)
            if not calls:
                frappe.db.sql("ROLLBACK")
            calls.append(1)
            return result

        with patch.object(payment_entry_service, "create_payment_entry_from_invoice", create):
            with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                self._match_4922(name, line)
        frappe.db.rollback()  # as the job does
        self.assertEqual(self._entries_4922(one, two), [])
        self.assertIs(self._match_4922(name, line), True)


class TwoSessionsBase4922(DepositBase4922):
    """Two bookings at the same moment, on two database connections.

    COMMIT is raw SQL on purpose, as in test_history_lock_before_read_4597: the sessions must see each
    other's rows, and the committed release of these classes deletes them.
    """

    WAIT = 60

    def _session_4922(self, key, line_name, batch_name, by_staff, body, out):
        frappe.init(site=self.site_4922)
        frappe.connect()
        frappe.flags.in_test = True
        try:
            frappe.db.sql("SELECT name FROM `tabSales Invoice` LIMIT 1")  # what this session sees from now on
            body(lambda: self._book_in_session_4922(line_name, batch_name, by_staff, out, key))
        except Exception as e:
            out[key] = e
        finally:
            frappe.db.sql("ROLLBACK")
            frappe.destroy()

    @staticmethod
    def _book_in_session_4922(line_name, batch_name, by_staff, out, key):
        if by_staff:
            answer = recon.process_sepa_transaction_conservative(line_name, batch_name)
            out[key] = answer["success"]
            out[f"{key} told"] = answer.get("error")
        else:
            out[key] = _daily_4922(line_name, batch_name)

    def _sessions_4922(self, name, lines, by_staff):
        """The first session has booked but not stored it yet when the second one starts."""
        self.site_4922 = frappe.local.site
        ready, booked, second_done, out = (threading.Event(), threading.Event(), threading.Event(), {})
        real = recon._save_bank_transaction_with_payment_entries

        def hold():
            booked.set()
            second_done.wait(3)  # it waits for a lock, or it is ready much sooner

        def save_then_hold(bank_transaction, entries):
            real(bank_transaction, entries)
            if bank_transaction.name == lines[0].name:
                hold()

        def first(book):
            ready.wait(self.WAIT)
            book()
            if not by_staff[0]:
                hold()
            frappe.db.sql("COMMIT")

        def second(book):
            ready.set()
            booked.wait(self.WAIT)
            try:
                book()
                frappe.db.sql("COMMIT")
            finally:
                second_done.set()

        with patch.object(recon, "_save_bank_transaction_with_payment_entries", save_then_hold):
            threads = [
                threading.Thread(
                    target=self._session_4922,
                    args=(key, line.name, name, staff, body, out),
                )
                for key, line, staff, body in zip(("first", "second"), lines, by_staff, (first, second))
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(self.WAIT * 2)
        frappe.db.rollback()  # to see what the sessions stored
        self.assertIs(out.get("first"), True, out)
        # Refused by us, or by a MariaDB that does not let a session build on what it no longer sees (1020)
        if not isinstance(out["second"], NON_RESUMABLE_DB_ERRORS):
            self.assertIs(out["second"], False, out)
        return out


class TestTwoDepositsAtOnce4922(TwoSessionsBase4922):
    """Two deposits for one batch."""

    def _race_4922(self, first_by_staff):
        kind = "Staff" if first_by_staff else "Daily"
        one, two, name = self._collected_4922(f"{kind}RaceOne", f"{kind}RaceTwo")
        lines = [self._line_4922(name) for _ in range(2)]
        out = self._sessions_4922(name, lines, (first_by_staff, not first_by_staff))
        for chain in (one, two):
            self.assertEqual(len(self._entries_4922(chain)), 1, out)
        lines[1].reload()
        self.assertEqual(lines[1].payment_entries, [])
        if out["second"] is False:
            self.assertNotEqual(lines[1].custom_processing_status, "Reconciliation Failed")
        return out

    def test_staff_first_and_then_the_daily_job(self):
        self.expectErrorLog("SEPA Batch Reconciliation")
        self._race_4922(first_by_staff=True)

    def test_the_daily_job_first_and_then_staff(self):
        self.expectErrorLog("SEPA Batch Reconciliation")
        out = self._race_4922(first_by_staff=False)
        if "second told" in out:
            self.assertIn("Nothing was booked", out["second told"])
            self.assertIn("again", out["second told"])


class _MemoryOfAProcess4922(UserDict):
    """Each session has its own copy, as each web process has."""

    def __init__(self, start):
        self.own, self.start = threading.local(), dict(start)

    @property
    def data(self):
        return self.own.__dict__.setdefault("data", dict(self.start))


class TestCancelledAfterwards4922(TwoSessionsBase4922):
    """Staff cancel the payments of a deposit that was booked on the page, and match it again."""

    def test_booked_and_cancelled_twice_and_booked_again(self):
        one, two, name = self._sent_4922("AgainOne", "AgainTwo")
        line = self._line_4922(name)
        used = set()
        for _ in range(3):
            self.assertTrue(self._found_4900(line, name))
            self.assertNotIn(line.name, self._reconciled_tab_4922())
            self._assert_booked_once_4922(name, line, one, two)
            self.assertFalse(self._found_4900(line, name))
            self.assertIn(line.name, self._reconciled_tab_4922())
            entries = self._entries_4922(one, two)
            self.assertFalse(used & set(entries))
            used.update(entries)
            self._cancel_4922(*entries)
        self.assertEqual(len(used), 6)

    def test_only_a_part_was_cancelled(self):
        one, two, name = self._sent_4922("PartOne", "PartTwo")
        line = self._line_4922(name)
        self._assert_booked_once_4922(name, line, one, two)
        (first,), (second,) = self._entries_4922(one), self._entries_4922(two)
        self._cancel_4922(first)
        self.assertFalse(self._found_4900(line, name))
        self.assertIn(line.name, self._reconciled_tab_4922())
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False, response)
        self.assertIn(f"already booked, with {second}.", response["error"])
        self.assertEqual(self._entries_4922(one, two), [second])

        self._cancel_4922(second)
        self.assertTrue(self._found_4900(line, name))
        self._assert_booked_once_4922(name, line, one, two)

    def test_cancelled_and_then_finished_in_another_way(self):
        """By hand with another payment, or a payment is left that has no link to the deposit (#3713)."""
        one, two, name = self._sent_4922("OtherWayOne", "OtherWayTwo")
        line = self._line_4922(name)
        self._assert_booked_once_4922(name, line, one, two)
        (first,), (second,) = self._entries_4922(one), self._entries_4922(two)
        self._cancel_4922(first)
        frappe.db.delete("Bank Transaction Payments", {"parent": line.name})  # shortcut
        self._create_stored_state_4922()
        self.assertFalse(self._found_4900(line, name))

        self._cancel_4922(second)
        self.assertTrue(self._found_4900(line, name))
        payment = self._pay_4741(one["invoice"].name, 25).name
        line.reload()
        line.append(
            "payment_entries",
            {"payment_document": "Payment Entry", "payment_entry": payment, "allocated_amount": 25},
        )
        line.save()
        self._create_stored_state_4922()
        self.assertFalse(self._found_4900(line, name))
        self.assertIn(line.name, self._reconciled_tab_4922())

    def test_the_daily_job_does_not_book_what_staff_cancelled(self):
        one, two, name = self._collected_4922("JobOne", "JobTwo")
        line = self._line_4922(name)
        self._assert_booked_once_4922(name, line, one, two)
        self._cancel_4922(*self._entries_4922(one, two))
        self.assertNotIn(line.name, frappe.get_all("Bank Transaction", pool_filters(), pluck="name"))
        self._assert_booked_once_4922(name, line, one, two)
        self.assertIs(self._match_4922(name, line), False)
        self.assertEqual(len(self._entries_4922(one, two)), 2)

    def test_matched_again_twice_at_the_same_moment(self):
        """Two web processes, or a web process and the daily job.

        Mock justified: the lock on the batch is taken away, as when it expired: only the database is left.
        """
        for by_staff in ((True, True), (True, False), (False, True)):
            with self.subTest(by_staff=by_staff):
                self.expectErrorLog("SEPA Batch Reconciliation")
                key = "".join("S" if staff else "D" for staff in by_staff)
                one, two, name = self._collected_4922(f"{key}One", f"{key}Two")
                line = self._line_4922(name)
                self._assert_booked_once_4922(name, line, one, two)
                self._cancel_4922(*self._entries_4922(one, two))
                memory = _MemoryOfAProcess4922(prevention._operation_cache)
                with patch.object(prevention, "_operation_cache", memory), patch.object(
                    recon, "acquire_processing_lock", return_value=True
                ):
                    out = self._sessions_4922(name, [line, line], by_staff)
                for chain in (one, two):
                    self.assertEqual(len(self._entries_4922(chain)), 1, out)
                line.reload()
                self.assertEqual(len(line.payment_entries), 2)
                self.assertEqual(line.custom_processing_status, "Fully Reconciled")

    def test_a_remembered_payment_counts_only_while_it_is_submitted(self):
        """The memory still stops a second payment for the same deposit, batch and invoice."""
        chain, name = self._sent_4922("Remembered")
        line = self._line_4922(name)
        self._assert_booked_once_4922(name, line, chain)
        (entry,) = self._entries_4922(chain)
        key = prevention.generate_idempotency_key(line.name, name, f"payment_{chain['invoice'].name}")

        def again():
            return prevention.execute_idempotent_operation(
                key, lambda: {"payment_entry": "new"}, still_counts=prevention._payment_is_submitted
            )["payment_entry"]

        self.assertEqual(again(), entry)
        self._cancel_4922(entry)
        self.assertEqual(again(), "new")


    def test_a_payment_that_is_cancelled_in_another_session(self):
        """What this session read before does not count: the payment is read as it is stored now."""
        self.site_4922, out = frappe.local.site, {}
        chain, name = self._sent_4922("OtherSession")
        line = self._line_4922(name)
        self._assert_booked_once_4922(name, line, chain)
        (entry,) = self._entries_4922(chain)
        started, cancelled = threading.Event(), threading.Event()

        def body(_book):
            started.set()
            cancelled.wait(self.WAIT)
            out["counts"] = prevention._payment_is_submitted({"payment_entry": entry})

        thread = threading.Thread(target=self._session_4922, args=("error", line.name, name, True, body, out))
        thread.start()
        started.wait(self.WAIT)
        self._cancel_4922(entry)
        cancelled.set()
        thread.join(self.WAIT)
        if "error" in out:  # a MariaDB that refuses to build on what is no longer stored (1020)
            self.assertIsInstance(out["error"], NON_RESUMABLE_DB_ERRORS)
        else:
            self.assertIs(out["counts"], False)


class TestTwoStaff4922(DepositBase4922):
    def test_a_deposit_that_is_booked_is_not_booked_for_another_batch(self):
        """An old page still offers the deposit for the second batch, which has the same total."""
        first, name = self._sent_4922("FirstBatch")
        second, other = self._sent_4922("SecondBatch")
        line = self._line_4922(name)
        self._assert_booked_once_4922(name, line, first)
        response = self._process_deposit_4900(other, line)
        self.assertIs(response["success"], False, response)
        for text in ("Nothing was booked", "already", line.name, self._entries_4922(first)[0]):
            self.assertIn(text, response["error"])
        self.assertIn("nothing left to do", response["error"])
        self.assertIn("cancel", response["error"])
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
        self._create_stored_state_4922()

        for line, entry in ((linked, payment), (chosen, self._entries_4922(two)[0])):
            response = self._process_deposit_4900(other, line)
            self.assertIs(response["success"], False, response)
            self.assertIn("already booked", response["error"])
            self.assertIn(entry, response["error"])
        self.assertEqual(self._entries_4922(third), [])

    def _older_payment_4922(self, key, **changes):
        """(chain, batch, deposit, payment): the payment names the deposit, and is older than it.

        Shortcut: the name is written afterwards. In real life a deposit was deleted by force, and the next
        one got its name.
        """
        paid, _other = self._sent_4922(f"{key}Paid")
        payment = self._pay_4741(paid["invoice"].name, 25).name
        chain, name = self._sent_4922(f"{key}Open")
        line = self._line_4922(name)
        frappe.db.set_value(
            "Payment Entry",
            payment,
            {"custom_bank_transaction": line.name, **changes},
            update_modified=False,
        )
        self._create_stored_state_4922()
        return chain, name, line, payment

    def test_a_payment_that_is_older_than_the_deposit(self):
        chain, name, line, _payment = self._older_payment_4922("Older")
        self.assertTrue(self._found_4900(line, name))
        self._assert_booked_once_4922(name, line, chain)
        self.assertIn(line.name, self._reconciled_tab_4922())
        self._cancel_4922(*self._entries_4922(chain))
        self.assertTrue(self._found_4900(line, name))
        self._assert_booked_once_4922(name, line, chain)

    def test_an_older_payment_that_can_still_be_the_booking(self):
        """In doubt the deposit is refused: the clock can go back, and staff can write the name on a payment."""
        future = frappe.utils.add_to_date(None, hours=1)
        for key, changes, of_deposit in (
            ("Touched", {"modified": future}, {}),
            ("SameReference", {"reference_no": "SAME-4922"}, {"reference_number": "SAME-4922"}),
            ("NoReference", {}, {"reference_number": None}),
            ("Mollie", {"custom_mollie_payment_id": "tr_4922"}, {}),
        ):
            with self.subTest(key):
                chain, name, line, payment = self._older_payment_4922(key, **changes)
                if of_deposit:
                    frappe.db.set_value("Bank Transaction", line.name, of_deposit)
                    self._create_stored_state_4922()
                self.assertIn(f"already booked, with {payment}.", self._refused_4922(name, line, chain))

    def test_an_older_payment_that_was_cancelled_does_not_free_a_deposit(self):
        """It was never the booking of this deposit, so how that was booked is still not known."""
        chain, name, line, payment = self._older_payment_4922("OlderCancelled")
        modified = frappe.db.get_value("Payment Entry", payment, "modified")
        self._cancel_4922(payment)
        frappe.db.set_value("Payment Entry", payment, "modified", modified, update_modified=False)
        frappe.db.set_value("Bank Transaction", line.name, "custom_processing_status", "Fully Reconciled")
        self._create_stored_state_4922()
        self.assertIn("by hand", self._refused_4922(name, line, chain))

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
    def _differs_4922(self, difference):
        chain, name = self._sent_4922(f"Differs{abs(difference)}{difference > 0}")
        return chain, name, self._line_4922(name, 25 + difference)

    def _tasks_4922(self, name):
        return frappe.get_all("ToDo", {"reference_name": name, "status": "Open"}, ["name", "description"])

    def test_it_is_refused_and_staff_get_one_task(self):
        for difference in (-2, 2):
            with self.subTest(difference=difference):
                chain, name, line = self._differs_4922(difference)
                before = self._snapshot_4922(line, name, chain)
                for _click in range(2):
                    response = self._process_deposit_4900(name, line)
                    self.assertIs(response["success"], False, response)
                    (task,) = self._tasks_4922(name)
                    self.assertIn(line.name, task.description)
                    for text in ("Nothing was booked", name, "25", str(25 + difference), task.name):
                        self.assertIn(text, response["error"])
                after = self._snapshot_4922(line, name, chain)
                self.assertEqual({**after, "tasks": []}, before)
                self.assertTrue(self._found_4900(line, name))
                shown = recon.get_sepa_reconciliation_dashboard()
                shown = shown.get("data") or shown
                self.assertNotIn(line.name, [t["name"] for t in shown["linked_transactions"]])
                self.assertIn(task.name, [t["name"] for t in shown["pending_reviews"]])

    def test_each_deposit_has_its_own_task(self):
        chain, name, line = self._differs_4922(-2)
        other = self._line_4922(name, 24)
        self._process_deposit_4900(name, line)
        self._process_deposit_4900(name, other)
        self.assertEqual(len(self._tasks_4922(name)), 2)
        # Done is done: a later click is a new question.
        frappe.db.set_value("ToDo", {"reference_name": name}, "status", "Closed")
        self._process_deposit_4900(name, line)
        self.assertEqual(len(self._tasks_4922(name)), 1)

    def test_a_colleague_with_the_same_role_can_open_the_task(self):
        def user(role):
            email = f"task4922-{frappe.generate_hash(length=6)}@example.com"
            self.create_test_user(email, roles=[role])
            grant_matching_role_profiles(email, [role])
            return email

        first, colleague, other = (user(f"Verenigingen {r}") for r in ("Treasurer", "Treasurer", "Auditor"))
        _chain, name, line = self._differs_4922(-2)
        self.addCleanup(frappe.set_user, "Administrator")
        frappe.set_user(first)
        self._process_deposit_4900(name, line)
        frappe.set_user("Administrator")
        (task,) = self._tasks_4922(name)
        task = frappe.get_doc("ToDo", task.name)
        for ptype in ("read", "write"):
            self.assertTrue(task.has_permission(ptype, user=colleague), ptype)
            self.assertFalse(task.has_permission(ptype, user=other), ptype)


class TestAutomaticMatching4922(DepositBase4922):
    """The daily job. A deposit that it gives up on stays on the list of the page."""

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

    def test_a_lock_error_or_job_timeout_ends_the_job(self):
        """It is not a verdict on this deposit: the job ends, and the next run tries it again."""
        errors = (frappe.QueryDeadlockError("4922"), frappe.QueryTimeoutError("4922"), JobTimeoutException("4922"))
        for number, error in enumerate(errors):
            with self.subTest(error=type(error).__name__):
                one, two, name = self._collected_4922(f"Ends{number}One", f"Ends{number}Two")
                line = self._line_4922(name)
                before = self._snapshot_4922(line, name, one, two)
                fault, _invoices = self._fail_second_4922(error)
                with fault, self.assertRaises(type(error)):
                    self._match_4922(name, line)
                frappe.db.rollback()  # as the job does
                self.assertEqual(self._snapshot_4922(line, name, one, two), before)
                self.assertEqual(self._comments_4900(line), [])

    def test_a_job_timeout_in_the_other_steps_ends_the_job(self):
        """Mock justified: a timeout can come at any moment; these are the steps with their own handler."""
        wrapped = frappe.ValidationError("a client that raises its own error on a timeout")
        wrapped.__cause__ = JobTimeoutException("4922")
        steps = (
            ("_hold_batch_with_pending_rows", JobTimeoutException("4922")),
            ("_hold_batch_with_pending_rows", wrapped),
            ("_allocate_submitted_payment_entries", JobTimeoutException("4922")),
            ("_is_mollie_payment_line", JobTimeoutException("4922")),
        )
        for number, (step, error) in enumerate(steps):
            with self.subTest(step=step, error=type(error).__name__):
                _chain, name = self._collected_4922(f"Step{number}")
                line = self._line_4922(name)
                match_type = "invoice" if step == "_is_mollie_payment_line" else "batch"
                with patch.object(
                    PaymentReconciliationManager, step, side_effect=error
                ), self.assertRaises(type(error)):
                    _daily_4922(line.name, name, match_type)
                frappe.db.rollback()
                self.assertEqual(self._comments_4900(line), [])

    def test_a_comment_or_the_error_log_has_no_complete_iban(self):
        kinds = (frappe.ValidationError, ValueError, ValueError)
        steps = ("create_payment_entries_from_batch", "create_payment_entries_from_batch", "_is_mollie_payment_line")
        for number, (iban, kind, step) in enumerate(zip(IBANS_4922, kinds, steps, strict=True)):
            with self.subTest(iban=iban, kind=kind.__name__, step=step):
                self.expectErrorLog("Payment Reconciliation")
                _chain, name = self._collected_4922(f"Log{number}")
                line = self._line_4922(name)
                match_type = "invoice" if step == "_is_mollie_payment_line" else "batch"
                with self._new_error_logs_4922() as logs, patch.object(
                    PaymentReconciliationManager, step, side_effect=kind(f"{iban} is refused")
                ):
                    self.assertIs(_daily_4922(line.name, name, match_type), False)
                (comment,) = self._comments_4900(line)
                (log,) = [text for text in logs if "is refused" in text]
                self.assertIn("Traceback", log)
                for text in (comment, log):
                    self.assertIn(f"{iban[-2:]} is refused", text)
                    self.assertNotIn(iban, text)

    def test_a_payment_of_the_daily_job_that_staff_cancelled(self):
        """The deposit is free again, although its status still says Fully Reconciled."""
        one, two, name = self._collected_4922("FreeOne", "FreeTwo")
        line = self._line_4922(name)
        self.assertIs(self._match_4922(name, line), True)
        entries = self._entries_4922(one, two)
        response = self._process_deposit_4900(name, line)
        for entry in entries:
            self.assertIn(entry, response["error"])

        frappe.get_doc("Payment Entry", entries[0]).cancel()
        self._create_stored_state_4922()
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False, response)
        self.assertNotIn(entries[0], response["error"])
        self.assertIn(entries[1], response["error"])

        frappe.get_doc("Payment Entry", entries[1]).cancel()
        self._create_stored_state_4922()
        line.reload()
        self.assertEqual(line.custom_processing_status, "Fully Reconciled")
        self._assert_booked_once_4922(name, line, one, two)

    def test_a_deposit_that_is_called_booked_without_any_payment(self):
        """What it was booked with is not known here, so the app does not book it again by itself."""
        chain, name = self._sent_4922("NoPayment")
        line = self._line_4922(name)
        frappe.db.set_value("Bank Transaction", line.name, "custom_processing_status", "Fully Reconciled")
        self._create_stored_state_4922()
        told = self._refused_4922(name, line, chain)
        self.assertIn("Fully Reconciled", told)
        self.assertIn("by hand", told)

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
