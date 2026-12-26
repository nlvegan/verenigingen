"""A bank deposit books the rows that the stored SEPA file asked for, and no others (#4939, #4919).

It does not matter whether their mandate is still valid today: the money is already in the bank. Without a
file that can be read, nothing is booked from a deposit, and staff read what they can do.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_deposit_not_booked_4922 import DepositBase4922
from verenigingen.tests.sepa.test_row_must_be_in_file_4900 import ROW_4900
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
)
from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
    PaymentReconciliationManager,
)
from verenigingen.verenigingen_payments.utils.bank_transaction_status import FAILED

MANDATE_4939 = "SEPA Mandate"


class FileDecidesBase4939(DepositBase4922):
    def _stop_mandate_4939(self, chain, how):
        """Shortcut: written past the form, which has its own rules for these steps."""
        name = chain["mandate"].name
        if how == "cancelled":
            changes = {"status": "Cancelled", "is_active": 0, "cancelled_date": today()}
        elif how == "ended":
            changes = {"status": "Expired", "is_active": 0, "expiry_date": add_days(today(), -1)}
        else:  # past its end date, but nothing changed its status yet
            changes = {"expiry_date": add_days(today(), -1)}
        frappe.db.set_value(MANDATE_4939, name, changes)
        self._create_stored_state_4922()

    def _sent_with_left_out_4939(self, reason="iban"):
        """(left out, in the file, batch), sent to the bank. The deposit is 25: only the second one."""
        bad, good, name = self._left_out_4900(reason)
        self._submit_4900(name)
        process_batch(name)
        return bad, good, name

    def _donations_4939(self):
        """(chain, batch): staff made an invoice with Source Donation, and collect it on a donation mandate."""
        chain = self._chain_4741("Donor")
        frappe.db.set_value(MANDATE_4939, chain["mandate"].name, {"status": "Cancelled", "is_active": 0})
        chain["mandate"] = self.factory.create_test_sepa_mandate(
            member=chain["member"].name, used_for_memberships=0, used_for_donations=1
        )
        chain["invoice"] = self._second_invoice_4741(chain, 25)
        donation = self.create_test_donation(donor_name=f"Donor {frappe.generate_hash(length=6)}")
        frappe.db.set_value(
            "Sales Invoice", chain["invoice"].name, "custom_source_donation", donation.name
        )
        name = self._another_batch_4741(chain, 25, submit=False).name
        self._generate_4741(name)
        self._submit_4900(name)
        process_batch(name)
        return chain, name

    def _collected_rows_4939(self, name, *chains):
        """Staff say that these rows were collected: only then does the daily job book them."""
        for chain in chains:
            frappe.db.set_value(ROW_4900, self._row_4741(name, chain).name, "status", "Successful")

    def _run_daily_job_4939(self, line):
        """The whole step of the daily job for one line: match it and book it."""
        fields = ["name", "date", "deposit", "withdrawal", "description", "reference_number", "bank_account"]
        (row,) = frappe.get_all("Bank Transaction", {"name": line.name}, fields)
        done = PaymentReconciliationManager().match_transaction(row)
        line.reload()
        return done

    def _line_as_bank_4939(self, name, amount=None, **changes):
        """The bank quotes the message id of the file."""
        line = self._line_4922(name, amount)
        message_id = frappe.db.get_value("Direct Debit Batch", name, "sepa_message_id")
        frappe.db.set_value(
            "Bank Transaction", line.name, {"description": f"SEPA {message_id}", **changes}
        )
        self._create_stored_state_4922()
        line.reload()
        return line

    def _assert_paid_4939(self, *chains):
        for chain in chains:
            self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
            self.assertEqual(len(self._entries_4922(chain)), 1)

    def _assert_open_4939(self, *chains):
        for chain in chains:
            self.assertEqual(self._invoice_state_4741(chain)[1], 25.0)
            self.assertEqual(self._entries_4922(chain), [])


class TestMandateStopped4939(FileDecidesBase4939):
    def test_the_page_books_it_with_a_warning(self):
        for how in ("cancelled", "ended", "past its end date"):
            with self.subTest(how):
                stopped, other, name = self._sent_4922("Stopped", "Valid")
                self._stop_mandate_4939(stopped, how)
                line = self._line_4922(name)
                response = self._process_deposit_4900(name, line)
                self.assertIs(response["success"], True, response)
                frappe.db.rollback()  # the comment is stored together with the booking
                self._assert_paid_4939(stopped, other)
                self.assertEqual(line.unallocated_amount, 0)
                (comment,) = self._comments_4900(line)
                for text in (response["warning"], comment):
                    self.assertIn(stopped["invoice"].name, text)
                    self.assertIn(stopped["mandate"].mandate_id, text)
                    self.assertNotIn(other["invoice"].name, text)

    def test_the_daily_job_books_it_with_a_warning(self):
        for how in ("cancelled", "ended"):
            with self.subTest(how):
                stopped, other, name = self._collected_4922("StoppedJob", "ValidJob")
                self._stop_mandate_4939(stopped, how)
                line = self._line_as_bank_4939(name)
                self.assertIs(self._run_daily_job_4939(line), True)
                self._assert_paid_4939(stopped, other)
                (warning,) = [c for c in self._comments_4900(line) if stopped["mandate"].mandate_id in c]
                self.assertNotIn(other["mandate"].mandate_id, warning)

    def test_a_mandate_that_was_deleted(self):
        chain, name = self._sent_4922("NoMandate")
        frappe.db.delete(MANDATE_4939, {"name": chain["mandate"].name})
        line = self._line_4922(name)
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], True, response)
        self.assertIn(chain["mandate"].mandate_id, response["warning"])
        self._assert_paid_4939(chain)

    def test_control_no_warning_for_a_valid_mandate(self):
        chain, name = self._sent_4922("NoWarning")
        line = self._line_4922(name)
        response = self._process_deposit_4900(name, line)
        self.assertFalse(response.get("warning"), response)
        self.assertEqual(self._comments_4900(line), [])
        self._assert_paid_4939(chain)


class TestLeftOut4939(FileDecidesBase4939):
    def test_the_page_books_the_others(self):
        """Also when the member of the left-out row has no valid mandate any more, or the row lost its mark."""
        for case in ("only left out", "its mandate stopped", "its mark is gone"):
            with self.subTest(case):
                bad, good, name = self._sent_with_left_out_4939()
                if case == "its mandate stopped":
                    self._stop_mandate_4939(bad, "cancelled")
                elif case == "its mark is gone":
                    self._pending_again_4900(name, bad)
                line = self._line_4922(name, 25)
                self.assertTrue(self._found_4900(line, name))
                response = self._process_deposit_4900(name, line)
                self.assertIs(response["success"], True, response)
                self._assert_paid_4939(good)
                self._assert_open_4939(bad)
                if case == "its mark is gone":
                    # The rest of the work: the invoice is collected in a new batch.
                    self.assertEqual(mark_invoices_as_paid(name), 0)
                    self._assert_collected_in_a_new_batch_4900(bad)

    def test_the_daily_job_books_the_others(self):
        for status in ("Failed", "Pending", "Successful"):
            with self.subTest(status):
                bad, good, name = self._sent_with_left_out_4939()
                self._collected_rows_4939(name, good)
                frappe.db.set_value(ROW_4900, self._row_4741(name, bad).name, "status", status)
                line = self._line_as_bank_4939(name, 25)
                self.assertIs(self._run_daily_job_4939(line), True)
                self._assert_paid_4939(good)
                self._assert_open_4939(bad)

    def _row_added_after_the_file_4939(self):
        """(added, in the file, batch): the batch says 50, the file asks the bank for 25."""
        good, name = self._with_file_4900("InTheFile")
        added = self._chain_4741("Added")
        self._add_row_4900(name, added)
        self._submit_4900(name)
        process_batch(name)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "total_amount"), 50, "premise")
        return added, good, name

    def test_the_total_is_that_of_the_file(self):
        added, good, name = self._row_added_after_the_file_4939()
        line = self._line_4922(name, 25)
        self.assertTrue(self._found_4900(line, name))
        self.assertIs(self._process_deposit_4900(name, line)["success"], True)
        self._assert_paid_4939(good)
        self._assert_open_4939(added)

    def test_a_deposit_of_the_total_of_the_batch(self):
        """The message names what the file does not ask for."""
        added, good, name = self._row_added_after_the_file_4939()
        line = self._line_4922(name, 50)
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], False, response)
        self.assertIn(added["invoice"].name, response["error"])
        self.assertNotIn(good["invoice"].name, response["error"])
        self._assert_open_4939(added, good)

    def test_the_daily_job_uses_the_total_of_the_file(self):
        added, good, name = self._row_added_after_the_file_4939()
        self._collected_rows_4939(name, good)
        self.assertFalse(self._run_daily_job_4939(self._line_as_bank_4939(name, 50)))
        self._assert_open_4939(added, good)
        self.assertIs(self._run_daily_job_4939(self._line_as_bank_4939(name, 25)), True)
        self._assert_paid_4939(good)
        self._assert_open_4939(added)

    def test_the_daily_job_when_only_the_total_of_the_batch_differs(self):
        """No row was left out, but the deposit is still not what the file asked for."""
        one, two, name = self._collected_4922("OtherTotalOne", "OtherTotalTwo")
        frappe.db.set_value("Direct Debit Batch", name, "total_amount", 60)
        line = self._line_as_bank_4939(name, 60)
        for _ in range(2):
            self.assertIs(self._run_daily_job_4939(line), False)
            self._assert_open_4939(one, two)
            (comment,) = self._comments_4900(line)
            self.assertIn("asks the bank for 50.0", comment)
            self.assertNotIn("these invoices", comment)
            self.assertNotEqual(line.custom_processing_status, FAILED)
        self.assertIs(self._run_daily_job_4939(self._line_as_bank_4939(name, 50)), True)
        self._assert_paid_4939(one, two)


class TestMatchedByAmount4939(FileDecidesBase4939):
    """#4919: the deposit has the amount of one row, and a reference."""

    def _match_4939(self, line, reference):
        frappe.db.set_value("Bank Transaction", line.name, "reference_number", reference)
        line.reload()
        return PaymentReconciliationManager().match_by_amount_and_reference(line.as_dict())

    def _left_out_with_status_4939(self):
        bad, good, name = self._sent_with_left_out_4939()
        frappe.db.set_value(ROW_4900, self._row_4741(name, bad).name, "status", "Submitted")
        return bad, good, name

    def test_a_named_invoice_that_the_file_left_out(self):
        bad, good, name = self._left_out_with_status_4939()
        line = self._line_4922(name, 25)
        match = self._match_4939(line, bad["invoice"].name)
        self.assertEqual((match["type"], match["reference"]), ("invoice", bad["invoice"].name))
        self.assertFalse(match.get("batch"))
        self.assertNotIn(name, match["match_reason"])

        frappe.db.set_value("Bank Transaction", line.name, "description", "transfer")
        self._create_stored_state_4922()
        self.assertIs(self._run_daily_job_4939(line), True)
        self._assert_paid_4939(bad)
        self._assert_open_4939(good)

    def test_the_batch_is_named_and_only_the_other_row_counts(self):
        bad, good, name = self._left_out_with_status_4939()
        match = self._match_4939(self._line_4922(name, 25), name)
        self.assertEqual((match["type"], match["reference"]), ("invoice", good["invoice"].name))
        self.assertEqual(match["batch"], name)

    def test_a_batch_whose_file_cannot_be_read(self):
        chain, name = self._sent_4922("NoFileMatch")
        self._break_file_4900(name, "not XML")
        line = self._line_4922(name, 25)
        self.assertIsNone(self._match_4939(line, name))
        match = self._match_4939(line, chain["invoice"].name)
        self.assertEqual((match["reference"], match.get("batch")), (chain["invoice"].name, None))

    def test_control_a_row_in_the_file(self):
        chain, name = self._sent_4922("InFileMatch")
        match = self._match_4939(self._line_4922(name), chain["invoice"].name)
        self.assertEqual((match["reference"], match["batch"]), (chain["invoice"].name, name))
        self.assertEqual(match["confidence"], 0.95)


    def test_a_named_invoice_that_was_cancelled(self):
        bad, _good, name = self._left_out_with_status_4939()
        frappe.db.set_value("Sales Invoice", bad["invoice"].name, "docstatus", 2)
        self.assertIsNone(self._match_4939(self._line_4922(name, 25), bad["invoice"].name))

    def test_a_stopped_mandate_is_a_warning_here_too(self):
        chain, name = self._sent_4922("StoppedByAmount")
        self._stop_mandate_4939(chain, "cancelled")
        line = self._line_4922(name)
        frappe.db.set_value(
            "Bank Transaction",
            line.name,
            {"reference_number": chain["invoice"].name, "description": "direct debit"},
        )
        self._create_stored_state_4922()
        self.assertIs(self._run_daily_job_4939(line), True)
        self._assert_paid_4939(chain)
        self.assertTrue([c for c in self._comments_4900(line) if chain["mandate"].mandate_id in c])


