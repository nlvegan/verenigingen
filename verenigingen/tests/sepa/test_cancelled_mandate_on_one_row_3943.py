"""One batch row on a mandate that may no longer be used does not stop the other members (#3943).

The mandate is cancelled, suspended or replaced while the batch exists. The row is left out of the file
with the reason, as for a mandate that ended (#4905). Never is anything collected on such a mandate, except
that a file which the bank may already have can be made again unchanged.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, formatdate, today

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_mandate_past_end_date_4905 import EndedMandateBase4905, end_mandate_4905
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.verenigingen_payments.api.dd_batch_workflow_controller import validate_batch_for_approval
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter
from verenigingen.verenigingen_payments.utils.mandate_candidates import cancel_active_mandates
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id
from verenigingen.verenigingen_payments.utils.sepa_rulebook_validator import validate_batch_against_rulebook

STOPPED_3943 = ("Cancelled", "Suspended", "Draft", "deleted")
STORED_3943 = STOPPED_3943[:3]
# Taken before the base class replaces it: one test reads the mail.
SEND_ALERT_3943 = SEPAXMLAdapter._send_validation_alert


class StoppedMandateBase3943(EndedMandateBase4905):
    def setUp(self):
        super().setUp()
        self._strict_3943(1)

    def _stop_3943(self, chain, how):
        """The state of the mandate only; how it comes about is not the subject here."""
        name = chain["mandate"].name
        if how == "deleted":
            frappe.db.delete("SEPA Mandate", {"name": name})
            return
        values = {"status": how, "is_active": 0}
        if how == "Cancelled":
            values["cancelled_date"] = today()
        frappe.db.set_value("SEPA Mandate", name, values)

    @staticmethod
    def _why_3943(chain, how):
        mandate = f"SEPA mandate {chain['mandate'].mandate_id}"
        return {
            "Cancelled": f"{mandate} was cancelled on {formatdate(today())}",
            "Suspended": f"{mandate} is suspended",
            "Draft": f"{mandate} is a draft",
            "deleted": f"{mandate} does not exist",
        }[how]

    def _submitted_without_file_3943(self):
        stopped, fresh, name = self._draft_of_two_4905()
        with patch(XML_GENERATION_4741):
            frappe.get_doc("Direct Debit Batch", name).submit()
        return stopped, fresh, name

    def _strict_3943(self, value):
        frappe.db.set_single_value("Verenigingen Settings", "sepa_strict_mandate_validation", value)

    def _full_row_3943(self, batch_name, chain):
        return frappe.get_doc("Direct Debit Batch Invoice", self._row_4741(batch_name, chain).name)

    def _assert_only_fresh_3943(self, asked, fresh):
        self.assertEqual(asked, ("25.00", {build_end_to_end_id(fresh["invoice"].name): "25.00"}))

    def _new_mandate_3943(self, chain, status="Active", **values):
        """Signed again: a new mandate beside the stopped one."""
        new = frappe.copy_doc(frappe.get_doc("SEPA Mandate", chain["mandate"].name))
        new.update({"status": "Draft", "mandate_id": f"NEW-{frappe.generate_hash(length=8)}", **values})
        new.update({"cancelled_date": None, "cancellation_reason": None})
        new.insert()
        frappe.db.set_value("SEPA Mandate", new.name, {"status": status, "is_active": status == "Active"})
        return new


class TestDraftWithAStoppedMandate3943(StoppedMandateBase3943):
    def test_the_others_are_collected_and_only_they_are_booked(self):
        for how in STOPPED_3943:
            with self.subTest(how):
                stopped, fresh, name = self._draft_of_two_4905()
                self._stop_3943(stopped, how)
                saved = frappe.get_doc("Direct Debit Batch", name).save()
                self.assertEqual(saved.validation_status, "Warnings")
                self.assertIn(self._why_3943(stopped, how), saved.validation_warnings)
                frappe.get_doc("Direct Debit Batch", name).submit()

                row = self._full_row_3943(name, stopped)
                self.assertEqual((row.status, row.result_code), ("Failed", ROW_NOT_IN_FILE_CODE))
                self.assertIn(self._why_3943(stopped, how), row.result_message)
                batch = frappe.get_doc("Direct Debit Batch", name)
                self.assertEqual((batch.entry_count, batch.total_amount), (1, 25))
                self.assertIn(stopped["invoice"].name, batch.batch_log)
                content = frappe.get_doc("File", {"file_url": batch.sepa_file}).get_content()
                self._assert_only_fresh_3943(self._amounts_in_4741(content), fresh)

                self.assertEqual(mark_invoices_as_paid(name), 1)
                self.assertEqual(self._invoice_state_4741(stopped)[1], 25.0)
                self.assertEqual(self._invoice_state_4741(fresh)[1], 0.0)
                self.assertEqual(self._booked_4741(name, stopped), [])

    def test_a_mandate_that_the_app_cancels(self):
        """By the routine that every new mandate uses, and not by a shortcut in the database."""
        stopped, fresh, name = self._draft_of_two_4905()
        cancel_active_mandates(stopped["member"].name, "signed again")
        frappe.get_doc("Direct Debit Batch", name).submit()
        self.assertIn("was cancelled on", self._full_row_3943(name, stopped).result_message)
        self.assertEqual(self._row_4741(name, fresh).status, "Pending")

    def test_a_batch_with_nothing_left_is_refused(self):
        for how in STOPPED_3943:
            with self.subTest(how):
                stopped, fresh, name = self._draft_of_two_4905()
                self._stop_3943(stopped, how)
                self._stop_3943(fresh, how)
                with self.assertRaises(frappe.ValidationError) as refused:
                    frappe.get_doc("Direct Debit Batch", name).submit()
                for chain in (stopped, fresh):
                    self.assertIn(self._why_3943(chain, how), str(refused.exception))

    def test_another_members_stopped_mandate_is_refused(self):
        """Whose mandate it is, is checked for every status (#3048)."""
        for how in STORED_3943:
            with self.subTest(how):
                stopped, fresh, name = self._draft_of_two_4905()
                self._stop_3943(stopped, how)
                frappe.db.set_value("SEPA Mandate", stopped["mandate"].name, "member", fresh["member"].name)
                with self.assertRaisesRegex(frappe.ValidationError, "does not belong"):
                    frappe.get_doc("Direct Debit Batch", name).save()

    def test_the_approval_goes_on_and_warns(self):
        for how in STOPPED_3943:
            with self.subTest(how):
                stopped, fresh, name = self._draft_of_two_4905()
                self._stop_3943(stopped, how)
                result = validate_batch_for_approval(name)
                self.assertTrue(result["valid"], result)
                self.assertTrue([w for w in result["warnings"] if self._why_3943(stopped, how) in w], result)
                self._stop_3943(fresh, how)
                self.assertFalse(validate_batch_for_approval(name)["valid"], "nothing is left to collect")


class TestNewRow3943(StoppedMandateBase3943):
    def test_a_new_batch(self):
        for how in STOPPED_3943:
            with self.subTest(how):
                chain = self._chain_4741("NewRow")
                self._stop_3943(chain, how)
                batch = frappe.new_doc("Direct Debit Batch")
                batch.update({"batch_date": add_days(today(), 6), "batch_description": "3943"})
                batch.append("invoices", self._row_values_4905(chain))
                with self.assertRaisesRegex(frappe.ValidationError, self._why_3943(chain, how)):
                    batch.insert()

    def test_a_draft_that_exists(self):
        """Also when the draft already has its file: the new row is not in that file."""
        for has_file in (False, True):
            for how in ("Cancelled", "Expired"):
                with self.subTest(how, has_file=has_file):
                    name = self._draft_of_two_4905()[2]
                    if has_file:
                        self._generate_4741(name)
                    chain = self._chain_4741("Added")
                    if how == "Expired":
                        end_mandate_4905(chain["mandate"].name, status=how)
                        why = self._reason_4905(chain)
                    else:
                        self._stop_3943(chain, how)
                        why = self._why_3943(chain, how)
                    batch = frappe.get_doc("Direct Debit Batch", name)
                    batch.append("invoices", self._row_values_4905(chain))
                    with self.assertRaisesRegex(frappe.ValidationError, why):
                        batch.save()

    def test_a_row_that_is_pointed_at_a_stopped_mandate(self):
        stopped, fresh, name = self._draft_of_two_4905()
        old = self._new_mandate_3943(stopped, status="Cancelled")
        batch = frappe.get_doc("Direct Debit Batch", name)
        next(r for r in batch.invoices if r.invoice == stopped["invoice"].name).mandate_reference = old.mandate_id
        with self.assertRaisesRegex(frappe.ValidationError, f"{old.mandate_id} was cancelled"):
            batch.save()


class TestFirstFile3943(StoppedMandateBase3943):
    """The batch was submitted while the mandate was valid, and its file is made later."""

    def test_strict_or_not_the_row_is_left_out(self):
        for strict in (1, 0):
            for how in STOPPED_3943:
                with self.subTest(how, strict=strict):
                    self._strict_3943(strict)
                    stopped, fresh, name = self._submitted_without_file_3943()
                    self._stop_3943(stopped, how)
                    self._assert_only_fresh_3943(self._generate_4741(name), fresh)
                    self.assertIn(
                        self._why_3943(stopped, how), self._full_row_3943(name, stopped).result_message
                    )

    def test_a_row_without_a_reference(self):
        """No form stores such a row."""
        for strict in (1, 0):
            for blank in (None, ""):
                with self.subTest(strict=strict, blank=blank):
                    self._strict_3943(strict)
                    stopped, fresh, name = self._submitted_without_file_3943()
                    row = self._row_4741(name, stopped).name
                    frappe.db.set_value("Direct Debit Batch Invoice", row, "mandate_reference", blank)
                    result = validate_batch_for_approval(name)
                    self.assertTrue(result["valid"], result)
                    self.assertTrue([w for w in result["warnings"] if "no SEPA mandate" in w], result)
                    self._assert_only_fresh_3943(self._generate_4741(name), fresh)
                    self.assertIn("no SEPA mandate", self._full_row_3943(name, stopped).result_message)

    def test_an_active_mandate_without_a_sign_date_still_stops_a_strict_batch(self):
        self._strict_3943(1)
        stopped, _fresh, name = self._submitted_without_file_3943()
        frappe.db.set_value("SEPA Mandate", stopped["mandate"].name, "sign_date", None)
        self.expectErrorLog("SEPA Direct Debit Batch Error")
        with self.assertRaisesRegex(frappe.ValidationError, "missing sign dates"):
            self._generate_4741(name)

    def test_a_row_comes_back_when_the_suspension_ends(self):
        stopped, _fresh, name = self._submitted_without_file_3943()
        self._stop_3943(stopped, "Suspended")
        self._generate_4741(name)
        frappe.db.set_value("SEPA Mandate", stopped["mandate"].name, {"status": "Active", "is_active": 1})
        self.assertEqual(self._rebuilt_4741(name)[0], "50.00")
        self.assertEqual(self._row_4741(name, stopped).status, "Pending")

    def test_the_mail_to_staff_gives_the_whole_reason(self):
        stopped, _fresh, name = self._submitted_without_file_3943()
        new = self._new_mandate_3943(stopped)
        self._stop_3943(stopped, "Cancelled")
        with (
            patch.object(SEPAXMLAdapter, "_send_validation_alert", SEND_ALERT_3943),
            patch.object(SEPAXMLAdapter, "_get_financial_admin_emails", return_value=["staff@example.com"]),
            patch("frappe.sendmail") as mail,  # Mock justified: External Service - no e-mail is sent
        ):
            self._generate_4741(name)
        body = mail.call_args.kwargs["message"]
        self.assertIn(self._why_3943(stopped, "Cancelled"), body)
        self.assertIn(f"{new.mandate_id}, which is not used automatically.", body)

    def test_a_lock_error_is_not_a_reason_to_leave_a_row_out(self):
        stopped, _fresh, name = self._submitted_without_file_3943()
        for code, expected in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code):
                with driver_fault(code, frames={"unusable_mandate_of_row"}) as fired:
                    with self.assertRaises(expected):
                        self._rebuilt_4741(name)
                self.assertTrue(fired, "the fault never fired")
        self.assertNotEqual(self._full_row_3943(name, stopped).result_code, ROW_NOT_IN_FILE_CODE)


