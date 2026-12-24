"""A batch row needs a mandate for the kind of invoice on it (#4847).

The files are made by the real generator. A member can have one mandate for memberships and another one,
often of another account, for donations.
"""

from unittest.mock import patch

import frappe
from frappe.utils import today
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.verenigingen_payments.api.sepa_batch_ui import create_sepa_batch_validated
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
    process_batch,
)
from verenigingen.verenigingen_payments.utils import mandate_candidates
from verenigingen.verenigingen_payments.utils.payment_retry import execute_payment_retry
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id


class MandatePurposeBase4847(SecondDebitBase4741):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("SEPA Direct Debit Batch Error")

    def _with_donation_mandate_4847(self, chain, **marks):
        """The same chain, with the member's second mandate on the row: for donations only."""
        marks = {"used_for_memberships": 0, "used_for_donations": 1, **marks}
        return {**chain, "mandate": self.factory.create_test_sepa_mandate(member=chain["member"].name, **marks)}

    def _mark_mandate_4847(self, chain, memberships, donations=0, other=0):
        """Shortcut: written past the form, as an import or an old version could leave it."""
        frappe.db.set_value(
            "SEPA Mandate",
            chain["mandate"].name,
            {
                "used_for_memberships": memberships,
                "used_for_donations": donations,
                "used_for_other": other,
            },
        )

    def _draft_4847(self, chain):
        return self._another_batch_4741(chain, 25, submit=False)

    def _refused_4847(self, action, chain, *facts):
        """``action`` is refused. Staff read which invoice and mandate, what the mandate is for, what to do."""
        frappe.db.savepoint("refused_4847")
        with self.assertRaises(frappe.ValidationError) as refused:
            action()
        frappe.db.rollback(save_point="refused_4847")
        message = str(refused.exception)
        for fact in (chain["invoice"].name, chain["mandate"].mandate_id, *facts):
            self.assertIn(fact, message)
        return message

    def _donation_invoice_4847(self, chain):
        """The app makes no invoice for a donation; staff can, with the field Source Donation."""
        invoice = self._second_invoice_4741(chain, 25)
        self._link_donation_4847(invoice)
        return {**chain, "invoice": invoice}

    def _link_donation_4847(self, invoice):
        """Shortcut: the field is filled in before the submit."""
        donation = self.create_test_donation(donor_name=f"Donor {frappe.generate_hash(length=6)}")
        frappe.db.set_value("Sales Invoice", invoice.name, "custom_source_donation", donation.name)

    def _asked_4847(self, batch):
        """The invoices in the file that this batch made on submit."""
        batch.reload()
        content = frappe.get_doc("File", {"file_url": batch.sepa_file}).get_content()
        return content.decode() if isinstance(content, bytes) else content

    def _assert_collected_4847(self, chain):
        batch = self._draft_4847(chain)
        batch.submit()
        xml = self._asked_4847(batch)
        self.assertIn(chain["mandate"].mandate_id, xml)
        self.assertIn(build_end_to_end_id(chain["invoice"].name), xml)


