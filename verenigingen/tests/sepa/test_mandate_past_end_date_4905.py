"""A SEPA mandate past its end date is not collected, whatever its status says (#4905).

Nothing re-evaluated the status when the end date passed, so the mandate stayed Active and every route
except the monthly job collected on it. The state is written with `set_value` here, because a save would
already set it to Expired: in real life it comes about by the calendar alone.
"""

from contextlib import nullcontext
from unittest.mock import patch

import frappe
from frappe.utils import add_days, formatdate, getdate, today

from verenigingen.tests.payment.test_retry_now_outcome_4659 import RetryNowBase4659
from verenigingen.tests.sepa.test_no_second_debit_4741 import SecondDebitBase4741
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import XML_GENERATION_4741
from verenigingen.utils.status_transition_guard import AUTOMATED_BATCH_PROCESSING, server_context
from verenigingen.verenigingen_payments.api import dd_batch_api, dd_batch_optimizer, sepa_batch_ui
from verenigingen.verenigingen_payments.api.dd_batch_workflow_controller import validate_batch_for_approval
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)
from verenigingen.verenigingen_payments.doctype.sepa_mandate_usage.sepa_mandate_usage import (
    create_mandate_usage_record,
)
from verenigingen.verenigingen_payments.services.sepa_batch_processor import SEPABatchProcessor
from verenigingen.verenigingen_payments.utils import mandate_candidates, payment_retry
from verenigingen.verenigingen_payments.utils.batch_performance_optimizer import BatchPerformanceOptimizer
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id

MONTHLY_LOG = "Monthly SEPA collection: mandate past its end date"
OPTIMIZER_LOG = "DD Batch Optimizer: mandate past its end date"
STATUSES = ("Active", "Expired")  # before and after the daily job


def end_mandate_4905(mandate_name, days=-1, status="Active"):
    """The mandate's last day is `days` from today; only the calendar moved, so no save."""
    frappe.db.set_value(
        "SEPA Mandate", mandate_name, {"expiry_date": add_days(today(), days), "status": status}
    )


class EndedMandateBase4905(SecondDebitBase4741):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("mandate past its end date", "Direct Debit Batch Sequence Warning")
        self._since_4905 = frappe.utils.now()

    def _ended_and_fresh_4905(self, days=-1):
        ended = self._chain_4741("Ended", overdue=True)
        fresh = self._chain_4741("Fresh", overdue=True)
        end_mandate_4905(ended["mandate"].name, days)
        return ended, fresh

    def _mandate_beside_4905(self, chain):
        """A second Active mandate for dues."""
        second = frappe.copy_doc(frappe.get_doc("SEPA Mandate", chain["mandate"].name))
        second.update({"status": "Draft", "mandate_id": f"SECOND-{frappe.generate_hash(length=8)}"})
        second.insert()
        frappe.db.set_value("SEPA Mandate", second.name, {"status": "Active", "is_active": 1})
        return second

    def _reason_4905(self, chain, days=-1):
        return f"SEPA mandate {chain['mandate'].mandate_id} ended on {formatdate(add_days(today(), days))}"

    def _draft_of_two_4905(self, ended_status=None):
        """Filled in by hand while both mandates were valid; then the first one ends."""
        ended, fresh = self._chain_4741("Ended"), self._chain_4741("Fresh")
        batch = self._another_batch_4741(ended, 25, submit=False)
        batch.append("invoices", self._row_values_4905(fresh))
        batch.save()
        if ended_status:
            end_mandate_4905(ended["mandate"].name, status=ended_status)
        return ended, fresh, batch.name

    @staticmethod
    def _row_values_4905(chain):
        return {
            "invoice": chain["invoice"].name,
            "member": chain["member"].name,
            "member_name": chain["member"].full_name,
            "membership": chain["membership"].name,
            "amount": 25,
            "currency": "EUR",
            "iban": chain["mandate"].iban,
            "mandate_reference": chain["mandate"].mandate_id,
            "sequence_type": "FRST",
        }

    def _logged_4905(self, title):
        logs = frappe.get_all(
            "Error Log", {"method": title, "creation": [">=", self._since_4905]}, pluck="error"
        )
        self.assertLessEqual(len(logs), 1, "one log per run, not one per invoice")
        return "".join(logs)