class TestAnotherValidMandate3943(StoppedMandateBase3943):
    HINT = "The member also has the valid mandate"

    def _message_3943(self, stopped, name):
        self._generate_4741(name)
        return self._full_row_3943(name, stopped).result_message

    def test_staff_read_which_one_and_it_is_not_put_on_the_row(self):
        for how in STORED_3943:
            with self.subTest(how):
                stopped, _fresh, name = self._submitted_without_file_3943()
                new = self._new_mandate_3943(stopped)
                self._stop_3943(stopped, how)
                self.assertIn(f"{self.HINT} {new.mandate_id}", self._message_3943(stopped, name))
                row = self._full_row_3943(name, stopped)
                self.assertEqual(row.mandate_reference, stopped["mandate"].mandate_id)

    def test_also_when_the_mandate_ended(self):
        stopped, _fresh, name = self._submitted_without_file_3943()
        new = self._new_mandate_3943(stopped)
        end_mandate_4905(stopped["mandate"].name, status="Expired")
        self.assertIn(f"{self.HINT} {new.mandate_id}", self._message_3943(stopped, name))

    def test_no_name_when_it_is_not_certain(self):
        def two(chain):
            self._new_mandate_3943(chain)
            self._new_mandate_3943(chain)

        def for_donations_only(chain):
            self._new_mandate_3943(chain, used_for_memberships=0, used_for_donations=1)

        def ends_before_the_collection(chain):
            """The batch is for six days from now."""
            self._new_mandate_3943(chain, expiry_date=add_days(today(), 5))

        def only_a_draft(chain):
            self._new_mandate_3943(chain, status="Draft")

        def not_for_all_that_the_old_one_was_for(chain):
            frappe.db.set_value("SEPA Mandate", chain["mandate"].name, "used_for_donations", 1)
            self._new_mandate_3943(chain, used_for_memberships=1, used_for_donations=0)

        for other in (
            two,
            for_donations_only,
            ends_before_the_collection,
            only_a_draft,
            not_for_all_that_the_old_one_was_for,
        ):
            with self.subTest(other.__name__):
                stopped, _fresh, name = self._submitted_without_file_3943()
                other(stopped)
                self._stop_3943(stopped, "Cancelled")
                message = self._message_3943(stopped, name)
                self.assertIn(self._why_3943(stopped, "Cancelled"), message)
                self.assertNotIn(self.HINT, message)

    def test_the_advice_in_the_warning_works(self):
        """Remove the row and add the invoice again: the new row gets the new mandate."""
        stopped, _fresh, name = self._draft_of_two_4905()
        self._stop_3943(stopped, "Cancelled")
        new = self._new_mandate_3943(stopped)
        batch = frappe.get_doc("Direct Debit Batch", name)
        batch.save()
        self.assertIn("remove the row and add the invoice again", batch.validation_warnings)
        batch.remove(next(r for r in batch.invoices if r.invoice == stopped["invoice"].name))
        values = self._row_values_4905(stopped)
        values.update({"iban": None, "mandate_reference": None, "sequence_type": None})
        batch.append("invoices", values)
        batch.save()
        row = self._full_row_3943(name, stopped)
        self.assertEqual((row.mandate_reference, row.sequence_type), (new.mandate_id, "FRST"))
        self.assertEqual(self._generate_4741(name)[0], "50.00")