class TestRowIsRefused4847(MandatePurposeBase4847):
    def test_a_donation_mandate_on_a_membership_invoice(self):
        chain = self._with_donation_mandate_4847(self._chain_4741("DonOnly"))
        message = self._refused_4847(lambda: self._draft_4847(chain), chain, "Row 1", "for donations")
        self.assertIn("this invoice is for memberships", message)
        self.assertIn("mark it as 'Used for Memberships'. Otherwise use the member's own active", message)
        self.assertIn("or remove the row", message)

    def test_a_mandate_for_memberships_or_for_both_is_collected(self):
        chain = self._chain_4741("MemOnly")
        self._assert_collected_4847(chain)
        chain = self._chain_4741("Both")
        self._mark_mandate_4847(chain, memberships=1, donations=1)
        self._assert_collected_4847(chain)

    def test_a_mandate_for_something_else_or_without_a_purpose(self):
        chain = self._chain_4741("OtherPurpose")
        self._mark_mandate_4847(chain, memberships=0, other=1)
        self._refused_4847(lambda: self._draft_4847(chain), chain, "for other collections")
        self._mark_mandate_4847(chain, memberships=0)
        self._refused_4847(lambda: self._draft_4847(chain), chain, "not marked for any purpose")

    def test_a_donation_invoice_needs_a_mandate_for_donations(self):
        chain = self._donation_invoice_4847(self._chain_4741("DonInvoice"))
        message = self._refused_4847(lambda: self._draft_4847(chain), chain, "for memberships")
        self.assertIn("this invoice is for donations", message)
        self.assertIn("'Used for Donations'", message)
        self._assert_collected_4847(self._with_donation_mandate_4847(chain))

    def test_dues_with_a_donation_on_one_invoice_are_dues(self):
        chain = self._chain_4741("DuesAndGift")
        self._link_donation_4847(chain["invoice"])
        gift = self._with_donation_mandate_4847(chain)
        self._refused_4847(lambda: self._draft_4847(gift), gift, "this invoice is for memberships")
        self._assert_collected_4847(chain)

    def test_dues_without_a_dues_schedule(self):
        """By the mark on the invoice, or by the word that the accounting of dues looks for (#4667)."""
        for field, value in (("is_membership_invoice", 1), ("remarks", "Contributie 2026")):
            with self.subTest(field=field):
                chain = self._with_donation_mandate_4847(self._chain_4741("NoSchedule"))
                chain["invoice"] = self._second_invoice_4741(chain, 25)
                frappe.db.set_value("Sales Invoice", chain["invoice"].name, field, value)
                self._refused_4847(lambda c=chain: self._draft_4847(c), chain, "for memberships")

    def test_an_invoice_of_an_unknown_kind_is_not_refused(self):
        for mandate in ("memberships", "donations"):
            with self.subTest(mandate=mandate):
                chain = self._chain_4741("UnknownKind")
                if mandate == "donations":
                    chain = self._with_donation_mandate_4847(chain)
                chain["invoice"] = self._second_invoice_4741(chain, 25)
                self._assert_collected_4847(chain)

    def test_a_row_that_a_save_adds_or_changes(self):
        good = self._chain_4741("Changed")
        gift = self._with_donation_mandate_4847(good)
        batch = self._draft_4847(good)

        def swap_the_mandate():
            doc = frappe.get_doc("Direct Debit Batch", batch.name)
            doc.invoices[0].update(
                {"mandate_reference": gift["mandate"].mandate_id, "iban": gift["mandate"].iban}
            )
            doc.save()

        self._refused_4847(swap_the_mandate, gift, "for donations")

        # A row that is added cannot be in the file that the draft already has.
        added = self._with_donation_mandate_4847(self._chain_4741("Added"))

        def add_a_row():
            doc = frappe.get_doc("Direct Debit Batch", batch.name)
            row = frappe.copy_doc(doc.invoices[0])
            row.update(
                {
                    "invoice": added["invoice"].name,
                    "member": added["member"].name,
                    "membership": added["membership"].name,
                    "mandate_reference": added["mandate"].mandate_id,
                    "iban": added["mandate"].iban,
                }
            )
            doc.append("invoices", row)
            doc.save()

        self._refused_4847(add_a_row, added, "Row 2")
        batch.generate_sepa_xml()
        self._refused_4847(add_a_row, added, "Row 2")

    def test_a_new_batch_cannot_say_that_it_has_a_file(self):
        chain = self._with_donation_mandate_4847(self._chain_4741("ClaimsFile"))
        good = self._draft_4847(self._chain_4741("ClaimsFileSource"))
        copy = frappe.copy_doc(good)
        copy.docstatus = 0
        copy.sepa_file_generated = 1
        copy.invoices[0].update(
            {
                "invoice": chain["invoice"].name,
                "member": chain["member"].name,
                "membership": chain["membership"].name,
                "mandate_reference": chain["mandate"].mandate_id,
                "iban": chain["mandate"].iban,
            }
        )
        self._refused_4847(copy.insert, chain, "for donations")

    def test_the_screen_that_makes_a_batch_gives_the_reason(self):
        """It takes the mandate for memberships, also for a donation invoice."""
        chain = self._donation_invoice_4847(self._chain_4741("Screen"))
        self.expectErrorLog("SEPA Batch Creation")
        result = create_sepa_batch_validated(**self._create_payload_4741(chain, 25))
        self.assertIs(result["success"], False)
        self.assertIn("this invoice is for donations", str(result["errors"]))
        self.assertIn(chain["invoice"].name, str(result["errors"]))