class TestAutomaticCollection4905(EndedMandateBase4905):
    def _monthly_4905(self, on_date):
        processor = SEPABatchProcessor()
        select = processor.get_existing_unpaid_sepa_invoices
        processor.get_existing_unpaid_sepa_invoices = lambda collection_date: [
            row for row in select(collection_date) if row["customer"] in self._customers_4741
        ]
        batch = processor.create_dues_collection_batch(on_date, verify_invoicing=False)
        return {row.invoice for row in batch.invoices} if batch else set()

    def _optimizer_4905(self, on_date):
        select = dd_batch_optimizer.get_eligible_invoices_for_batching
        with patch.object(
            dd_batch_optimizer,
            "get_eligible_invoices_for_batching",
            lambda *args: [row for row in select(*args) if row["customer"] in self._customers_4741],
        ):
            result = dd_batch_optimizer.create_optimal_batches(
                target_date=on_date, config={"min_invoices_per_batch": 1}
            )
        self.assertIs(result["success"], True, result)
        return {
            row.invoice
            for name in result.get("batch_names", [])
            for row in frappe.get_doc("Direct Debit Batch", name).invoices
        }

    def test_the_others_are_collected_and_staff_can_read_why_one_is_not(self):
        for collect, title in ((self._monthly_4905, MONTHLY_LOG), (self._optimizer_4905, OPTIMIZER_LOG)):
            with self.subTest(title):
                ended, fresh = self._ended_and_fresh_4905()
                collected = collect(today())
                self.assertIn(fresh["invoice"].name, collected)
                self.assertNotIn(ended["invoice"].name, collected)
                self.assertFalse(self._usage_amounts_4741(ended))
                log = self._logged_4905(title)
                self.assertIn(ended["invoice"].name, log)
                self.assertIn(self._reason_4905(ended), log)
                self.assertNotIn(fresh["invoice"].name, log)

    def test_the_collection_date_decides_and_not_today(self):
        """Valid today, and ended when the money would be collected. On its last day it is still valid."""
        for collect in (self._monthly_4905, self._optimizer_4905):
            with self.subTest(collect.__name__):
                ended, last_day = self._ended_and_fresh_4905(days=2)
                end_mandate_4905(last_day["mandate"].name, 3)
                collected = collect(add_days(today(), 3))
                self.assertIn(last_day["invoice"].name, collected)
                self.assertNotIn(ended["invoice"].name, collected)

    def test_a_valid_mandate_beside_the_ended_one_is_collected(self):
        """Until the daily job has run, and with its brake on that can take long, both are Active."""
        for collect, title in ((self._monthly_4905, MONTHLY_LOG), (self._optimizer_4905, OPTIMIZER_LOG)):
            for ended_is_newer in (False, True):
                with self.subTest(title, ended_is_newer=ended_is_newer):
                    chain = self._chain_4741("Both", overdue=True)
                    other = self._mandate_beside_4905(chain)
                    ended, valid = (other, chain["mandate"]) if ended_is_newer else (chain["mandate"], other)
                    end_mandate_4905(ended.name)
                    self._since_4905 = frappe.utils.now()
                    self.assertIn(chain["invoice"].name, collect(today()))
                    used = frappe.db.get_value(
                        "Direct Debit Batch Invoice", {"invoice": chain["invoice"].name}, "mandate_reference"
                    )
                    self.assertEqual(used, valid.mandate_id)
                    self.assertEqual(self._logged_4905(title), "", "nobody needs a new mandate")

    def test_the_list_of_eligible_invoices_with_a_valid_mandate_beside_it(self):
        chain = self._chain_4741("Both", overdue=True)
        other = self._mandate_beside_4905(chain)
        end_mandate_4905(chain["mandate"].name)
        rows = [
            r for r in dd_batch_api.get_eligible_invoices()["invoices"] if r["name"] == chain["invoice"].name
        ]
        self.assertEqual([r["mandate_reference"] for r in rows], [other.mandate_id])

    def test_the_bulk_lookup_of_the_monthly_job_uses_the_date_too(self):
        ended, last_day = self._ended_and_fresh_4905(days=2)
        end_mandate_4905(last_day["mandate"].name, 3)
        names = [ended["member"].name, last_day["member"].name]
        lookup = BatchPerformanceOptimizer().get_members_with_mandates_bulk
        found = lookup(names, add_days(today(), 3))
        self.assertIsNone(found[names[0]]["mandate_data"])
        self.assertEqual(found[names[1]]["mandate_data"]["name"], last_day["mandate"].name)
        self.assertEqual(lookup(names)[names[0]]["mandate_data"]["name"], ended["mandate"].name)

    def test_filling_the_monthly_batch_uses_its_date_too(self):
        """The selection already leaves the row out; the mandate is looked up a second time here."""
        ended, last_day = self._ended_and_fresh_4905(days=2)
        end_mandate_4905(last_day["mandate"].name, 3)
        batch = frappe.new_doc("Direct Debit Batch")
        batch.batch_date = add_days(today(), 3)
        SEPABatchProcessor().add_invoices_to_batch_optimized(
            batch, [{"name": ended["invoice"].name}, {"name": last_day["invoice"].name}]
        )
        self.assertEqual([row.invoice for row in batch.invoices], [last_day["invoice"].name])

    def test_the_schedule_route_of_the_monthly_job(self):
        ended = self._ended_and_fresh_4905(days=2)[0]
        schedule = frappe.get_doc("Membership Dues Schedule", ended["schedule"].name)
        processor = SEPABatchProcessor()
        self.assertIsNotNone(processor.get_active_mandate(schedule))
        self.assertIsNone(processor.get_active_mandate(schedule, add_days(today(), 3)))

    def test_the_list_of_eligible_invoices(self):
        ended, fresh = self._ended_and_fresh_4905()
        offered = {row["name"] for row in dd_batch_api.get_eligible_invoices()["invoices"]}
        self.assertIn(fresh["invoice"].name, offered)
        self.assertNotIn(ended["invoice"].name, offered)