class TestDonations4939(FileDecidesBase4939):
    """The app makes no invoices for donations, but staff can. The booking is on that invoice."""

    def test_the_page(self):
        chain, name = self._donations_4939()
        line = self._line_4922(name)
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], True, response)
        self.assertFalse(response.get("warning"))
        self._assert_paid_4939(chain)

    def test_the_daily_job(self):
        chain, name = self._donations_4939()
        self._collected_rows_4939(name, chain)
        self.assertIs(self._run_daily_job_4939(self._line_as_bank_4939(name)), True)
        self._assert_paid_4939(chain)


class TestNoFile4939(FileDecidesBase4939):
    HOW = ("no file on the batch", "not XML", "the file of another batch")

    def test_the_page_refuses_and_says_what_to_do(self):
        for how in self.HOW:
            with self.subTest(how):
                one, two, name = self._sent_4922("NoFileOne", "NoFileTwo")
                self._break_file_4900(name, how)
                line = self._line_4922(name)
                told = self._refused_4922(name, line, one, two)
                self.assertIn("could not be read", told)
                self.assertIn("Mark as Processed", told)

        # The advice, followed.
        self.assertEqual(mark_invoices_as_paid(name), 2)
        for entry in self._entries_4922(one, two):
            line.append(
                "payment_entries",
                {"payment_document": "Payment Entry", "payment_entry": entry, "allocated_amount": 25},
            )
        line.save()
        self.assertEqual(line.unallocated_amount, 0)
        self._assert_paid_4939(one, two)

    def test_the_daily_job_leaves_it_for_staff(self):
        """Told once, and not marked as failed: the file can come back."""
        one, two, name = self._collected_4922("NoFileJob", "NoFileJobTwo")
        content = self._file_4900(name).get_content()
        self._break_file_4900(name, "not XML")
        line = self._line_as_bank_4939(name)
        for _ in range(2):
            self.assertIs(self._run_daily_job_4939(line), False)
            self._assert_open_4939(one, two)
            (comment,) = self._comments_4900(line)
            self.assertIn("could not be read", comment)
            self.assertNotEqual(line.custom_processing_status, FAILED)

        self._write_4900(
            self._file_4900(name), content.decode() if isinstance(content, bytes) else content
        )
        self.assertIs(self._run_daily_job_4939(line), True)
        self._assert_paid_4939(one, two)

    def test_a_lock_error_while_the_file_is_read(self):
        chain, name = self._sent_4922("LockedFile")
        line = self._line_4922(name)
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code):
                with driver_fault(code, frames={"_file_of_batch"}) as fired:
                    with self.assertRaises(error):
                        self._process_deposit_4900(name, line)
                self.assertTrue(fired, "the fault never fired")
                frappe.db.rollback()
                self._assert_open_4939(chain)