class TestExistingBatch4847(MandatePurposeBase4847):
    """Rows from before this check. Shortcut: the mandate loses its mark after the batch was made."""

    def _old_draft_4847(self, first_name):
        chain = self._chain_4741(first_name)
        batch = self._draft_4847(chain)
        self._mark_mandate_4847(chain, memberships=0, donations=1)
        return chain, frappe.get_doc("Direct Debit Batch", batch.name)

    def _old_sent_4847(self, first_name):
        """Submitted with its real file, and then sent."""
        chain = self._chain_4741(first_name)
        batch = self._draft_4847(chain)
        batch.submit()
        self._mark_mandate_4847(chain, memberships=0, donations=1)
        return chain, batch.name

    def test_a_draft_can_be_saved_and_is_refused_at_submit(self):
        chain, batch = self._old_draft_4847("OldDraft")
        batch.batch_description = "changed"
        batch.save()
        batch._automated_processing = True  # as in _another_batch_4741
        # "Row 1": by the check at submit, which refuses for one row; the file would leave that row out.
        self._refused_4847(batch.submit, chain, "Row 1", "for donations")

        # What the message says: the member's mandate for memberships.
        chain["mandate"] = self.factory.create_test_sepa_mandate(
            member=chain["member"].name, used_for_memberships=1
        )
        batch = frappe.get_doc("Direct Debit Batch", batch.name)
        batch.invoices[0].update(
            {"mandate_reference": chain["mandate"].mandate_id, "iban": chain["mandate"].iban}
        )
        batch._automated_processing = True
        batch.submit()
        self.assertIn(chain["mandate"].mandate_id, self._asked_4847(batch))

    def test_a_draft_that_already_has_a_file(self):
        """The bank may have that file: the batch can be saved, submitted and marked as paid."""
        chain = self._chain_4741("OldDraftFile")
        batch = self._draft_4847(chain)
        batch.generate_sepa_xml()
        self._mark_mandate_4847(chain, memberships=0, donations=1)
        batch = frappe.get_doc("Direct Debit Batch", batch.name)
        batch.batch_description = "changed"
        batch.save()
        batch._automated_processing = True
        batch.submit()
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)

    def test_a_draft_whose_file_leaves_the_row_out(self):
        """The bank may have the file with the other row, so the submit goes on."""
        bad, control = self._chain_4741("DraftLeftOut"), self._chain_4741("DraftInFile")
        (name,) = self._optimizer_batches_4741()
        self._mark_mandate_4847(bad, memberships=0, donations=1)
        self.assertEqual(self._generate_4741(name)[0], "25.00")
        self.assertEqual(self._row_4741(name, bad).status, "Failed")
        frappe.get_doc("Direct Debit Batch", name).submit()
        self.assertEqual(mark_invoices_as_paid(name), 1)
        self.assertEqual(self._invoice_state_4741(control), ("Paid", 0.0))
        self.assertEqual(self._invoice_state_4741(bad)[1], 25.0)

    def test_the_first_file_leaves_the_row_out(self):
        """Submitted by someone who may not make the file (#1224); it is made later."""
        bad, control = self._chain_4741("NotInFile"), self._chain_4741("InFile")
        (name,) = self._optimizer_batches_4741()
        with patch(XML_GENERATION_4741):
            frappe.get_doc("Direct Debit Batch", name).submit()
        self._mark_mandate_4847(bad, memberships=0, donations=1)

        total, asked = self._generate_4741(name)
        self.assertEqual((total, set(asked)), ("25.00", {build_end_to_end_id(control["invoice"].name)}))
        row = self._row_4741(name, bad)
        self.assertEqual(row.status, "Failed")
        for fact in (bad["mandate"].mandate_id, "for donations", "'Used for Memberships'"):
            self.assertIn(fact, row.result_message)
        self.assertNotIn("remove the row", row.result_message)  # nobody can: the batch is submitted
        code = frappe.db.get_value("Direct Debit Batch Invoice", row.name, "result_code")
        self.assertEqual(code, ROW_NOT_IN_FILE_CODE)
        self.assertIn(bad["invoice"].name, frappe.db.get_value("Direct Debit Batch", name, "batch_log"))
        self.assertEqual(mark_invoices_as_paid(name), 1)

        # Marked for memberships after all, the row is in the next file.
        self._mark_mandate_4847(bad, memberships=1, donations=1)
        self.assertEqual(self._rebuilt_4741(name)[0], "50.00")

    def test_a_first_file_without_any_row_is_refused(self):
        chain, batch = self._old_draft_4847("NothingLeft")
        # Shortcut: submitted before this check, without a file.
        with patch.object(type(batch), "validate"), patch(XML_GENERATION_4741):
            batch.submit()
        doc = frappe.get_doc("Direct Debit Batch", batch.name)
        self._refused_4847(doc.generate_sepa_xml, chain, "for donations", f"Cancel batch {batch.name}")

    def test_marking_as_paid_and_a_return(self):
        chain, name = self._old_sent_4847("OldPaid")
        process_batch(name)
        self.assertEqual(mark_invoices_as_paid(name), 1)
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
        self.assertEqual(self._return_4741(chain, 25.0)["status"], "processed")
        self.assertEqual(self._invoice_state_4741(chain)[1], 25.0)

    def test_rolling_back(self):
        _chain, name = self._old_sent_4847("OldRollback")
        self.assertIs(self._rollback_4741(name)["success"], True)
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "status"), "Rolled Back")

    def test_cancelling(self):
        _chain, name = self._old_sent_4847("OldCancel")
        frappe.get_doc("Direct Debit Batch", name).cancel()
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, ["docstatus", "status"]), (2, "Cancelled"))

    def test_an_edit_after_the_submit(self):
        _chain, name = self._old_sent_4847("OldEdit")
        batch = frappe.get_doc("Direct Debit Batch", name)
        batch.status = "Submitted"
        batch.save()
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "status"), "Submitted")

    def test_a_file_that_is_made_again_repeats_the_row(self):
        chain, name = self._old_sent_4847("OldRebuild")
        self.assertEqual(self._rebuilt_4741(name)[1].keys(), {build_end_to_end_id(chain["invoice"].name)})