class TestSharedChoice4905(EndedMandateBase4905):
    def test_an_ended_mandate_does_not_make_the_choice_ambiguous(self):
        chain = self._chain_4741("Two")
        end_mandate_4905(self._mandate_beside_4905(chain).name)
        choice = mandate_candidates.unambiguous_active_mandate(chain["member"].name, "test 4905")
        self.assertEqual(choice.mandate.name, chain["mandate"].name)
        self.assertEqual(
            mandate_candidates.members_with_ambiguous_mandate([chain["member"].name], "test 4905"), set()
        )
        (picked,) = [r for r in sepa_batch_ui.load_unpaid_invoices("all") if r.invoice == chain["invoice"].name]
        self.assertEqual((picked.mandate_reference, picked.unbatchable_reason), (chain["mandate"].mandate_id, ""))

    def test_the_picker_gives_the_reason_and_no_bank_details(self):
        ended, fresh = self._ended_and_fresh_4905()
        rows = {row.invoice: row for row in sepa_batch_ui.load_unpaid_invoices("all", limit=1000)}
        row = rows[ended["invoice"].name]
        self.assertEqual((row.iban, row.mandate_reference), ("", ""))
        self.assertEqual(row.unbatchable_reason, self._reason_4905(ended))
        self.assertEqual(rows[fresh["invoice"].name].unbatchable_reason, "")

    def test_the_form_asks_for_the_date_of_the_batch(self):
        ended = self._ended_and_fresh_4905(days=2)[0]
        invoice, later = ended["invoice"].name, add_days(today(), 3)
        for method in (sepa_batch_ui.get_invoice_mandate_info, sepa_batch_ui.validate_invoice_mandate):
            with self.subTest(method.__name__):
                self.assertIs(method(invoice, batch_date=today())["valid"], True)
                self.assertIs(method(invoice)["valid"], True)
                refused = method(invoice, batch_date=later)
                self.assertEqual(refused, {"valid": False, "error": self._reason_4905(ended, 2)})
        claim = {
            "invoice": invoice,
            "iban": ended["mandate"].iban,
            "mandate_reference": ended["mandate"].mandate_id,
        }
        self.assertIsNone(sepa_batch_ui.resolve_batch_row_bank_data(ended["member"].name, claim)[1])
        self.assertIn(
            self._reason_4905(ended, 2),
            sepa_batch_ui.resolve_batch_row_bank_data(ended["member"].name, claim, later)[1],
        )

    def test_recording_the_usage_still_refuses(self):
        ended = self._ended_and_fresh_4905()[0]
        with self.assertRaisesRegex(frappe.ValidationError, "has expired"):
            create_mandate_usage_record(ended["mandate"].name, "Sales Invoice", ended["invoice"].name, 25)