class TestRowChanged4939(FileDecidesBase4939):
    """The row is not what the file asked for. Then it is not clear what the deposit paid."""

    def _change_4939(self, how, name, one, two):
        row = self._row_4741(name, one).name
        if how == "mandate":
            other = self.factory.create_test_sepa_mandate(
                member=one["member"].name, used_for_memberships=0, used_for_donations=1
            )
            frappe.db.set_value(ROW_4900, row, "mandate_reference", other.mandate_id)
        elif how == "amount":
            frappe.db.set_value(ROW_4900, row, "amount", 20)
        elif how == "member":
            frappe.db.set_value(ROW_4900, row, "member", two["member"].name)
        elif how == "member, and the mandate was deleted":
            frappe.db.set_value(ROW_4900, row, "member", two["member"].name)
            frappe.db.delete(MANDATE_4939, {"name": one["mandate"].name})
        elif how == "mandate of another member":
            frappe.db.set_value(MANDATE_4939, one["mandate"].name, "member", two["member"].name)
        elif how == "row is gone":
            frappe.db.delete(ROW_4900, {"name": row})
        elif how == "row is twice":
            copy = frappe.copy_doc(frappe.get_doc(ROW_4900, row))
            copy.db_insert()
        elif how == "wrong mark":
            frappe.db.set_value(ROW_4900, row, {"status": "Failed", "result_code": "NOT_IN_FILE"})

    def test_nothing_is_booked_and_the_invoice_is_named(self):
        for how in (
            "mandate",
            "amount",
            "member",
            "member, and the mandate was deleted",
            "mandate of another member",
            "row is gone",
            "row is twice",
            "wrong mark",
        ):
            for route in ("page", "daily job"):
                with self.subTest(how=how, route=route):
                    one, two, name = self._collected_4922("ChangedOne", "ChangedTwo")
                    self._change_4939(how, name, one, two)  # shortcut: past the form
                    line = self._line_as_bank_4939(name)
                    if route == "page":
                        response = self._process_deposit_4900(name, line)
                        self.assertIs(response["success"], False, response)
                        told = response["error"]
                    else:
                        self.assertIs(self._run_daily_job_4939(line), False)
                        told = " ".join(self._comments_4900(line))
                    self.assertIn(one["invoice"].name, told)
                    self.assertNotIn(two["invoice"].name, told)
                    self._assert_open_4939(one, two)

    def test_it_changes_just_before_the_booking(self):
        """The daily job asks again when it books."""
        one, two, name = self._collected_4922("LateChange", "NoChange")
        self._change_4939("amount", name, one, two)
        with self.assertRaisesRegex(frappe.ValidationError, one["invoice"].name):
            PaymentReconciliationManager().create_payment_entries_from_batch(self._line_4922(name), name)
        self._assert_open_4939(one, two)