class TestAutomatedBatches4847(MandatePurposeBase4847):
    """The jobs only pick invoices with a dues schedule, and only mandates for memberships."""

    def _members_4847(self):
        """(two mandates and a gift on the invoice, only a donation mandate, an ordinary member)"""
        two = self._chain_4741("TwoMandates", overdue=True)
        self._with_donation_mandate_4847(two)
        self._link_donation_4847(two["invoice"])
        gift_only = self._chain_4741("GiftOnly", overdue=True)
        self._mark_mandate_4847(gift_only, memberships=0, donations=1)
        return two, gift_only, self._chain_4741("Ordinary", overdue=True)

    def _assert_rows_4847(self, names, members):
        two, _gift_only, ordinary = members
        rows = frappe.get_all(
            "Direct Debit Batch Invoice",
            filters={"parent": ["in", names]},
            fields=["invoice", "mandate_reference"],
        )
        self.assertEqual(
            {r.invoice: r.mandate_reference for r in rows},
            {c["invoice"].name: c["mandate"].mandate_id for c in (two, ordinary)},
        )

    def test_the_monthly_job(self):
        members = self._members_4847()
        self._assert_rows_4847([self._monthly_batch_4741().name], members)

    def test_the_optimizer(self):
        members = self._members_4847()
        self._assert_rows_4847(self._optimizer_batches_4741(), members)

    def test_a_retry(self):
        chain = self._chain_4741("Retry", overdue=True)
        self._with_donation_mandate_4847(chain)
        self._link_donation_4847(chain["invoice"])
        retry = frappe.get_doc(
            {
                "doctype": "SEPA Payment Retry",
                "invoice": chain["invoice"].name,
                "member": chain["member"].name,
                "membership": chain["membership"].name,
                "original_amount": 25,
                "status": "Scheduled",
                "retry_count": 1,
                "next_retry_date": today(),
            }
        ).insert()
        result = execute_payment_retry(retry_record=retry.name)
        self.assertIs(result["success"], True, result)
        batch = frappe.get_doc("Direct Debit Batch", result["data"]["batch"])
        self.assertIn(chain["mandate"].mandate_id, self._asked_4847(batch))


class TestLockErrors4847(MandatePurposeBase4847):
    """A lock error or a time limit says nothing about the row: it is not refused or left out for it."""

    CHECK = "mandate_purpose_problem"

    def _deferred_4847(self):
        chain, other = self._chain_4741("LockFile"), self._chain_4741("LockOther")
        (name,) = self._optimizer_batches_4741()
        with patch(XML_GENERATION_4741):
            frappe.get_doc("Direct Debit Batch", name).submit()
        frappe.db.savepoint("lock_4847")
        return chain, other, name

    def test_lock_errors(self):
        chain, _other, name = self._deferred_4847()
        fresh = self._chain_4741("LockSave")
        for code, error in (
            (1213, frappe.QueryDeadlockError),
            (1205, frappe.QueryTimeoutError),
            (1020, frappe.QueryDeadlockError),
        ):
            for action in (
                lambda: frappe.get_doc("Direct Debit Batch", name).generate_sepa_xml(),
                lambda: self._draft_4847(fresh),
            ):
                with self.subTest(code=code):
                    with driver_fault(code, frames={self.CHECK}) as fired:
                        with self.assertRaises(error):
                            action()
                    self.assertTrue(fired, "the fault never fired")
                    self.assertEqual(self._row_4741(name, chain).status, "Pending")

    def test_a_time_limit(self):
        chain, _other, name = self._deferred_4847()

        def stop(*args, **kwargs):
            raise JobTimeoutException("time limit 4847")

        # Mock justified: the queue raises this at any line of the job.
        with patch.object(mandate_candidates, self.CHECK, side_effect=stop) as fired:
            with self.assertRaisesRegex(frappe.ValidationError, "time limit 4847"):
                frappe.get_doc("Direct Debit Batch", name).generate_sepa_xml()
            with self.assertRaises(JobTimeoutException):
                self._draft_4847(self._chain_4741("TimeSave"))
        self.assertEqual(fired.call_count, 2)
        self.assertEqual(self._row_4741(name, chain).status, "Pending")