class TestBatchByHand4905(EndedMandateBase4905):
    def test_a_new_row_is_refused_with_the_reason(self):
        for status in STATUSES:
            for filled in (True, False):
                with self.subTest(status=status, filled=filled):
                    chain = self._chain_4741("NewRow")
                    end_mandate_4905(chain["mandate"].name, days=2, status=status)
                    values = self._row_values_4905(chain)
                    if not filled:
                        values.update({"iban": None, "mandate_reference": None})
                    batch = frappe.new_doc("Direct Debit Batch")
                    batch.update({"batch_date": add_days(today(), 6), "batch_description": "4905"})
                    batch.append("invoices", values)
                    expected = "No active SEPA mandate"
                    if filled or status == "Active":
                        expected = self._reason_4905(chain, 2)
                    with self.assertRaisesRegex(frappe.ValidationError, expected):
                        batch.insert()

    def test_a_row_whose_mandate_ends_in_the_draft_is_left_out_of_the_file(self):
        for status in STATUSES:
            with self.subTest(status):
                ended, fresh, name = self._draft_of_two_4905(status)
                self.assertEqual(frappe.get_doc("Direct Debit Batch", name).save().validation_status, "Warnings")
                with patch(XML_GENERATION_4741):
                    frappe.get_doc("Direct Debit Batch", name).submit()
                asked = self._generate_4741(name)
                self.assertEqual(asked, ("25.00", {build_end_to_end_id(fresh["invoice"].name): "25.00"}))
                row = frappe.get_doc("Direct Debit Batch Invoice", self._row_4741(name, ended).name)
                self.assertEqual((row.status, row.result_code), ("Failed", ROW_NOT_IN_FILE_CODE))
                self.assertIn(self._reason_4905(ended), row.result_message)
                # Only the row in the file is booked, and the batch says what the file asks.
                self.assertEqual(mark_invoices_as_paid(name), 1)
                self.assertEqual(self._invoice_state_4741(ended)[1], 25.0)
                self.assertEqual(self._invoice_state_4741(fresh)[1], 0.0)

    def test_the_warning_pops_up_for_staff_and_not_in_an_automated_save(self):
        _ended, _fresh, name = self._draft_of_two_4905("Active")
        for context, shown in ((nullcontext(), 1), (server_context(AUTOMATED_BATCH_PROCESSING), 0)):
            with self.subTest(shown=shown):
                frappe.clear_messages()
                with context:
                    batch = frappe.get_doc("Direct Debit Batch", name).save()
                self.assertEqual(batch.validation_status, "Warnings")
                messages = [m for m in frappe.get_message_log() if "will not be in the SEPA file" in m.message]
                self.assertEqual(len(messages), shown, messages)

    def test_the_submit_makes_the_file_without_the_row(self):
        ended, fresh, name = self._draft_of_two_4905("Expired")
        frappe.get_doc("Direct Debit Batch", name).submit()
        self.assertEqual(self._row_4741(name, ended).status, "Failed")
        self.assertEqual(self._row_4741(name, fresh).status, "Pending")
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "total_amount"), 25)

    def test_the_date_of_the_batch_decides_for_the_file(self):
        """The batch is for six days from now: a mandate that ends that day is in, a day earlier is not."""
        ended, last_day, name = self._draft_of_two_4905()
        end_mandate_4905(ended["mandate"].name, 5)
        end_mandate_4905(last_day["mandate"].name, 6)
        with patch(XML_GENERATION_4741):
            frappe.get_doc("Direct Debit Batch", name).submit()
        self.assertEqual(
            list(self._generate_4741(name)[1]), [build_end_to_end_id(last_day["invoice"].name)]
        )

    def test_a_batch_with_only_such_a_row_says_why_there_is_no_file(self):
        chain = self._chain_4741("Alone")
        batch = self._another_batch_4741(chain, 25, submit=False)
        end_mandate_4905(chain["mandate"].name, status="Expired")
        with self.assertRaisesRegex(frappe.ValidationError, self._reason_4905(chain)):
            frappe.get_doc("Direct Debit Batch", batch.name).submit()

    def test_a_refill_looks_at_the_date_of_the_batch(self):
        """The batch is for six days from now."""
        chain = self._chain_4741("Refill")
        batch = self._another_batch_4741(chain, 25, submit=False)
        row = batch.invoices[0]
        end_mandate_4905(chain["mandate"].name, 5)
        with self.assertRaisesRegex(frappe.ValidationError, "no single active SEPA mandate"):
            dd_batch_api._refill_row_from_active_mandate(row)
        end_mandate_4905(chain["mandate"].name, 6)
        dd_batch_api._refill_row_from_active_mandate(row)

    def test_the_approval_goes_on_and_warns(self):
        for status in STATUSES:
            with self.subTest(status):
                ended, fresh, name = self._draft_of_two_4905(status)
                result = validate_batch_for_approval(name)
                self.assertTrue(result["valid"], result)
                self.assertTrue([w for w in result["warnings"] if self._reason_4905(ended) in w], result)
                end_mandate_4905(fresh["mandate"].name, status=status)
                self.assertFalse(validate_batch_for_approval(name)["valid"], "nothing is left to collect")