class TestIdsFromTheFile4939(FileDecidesBase4939):
    """IDs from the file are shown as other staff texts."""

    ID = "NL91ABNA0417164300"

    def _replace_in_file_4939(self, name, old):
        content = self._file_4900(name).get_content()
        content = content.decode() if isinstance(content, bytes) else content
        self.assertIn(f">{old}<", content, "premise")
        self._write_4900(self._file_4900(name), content.replace(f">{old}<", f">{self.ID}<"))

    def _assert_shown_4939(self, name, line, booked):
        before = frappe.get_all("Error Log", pluck="name")
        response = self._process_deposit_4900(name, line)
        self.assertIs(response["success"], booked, response)
        logs = frappe.get_all("Error Log", {"name": ["not in", before]}, pluck="error")
        for text in (frappe.as_json(response), *self._comments_4900(line), *logs):
            self.assertNotIn(self.ID, text)
        return response

    def _daily_job_4939(self, name):
        line = self._line_as_bank_4939(name)
        done = self._run_daily_job_4939(line)
        comments = self._comments_4900(line)
        self.assertTrue(comments)
        self.assertNotIn(self.ID, " ".join(comments))
        return done

    def test_an_id_that_differs(self):
        for how in ("mandate", "invoice", "mandate on the row", "mandate of another member"):
            with self.subTest(how):
                chain, name = self._collected_4922("OtherId")
                mandate, row = chain["mandate"], self._row_4741(name, chain).name
                if how == "invoice":
                    self._replace_in_file_4939(name, f"INV-{chain['invoice'].name}")
                elif how != "mandate on the row":
                    self._replace_in_file_4939(name, mandate.mandate_id)
                if how.startswith("mandate o"):
                    frappe.db.set_value(ROW_4900, row, "mandate_reference", self.ID)
                if how == "mandate of another member":
                    other = self._chain_4741("OwnerOfId")["member"].name
                    changes = {"mandate_id": self.ID, "member": other}
                    frappe.db.set_value(MANDATE_4939, mandate.name, changes)
                self.assertIs(self._daily_job_4939(name), False)
                response = self._assert_shown_4939(name, self._line_4922(name), booked=False)
                self.assertIn("4300", response["error"])
                with self.assertRaises(frappe.ValidationError) as raised:
                    PaymentReconciliationManager().create_payment_entries_from_batch(
                        self._line_4922(name), name
                    )
                self.assertNotIn(self.ID, str(raised.exception))
                self._assert_open_4939(chain)

    def test_the_id_of_a_stopped_mandate(self):
        for route in ("page", "daily job"):
            with self.subTest(route):
                chain, name = self._collected_4922("StoppedId")
                self._replace_in_file_4939(name, chain["mandate"].mandate_id)
                row = self._row_4741(name, chain).name
                frappe.db.set_value(ROW_4900, row, "mandate_reference", self.ID)
                frappe.db.delete(MANDATE_4939, {"name": chain["mandate"].name})
                if route == "page":
                    response = self._assert_shown_4939(name, self._line_4922(name), booked=True)
                    self.assertIn("4300", response["warning"])
                else:
                    self.assertIs(self._daily_job_4939(name), True)
                self._assert_paid_4939(chain)