class TestFileTheBankMayHave3943(StoppedMandateBase3943):
    """The mandate stops after the file was made. That file may be at the bank."""

    def _sent_3943(self):
        stopped, fresh, name = self._submitted_without_file_3943()
        self.assertEqual(self._generate_4741(name)[0], "50.00")
        return stopped, fresh, name

    def _xml_3943(self, name):
        batch = frappe.get_doc("Direct Debit Batch", name)
        return SEPAXMLAdapter().generate_xml_for_batch(
            batch, batch.sepa_message_id, batch.sepa_payment_info_id
        )

    def test_exactly_the_same_file_and_a_warning(self):
        for how in STORED_3943:
            with self.subTest(how):
                stopped, _fresh, name = self._sent_3943()
                first = self._xml_3943(name)
                self._stop_3943(stopped, how)
                frappe.clear_messages()
                self.assertEqual(self._xml_3943(name), first)
                self.assertEqual(self._full_row_3943(name, stopped).status, "Pending")
                shown = " ".join(m.get("message", "") for m in frappe.get_message_log())
                log = frappe.db.get_value("Direct Debit Batch", name, "batch_log")
                for text in (shown, log):
                    self.assertIn(self._why_3943(stopped, how), text)
                    self.assertIn("do not upload it", text)

    def test_the_button_says_that_it_is_the_same_file(self):
        stopped, _fresh, name = self._sent_3943()
        self._stop_3943(stopped, "Cancelled")
        self.expectErrorLog("SEPA Direct Debit Batch Error")
        with self.assertRaisesRegex(frappe.ValidationError, "SEPA file blocked"):
            frappe.get_doc("Direct Debit Batch", name).generate_sepa_xml()
        # The app keeps one generator for all batches: the next batch does not hear of this one.
        self._sent_3943()

    def test_a_check_of_the_file_writes_and_says_nothing(self):
        stopped, _fresh, name = self._sent_3943()
        self._stop_3943(stopped, "Cancelled")
        before = frappe.db.get_value("Direct Debit Batch", name, "batch_log")
        frappe.clear_messages()
        self.assertIs(validate_batch_against_rulebook(name)["success"], True)
        self.assertEqual(frappe.get_message_log(), [])
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "batch_log"), before)

    def test_no_file_when_it_cannot_be_the_same(self):
        """In both modes: not strict, today would become the date of signature."""

        def deleted(chain, _name):
            self._stop_3943(chain, "deleted")

        def file_is_gone(chain, name):
            self._stop_3943(chain, "Cancelled")
            url = frappe.db.get_value("Direct Debit Batch", name, "sepa_file")
            frappe.db.delete("File", {"file_url": url})

        def no_file_recorded(chain, name):
            self._stop_3943(chain, "Cancelled")
            frappe.db.set_value("Direct Debit Batch", name, "sepa_file", None)

        def file_is_damaged(chain, name):
            self._stop_3943(chain, "Cancelled")
            damaged = frappe.new_doc("File")
            damaged.update({"file_name": f"{name}-3943.xml", "is_private": 1, "content": "<Document>"})
            damaged.insert()
            frappe.db.set_value("Direct Debit Batch", name, "sepa_file", damaged.file_url)

        def the_file_has_another_mandate(chain, name):
            new = self._new_mandate_3943(chain)
            row = self._row_4741(name, chain).name
            frappe.db.set_value("Direct Debit Batch Invoice", row, "mandate_reference", new.mandate_id)
            frappe.db.set_value("SEPA Mandate", new.name, "status", "Cancelled")

        def the_mandate_changed(values):
            def changed(chain, _name):
                self._stop_3943(chain, "Cancelled")
                frappe.db.set_value("SEPA Mandate", chain["mandate"].name, values)

            changed.__name__ = f"changed {values}"
            return changed

        def the_amount_changed(chain, name):
            self._stop_3943(chain, "Cancelled")
            frappe.db.set_value("Direct Debit Batch Invoice", self._row_4741(name, chain).name, "amount", 20)

        def another_collection_date(chain, name):
            self._stop_3943(chain, "Cancelled")
            frappe.db.set_value("Direct Debit Batch", name, "batch_date", add_days(today(), 7))

        for change in (
            deleted,
            file_is_gone,
            no_file_recorded,
            file_is_damaged,
            the_file_has_another_mandate,
            the_mandate_changed({"sign_date": add_days(today(), -400)}),
            the_mandate_changed({"iban": "NL91ABNA0417164300"}),
            the_amount_changed,
            another_collection_date,
        ):
            for strict in (1, 0):
                with self.subTest(change.__name__, strict=strict):
                    self._strict_3943(strict)
                    stopped, _fresh, name = self._sent_3943()
                    change(stopped, name)
                    with self.assertRaisesRegex(frappe.ValidationError, "cannot be made again") as refused:
                        self._xml_3943(name)
                    self.assertIn(stopped["invoice"].name, str(refused.exception))
                    self.assertEqual(self._full_row_3943(name, stopped).status, "Pending")

    def test_no_file_when_another_row_would_come_back_in_it(self):
        """A second file, different from the first, on a cancelled mandate. The bank does not have that one."""
        valid, suspended, name = self._draft_of_two_4905()
        cancelled = self._chain_4741("Third")
        batch = frappe.get_doc("Direct Debit Batch", name)
        batch.append("invoices", self._row_values_4905(cancelled))
        batch.save()
        self._stop_3943(suspended, "Suspended")
        self.assertEqual(self._generate_4741(name)[0], "50.00")
        self._stop_3943(cancelled, "Cancelled")
        frappe.db.set_value("SEPA Mandate", suspended["mandate"].name, {"status": "Active", "is_active": 1})
        with self.assertRaisesRegex(frappe.ValidationError, "cannot be made again") as refused:
            self._xml_3943(name)
        self.assertIn(self._why_3943(cancelled, "Cancelled"), str(refused.exception))
        self.assertNotIn(valid["invoice"].name, str(refused.exception))

    def test_a_row_added_after_the_file_is_not_collected(self):
        """The draft had its file, the row came later with a valid mandate, and then that was cancelled."""
        name = self._draft_of_two_4905()[2]
        self._generate_4741(name)
        added = self._chain_4741("AddedLater")
        batch = frappe.get_doc("Direct Debit Batch", name)
        batch.append("invoices", self._row_values_4905(added))
        batch.save()
        self._stop_3943(added, "Cancelled")
        with self.assertRaisesRegex(frappe.ValidationError, "cannot be made again"):
            self._xml_3943(name)

    def test_an_unsaved_form_cannot_say_that_there_is_a_file(self):
        """The button sends the form's own copy of the batch."""
        stopped, _fresh, name = self._submitted_without_file_3943()
        self._stop_3943(stopped, "Cancelled")
        batch = frappe.get_doc("Direct Debit Batch", name)
        batch.sepa_file_generated = 1
        with self.assertRaisesRegex(frappe.ValidationError, "cannot be made again"):
            SEPAXMLAdapter().generate_xml_for_batch(batch, "MSG-3943", "PMT-3943")

    def test_a_lock_error_while_the_file_is_read(self):
        """It says nothing about the file, so it does not become a refusal."""
        stopped, _fresh, name = self._sent_3943()
        self._stop_3943(stopped, "Cancelled")
        # Skipped once: the first read of the File table only looks up its name.
        with driver_fault(1213, frames={"_is_the_stored_file"}, match="tabFile", skip=1) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                self._xml_3943(name)
        self.assertTrue(fired, "the fault never fired")

    def test_a_draft_with_its_file_can_be_saved_and_submitted(self):
        for how in STORED_3943:
            with self.subTest(how):
                stopped, _fresh, name = self._draft_of_two_4905()
                first = self._generate_4741(name)
                self._stop_3943(stopped, how)
                saved = frappe.get_doc("Direct Debit Batch", name).save()
                self.assertEqual(saved.validation_status, "Passed", saved.validation_warnings)
                self.assertTrue(validate_batch_for_approval(name)["valid"])
                frappe.get_doc("Direct Debit Batch", name).submit()
                self.assertEqual(self._stored_4741(name), first)

    def test_paid_and_then_returned(self):
        for how in STOPPED_3943:
            with self.subTest(how):
                stopped, _fresh, name = self._sent_3943()
                self._stop_3943(stopped, how)
                self.assertEqual(mark_invoices_as_paid(name), 2)
                self.assertEqual(self._invoice_state_4741(stopped)[1], 0.0)
                self._return_4741(stopped, 25.0)
                self.assertEqual(self._invoice_state_4741(stopped)[1], 25.0)

    def test_rollback_and_cancel(self):
        stopped, _fresh, name = self._sent_3943()
        self._stop_3943(stopped, "Cancelled")
        mark_invoices_as_paid(name)
        self.assertTrue(self._rollback_4741(name)["success"])
        stopped, _fresh, name = self._sent_3943()
        self._stop_3943(stopped, "Cancelled")
        frappe.get_doc("Direct Debit Batch", name).cancel()
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "docstatus"), 2)

    def test_rollback_after_a_row_was_left_out(self):
        stopped, fresh, name = self._submitted_without_file_3943()
        self._stop_3943(stopped, "Cancelled")
        self._generate_4741(name)
        mark_invoices_as_paid(name)
        self.assertTrue(self._rollback_4741(name)["success"])
        self.assertEqual(self._invoice_state_4741(fresh)[1], 25.0)
        self.assertEqual(self._full_row_3943(name, stopped).result_code, ROW_NOT_IN_FILE_CODE)