class TestFileTheBankMayHave4905(EndedMandateBase4905):
    """The mandate ends after the file was made. The bank may collect it, so all that follows must work."""

    def _sent_4905(self, status):
        ended, fresh, name = self._draft_of_two_4905()
        with patch(XML_GENERATION_4741):
            frappe.get_doc("Direct Debit Batch", name).submit()
        first = self._generate_4741(name)
        self.assertEqual(first[0], "50.00")
        end_mandate_4905(ended["mandate"].name, status=status)
        return ended, name, first

    def test_the_same_file_again(self):
        for status in STATUSES:
            with self.subTest(status):
                _ended, name, first = self._sent_4905(status)
                self.assertEqual(self._rebuilt_4741(name), first)

    def test_the_approval_does_not_say_that_a_row_in_the_file_is_left_out(self):
        _ended, name, _first = self._sent_4905("Expired")
        result = validate_batch_for_approval(name)
        self.assertFalse([w for w in result["warnings"] if "will not be collected" in w], result)

    def test_paid_and_then_returned(self):
        ended, name, _first = self._sent_4905("Expired")
        self.assertEqual(mark_invoices_as_paid(name), 2)
        self.assertEqual(self._invoice_state_4741(ended)[1], 0.0)
        self._return_4741(ended, 25.0)
        self.assertEqual(self._invoice_state_4741(ended)[1], 25.0)

    def test_rollback(self):
        _ended, name, _first = self._sent_4905("Expired")
        mark_invoices_as_paid(name)
        self.assertTrue(self._rollback_4741(name)["success"])

    def test_cancel(self):
        _ended, name, _first = self._sent_4905("Expired")
        frappe.get_doc("Direct Debit Batch", name).cancel()
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", name, "docstatus"), 2)

    def test_a_draft_that_already_has_its_file_can_be_saved_and_submitted(self):
        for status in STATUSES:
            with self.subTest(status):
                ended, _fresh, name = self._draft_of_two_4905()
                first = self._generate_4741(name)
                end_mandate_4905(ended["mandate"].name, status=status)
                # No warning that the row will not be in the file: it is.
                saved = frappe.get_doc("Direct Debit Batch", name).save()
                self.assertEqual(saved.validation_status, "Passed", saved.validation_warnings)
                frappe.get_doc("Direct Debit Batch", name).submit()
                self.assertEqual(self._row_4741(name, ended).status, "Pending")
                self.assertEqual(self._stored_4741(name), first)

    def test_a_row_with_another_members_expired_mandate_is_refused(self):
        """Expired mandates now count for the check on whose mandate it is (#3048)."""
        ended, _fresh, name = self._draft_of_two_4905("Expired")
        frappe.db.set_value("SEPA Mandate", ended["mandate"].name, "iban", "NL91ABNA0417164300")
        with self.assertRaisesRegex(frappe.ValidationError, "does not match the IBAN"):
            frappe.get_doc("Direct Debit Batch", name).save()


class TestRetry4905(RetryNowBase4659):
    def _ended_record_4905(self, days):
        rec = self._due_record_4659()
        end_mandate_4905(frappe.db.get_value("SEPA Mandate", {"member": self.member.name}), days)
        return rec

    def _assert_left_out_4905(self, rec):
        self.assertEqual((rec.status, self._batches_4659()), ("Failed", {}))
        comments = frappe.get_all(
            "Comment",
            {"reference_doctype": rec.doctype, "reference_name": rec.name, "comment_type": "Comment"},
            pluck="content",
        )
        ended_on = formatdate(add_days(today(), -1))
        self.assertTrue([c for c in comments if f"ended on {ended_on}" in c], comments)

    def test_retry_now(self):
        rec = self._ended_record_4905(-1)
        result = self._press_retry_now(rec)
        self._assert_not_retried(result, "RETRY_NO_MANDATE", "ended on", "Failed")
        self._assert_left_out_4905(rec)

    def test_the_daily_run(self):
        rec = self._ended_record_4905(-1)
        payment_retry.execute_scheduled_payment_retries()
        rec.reload()
        self._assert_left_out_4905(rec)

    def test_on_its_last_day_it_is_collected(self):
        rec = self._ended_record_4905(0)
        self.assertIs(self._press_retry_now(rec)["success"], True)
        self.assertEqual(list(self._batches_4659().values()), [1])
        self.assertEqual(getdate(rec.last_retry_date), getdate(today()))
