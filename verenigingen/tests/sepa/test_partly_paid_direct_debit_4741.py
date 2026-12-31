"""Direct debit collects the REMAINDER of a partly paid invoice (#4741, #4725, #4718).

Maintainer ruling 2026-12-24: the remainder is collected, and the full amount is never debited
again. Every partly paid state here comes from a real submitted Payment Entry.
"""

from decimal import Decimal
from unittest.mock import patch
from xml.etree import ElementTree

import frappe
from frappe.utils import add_days, flt, getdate, today

from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup
from verenigingen.tests.payment.sepa_batch_loader_test_helpers import free_batch_date_for_create
from verenigingen.tests.payment.test_batch_one_row_per_invoice import TwoActiveMembershipsFixture
from verenigingen.tests.support.batcher_commit_release import ReleasesWhatTheBatcherCommitted
from verenigingen.tests.support.sepa_test_configuration import (
    apply_sepa_test_configuration,
    sepa_test_field_values,
)
from verenigingen.tests.utils.force_delete import force_delete
from verenigingen.verenigingen_payments.api import dd_batch_optimizer, sepa_batch_ui, sepa_batch_ui_secure
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)
from verenigingen.verenigingen_payments.services.batch_processing_service import BatchProcessingService
from verenigingen.verenigingen_payments.services.payment import payment_entry_service
from verenigingen.verenigingen_payments.services.sepa_batch_processor import SEPABatchProcessor
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter
from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import mark_payment_successful
from verenigingen.verenigingen_payments.utils.payment_retry import execute_payment_retry
from verenigingen.verenigingen_payments.utils.sepa_conflict_detector import SEPAConflictDetector
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id
from verenigingen.verenigingen_payments.utils.sepa_race_condition_manager import SEPABatchRaceConditionManager
from verenigingen.verenigingen_payments.utils.sepa_rollback_manager import initiate_sepa_batch_rollback

XML_GENERATION_4741 = (
    "verenigingen.verenigingen_payments.services.sepa_xml_generation_service."
    "sepa_xml_service.generate_sepa_xml_for_batch"
)
PAIN008 = "{urn:iso:std:iso:20022:tech:xsd:pain.008.001.08}"


class PartlyPaidBase4741(ReleasesWhatTheBatcherCommitted, TwoActiveMembershipsFixture):
    """A batchable member with one invoice of 25.00, of which any part can be paid by bank transfer."""

    def setUp(self):
        # The batcher commits, so its fixture's jobs would reach a live worker and race the teardown.
        queue = patch("frappe.enqueue")
        queue.start()
        self.addCleanup(queue.stop)
        self._customers_4741 = []
        super().setUp()
        self.expectErrorLog("Fiscal Year Auto-Creation Error")

    def _release_committed_batches(self):
        """Payment Entries first: the drain meets them after their Customer is gone, and then cannot."""
        for name, docstatus in frappe.get_all(
            "Payment Entry",
            filters={"party": ["in", self._customers_4741 or [""]]},
            fields=["name", "docstatus"],
            as_list=True,
        ):
            if docstatus == 1:
                frappe.get_doc("Payment Entry", name).cancel()
            force_delete("Payment Entry", name)
        for name in frappe.get_all(
            "File",
            filters={
                "attached_to_doctype": "Direct Debit Batch",
                "creation": [">=", self._batcher_window_start],
            },
            pluck="name",
        ):
            force_delete("File", name)
        self._release_batch_records_4741()
        super()._release_committed_batches()

    def _release_batch_records_4741(self):
        """The upload log refuses a normal delete, and the rollback tables have no DocType."""
        batches = frappe.get_all(
            "Direct Debit Batch", filters={"creation": [">=", self._batcher_window_start]}, pluck="name"
        ) or [""]
        frappe.db.delete("SEPA Batch Upload Log", {"batch_name": ["in", batches]})
        for table in ("Compensation_Transaction", "Rollback_Audit", "Rollback_Operation"):
            frappe.db.sql(
                f"""DELETE FROM `tabSEPA_{table}` WHERE operation_id IN (
                    SELECT operation_id FROM `tabSEPA_Rollback_Operation` WHERE batch_name IN %s)""",
                (tuple(batches),),
            )

    def _chain_4741(self, first_name, paid=0, overdue=False):
        chain = self._build_chain(first_name)
        self._customers_4741.append(chain["invoice"].customer)
        invoice = chain["invoice"]
        if overdue:
            # Backdated in the database: only the due date matters to ERPNext's Overdue rule.
            past = add_days(today(), -10)
            frappe.db.set_value("Sales Invoice", invoice.name, {"posting_date": past, "due_date": past})
            frappe.db.set_value("Payment Schedule", {"parent": invoice.name}, "due_date", past)
        if paid:
            self._pay_4741(invoice.name, paid)
        invoice.reload()
        return chain

    def _pay_4741(self, invoice_name, amount):
        entry = payment_entry_service.create_payment_entry_from_invoice(
            invoice_name=invoice_name,
            amount=Decimal(str(amount)),
            posting_date=getdate(today()),
            reference_no=f"BANK-{frappe.generate_hash(length=8)}",
            reference_date=getdate(today()),
            mode_of_payment="Bank Transfer",
        )
        self.assertEqual(entry.docstatus, 1)
        return entry

    def _invoice_state_4741(self, chain):
        status, outstanding = frappe.db.get_value(
            "Sales Invoice", chain["invoice"].name, ["status", "outstanding_amount"]
        )
        return status, flt(outstanding, 2)

    def _row_4741(self, batch_name, chain):
        return frappe.db.get_value(
            "Direct Debit Batch Invoice",
            {"parent": batch_name, "invoice": chain["invoice"].name},
            ["name", "amount", "status", "result_message"],
            as_dict=True,
        )

    def _usage_amounts_4741(self, chain):
        return frappe.get_all(
            "SEPA Mandate Usage", filters={"reference_name": chain["invoice"].name}, pluck="amount"
        )

    def _assert_row_and_usage_4741(self, batch_name, chain, amount):
        row = self._row_4741(batch_name, chain)
        self.assertIsNotNone(row, "the invoice is not in the batch")
        self.assertEqual(flt(row.amount, 2), amount)
        self.assertEqual([flt(a, 2) for a in self._usage_amounts_4741(chain)], [amount])

    def _monthly_batch_4741(self):
        processor = SEPABatchProcessor()
        select = processor.get_existing_unpaid_sepa_invoices
        # The real selection, offered only this test's invoices, as in _optimizer_batches_4741.
        processor.get_existing_unpaid_sepa_invoices = lambda collection_date: [
            row for row in select(collection_date) if row["customer"] in self._customers_4741
        ]
        batch = processor.create_dues_collection_batch(today(), verify_invoicing=False)
        self.assertIsNotNone(batch, "the monthly job made no batch")
        return batch

    def _optimizer_batches_4741(self):
        """The real optimizer, offered only this test's invoices: another module may have left its own."""
        select = dd_batch_optimizer.get_eligible_invoices_for_batching
        with patch.object(
            dd_batch_optimizer,
            "get_eligible_invoices_for_batching",
            lambda: [row for row in select() if row["customer"] in self._customers_4741],
        ):
            result = dd_batch_optimizer.create_optimal_batches(
                target_date=today(), config={"min_invoices_per_batch": 1}
            )
        self.assertIs(result["success"], True, result)
        return result["batch_names"]

    def _submitted_batch_4741(self, *chains):
        """A batch of these invoices as the optimizer makes it, submitted with its file marked present."""
        (name,) = self._optimizer_batches_4741()
        batch = frappe.get_doc("Direct Debit Batch", name)
        self.assertEqual({r.invoice for r in batch.invoices}, {c["invoice"].name for c in chains})
        batch.db_set("sepa_file_generated", 1)
        batch.save()
        batch.submit()
        return batch

    def _create_payload_4741(self, chain, amount):
        return {
            "batch_date": str(free_batch_date_for_create()),
            "batch_type": "CORE",
            "invoice_list": [
                {
                    "invoice": chain["invoice"].name,
                    "amount": amount,
                    "iban": chain["mandate"].iban.replace(" ", ""),
                    "member_name": chain["member"].full_name,
                    "mandate_reference": chain["mandate"].mandate_id,
                    "currency": "EUR",
                }
            ],
        }

    def _booked_4741(self, batch_name, chain):
        """What Payment Entries of this batch allocated to the invoice."""
        entries = frappe.get_all(
            "Payment Entry", filters={"reference_no": batch_name, "docstatus": 1}, pluck="name"
        )
        rows = frappe.get_all(
            "Payment Entry Reference",
            filters={"parent": ["in", entries or [""]], "reference_name": chain["invoice"].name},
            pluck="allocated_amount",
        )
        return [flt(a, 2) for a in rows]


class ConfiguredBase4741(PartlyPaidBase4741):
    """With the SEPA settings a real pain.008 needs. No file leaves the site."""

    @classmethod
    def setUpClass(cls):
        backup = CommittingSingletonBackup(*sepa_test_field_values(""))
        backup.backup()
        # Registered first, so it runs after the framework's own rollback.
        cls.addClassCleanup(backup.restore)
        super().setUpClass()

    def setUp(self):
        super().setUp()
        apply_sepa_test_configuration()

    def _instructed_4741(self, batch):
        return self._amounts_in_4741(
            SEPAXMLAdapter().generate_xml_for_batch(batch, "MSG-4741", "PMT-4741", dry_run=True)
        )

    def _amounts_in_4741(self, xml):
        """(control sum, {EndToEndId: InstdAmt}) of a pain.008."""
        root = ElementTree.fromstring(xml)
        control_sum = root.find(f".//{PAIN008}GrpHdr/{PAIN008}CtrlSum").text
        return control_sum, {
            tx.find(f".//{PAIN008}EndToEndId").text: tx.find(f"{PAIN008}InstdAmt").text
            for tx in root.iter(f"{PAIN008}DrctDbtTxInf")
        }

    def _deferred_batch_4741(self):
        """Submitted by someone who may not generate the file; then one invoice is part-paid."""
        stale, control = self._chain_4741("StaleAtFile"), self._chain_4741("FreshAtFile")
        (name,) = self._optimizer_batches_4741()
        batch = frappe.get_doc("Direct Debit Batch", name)
        with patch(XML_GENERATION_4741):
            batch.submit()
        self._pay_4741(stale["invoice"].name, 10)
        return stale, control, frappe.get_doc("Direct Debit Batch", name)


class TestRowAmountIsTheOutstanding4725(PartlyPaidBase4741):
    """#4725: every path that creates a batch writes what is still owed, not the invoice total."""

    def test_monthly_job(self):
        part = self._chain_4741("PartMonthly", paid=10, overdue=True)
        full = self._chain_4741("FullMonthly", overdue=True)
        self.assertEqual(self._invoice_state_4741(part), ("Overdue", 15.0))
        batch = self._monthly_batch_4741()
        self._assert_row_and_usage_4741(batch.name, part, 15.0)
        self._assert_row_and_usage_4741(batch.name, full, 25.0)
        self.assertEqual(
            flt(frappe.db.get_value("Direct Debit Batch", batch.name, "total_amount"), 2),
            flt(sum(r.amount for r in batch.invoices), 2),
        )

    def test_monthly_job_when_the_bulk_lookup_fails(self):
        """The fallback writes its rows from the selection query itself."""
        part = self._chain_4741("PartFallback", paid=10, overdue=True)
        full = self._chain_4741("FullFallback", overdue=True)
        processor = SEPABatchProcessor()
        rows = [
            r
            for r in processor.get_existing_unpaid_sepa_invoices(today())
            if r["name"] in (part["invoice"].name, full["invoice"].name)
        ]
        batch = processor.create_batch_from_invoices(rows, today())
        processor._add_invoices_to_batch_fallback(batch, rows)
        self.assertEqual(
            {r.invoice: flt(r.amount, 2) for r in batch.invoices},
            {part["invoice"].name: 15.0, full["invoice"].name: 25.0},
        )

    def test_monthly_job_row_built_from_one_schedule(self):
        part = self._chain_4741("PartSchedule", paid=10, overdue=True)
        processor = SEPABatchProcessor()
        batch = processor.create_batch_document([], today())
        schedule = frappe.get_doc("Membership Dues Schedule", part["schedule"].name)
        processor.add_invoice_to_batch(batch, part["invoice"], schedule)
        self.assertEqual([flt(r.amount, 2) for r in batch.invoices], [15.0])
        self.assertEqual([flt(a, 2) for a in self._usage_amounts_4741(part)], [15.0])

    def test_optimizer(self):
        part = self._chain_4741("PartOptimizer", paid=10, overdue=True)
        full = self._chain_4741("FullOptimizer", overdue=True)
        names = self._optimizer_batches_4741()
        for chain, amount in ((part, 15.0), (full, 25.0)):
            batch_name = frappe.db.get_value(
                "Direct Debit Batch Invoice",
                {"invoice": chain["invoice"].name, "parent": ["in", names]},
                "parent",
            )
            self._assert_row_and_usage_4741(batch_name, chain, amount)


class TestMarkedAsPaidReportsADifference4718(PartlyPaidBase4741):
    """#4718: the file asked for the row amount, the books get the live outstanding. The booking stays
    as it was; the difference is told to whoever marks the batch and stays readable on the batch."""

    LOG_TITLE = "SEPA Batch - Debited And Booked Amounts Differ"

    def setUp(self):
        super().setUp()
        self._since_4718 = frappe.utils.now()
        frappe.clear_messages()

    def _reports_4718(self, batch_name, chain):
        """Every place staff can read about this invoice: on screen, batch log, row, Error Log.

        These batches have no file. That notice (#4900) is not a difference, so it is not counted.
        """
        invoice = chain["invoice"].name
        no_file = "it was not checked that the file asks"
        batch_log = frappe.db.get_value("Direct Debit Batch", batch_name, "batch_log") or ""
        return {
            "screen": [
                m["message"]
                for m in frappe.get_message_log()
                if invoice in m["message"] and no_file not in m["message"]
            ],
            "batch_log": [
                line for line in batch_log.splitlines() if invoice in line and no_file not in line
            ],
            "row": self._row_4741(batch_name, chain).result_message,
            "error_log": [
                e
                for e in frappe.get_all(
                    "Error Log",
                    filters={"method": self.LOG_TITLE, "creation": [">=", self._since_4718]},
                    pluck="error",
                )
                if invoice in e
            ],
        }

    def _assert_reported_4718(self, batch_name, chain, *amounts):
        reports = self._reports_4718(batch_name, chain)
        for place in ("screen", "batch_log", "error_log"):
            self.assertEqual(len(reports[place]), 1, f"{place}: {reports[place]}")
            for amount in amounts:
                self.assertIn(amount, reports[place][0], place)
        for amount in amounts:
            self.assertIn(amount, reports["row"])

    def test_a_payment_after_the_batch_was_submitted(self):
        self.expectErrorLog(self.LOG_TITLE)
        chain, control = self._chain_4741("DiffLess"), self._chain_4741("DiffControl")
        batch = self._submitted_batch_4741(chain, control)
        self._pay_4741(chain["invoice"].name, 5)

        self.assertEqual(mark_invoices_as_paid(batch.name), 2)

        # Booked as before: the live outstanding, and the row is collected.
        self.assertEqual(self._booked_4741(batch.name, chain), [20.0])
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
        self.assertEqual(self._row_4741(batch.name, chain).status, "Successful")
        self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "status"), "Processed")
        self._assert_reported_4718(batch.name, chain, "25.00", "20.00", "5.00")

        # Control: the untouched invoice of the same batch is not mentioned anywhere.
        quiet = self._reports_4718(batch.name, control)
        self.assertEqual((quiet["screen"], quiet["batch_log"], quiet["error_log"]), ([], [], []))
        self.assertRegex(quiet["row"], r"^Payment entry \S+ created$")

    def test_a_second_click_does_not_report_again(self):
        self.expectErrorLog(self.LOG_TITLE)
        chain = self._chain_4741("DiffTwice")
        batch = self._submitted_batch_4741(chain)
        self._pay_4741(chain["invoice"].name, 5)
        mark_invoices_as_paid(batch.name)
        mark_invoices_as_paid(batch.name)
        self._assert_reported_4718(batch.name, chain, "25.00", "20.00")

    def test_a_payment_that_was_cancelled_after_the_batch_was_made(self):
        """The other direction: more is booked than the bank was asked for."""
        self.expectErrorLog(self.LOG_TITLE)
        chain = self._chain_4741("DiffMore", overdue=True)
        entry = self._pay_4741(chain["invoice"].name, 10)
        batch = self._submitted_batch_4741(chain)
        self.assertEqual(flt(batch.invoices[0].amount, 2), 15.0)
        frappe.get_doc("Payment Entry", entry.name).cancel()

        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertEqual(self._booked_4741(batch.name, chain), [25.0])
        self._assert_reported_4718(batch.name, chain, "15.00", "25.00", "10.00")

    def test_an_invoice_paid_in_full_after_the_batch_was_submitted(self):
        """Nothing can be booked (as before), so the whole debit is the difference."""
        self.expectErrorLog(self.LOG_TITLE, "SEPA Direct Debit Payment Error")
        chain = self._chain_4741("DiffAll")
        batch = self._submitted_batch_4741(chain)
        self._pay_4741(chain["invoice"].name, 25)

        self.assertEqual(mark_invoices_as_paid(batch.name), 0)
        self.assertEqual(self._booked_4741(batch.name, chain), [])
        self.assertEqual(self._row_4741(batch.name, chain).status, "Failed")
        self._assert_reported_4718(batch.name, chain, "25.00", "0.00")

    def test_an_ordinary_booking_failure_is_not_called_a_difference(self):
        self.expectErrorLog("SEPA Direct Debit Payment Error")
        chain = self._chain_4741("DiffNone")
        batch = self._submitted_batch_4741(chain)
        # Mock justified: injects a booking failure while the amounts agree.
        with patch.object(
            BatchProcessingService, "_create_payment_entry_for_invoice", side_effect=ValueError("probe")
        ):
            self.assertEqual(mark_invoices_as_paid(batch.name), 0)
        reports = self._reports_4718(batch.name, chain)
        self.assertEqual(
            reports, {"screen": [], "batch_log": [], "error_log": [], "row": "Error: probe"}
        )


class TestPartlyPaidIsAccepted4741(PartlyPaidBase4741):
    """#4741: a "Partly Paid" invoice goes through every step before the bank, for 15.00 only."""

    def setUp(self):
        super().setUp()
        self.chain = self._chain_4741("PartlyPaid", paid=10)
        self.name = self.chain["invoice"].name
        self.assertEqual(self._invoice_state_4741(self.chain), ("Partly Paid", 15.0))

    def test_monthly_job(self):
        batch = self._monthly_batch_4741()
        self._assert_row_and_usage_4741(batch.name, self.chain, 15.0)

    def test_optimizer(self):
        (batch_name,) = self._optimizer_batches_4741()
        self._assert_row_and_usage_4741(batch_name, self.chain, 15.0)

    def test_the_form_picker_and_its_secure_twin(self):
        for load in (sepa_batch_ui.load_unpaid_invoices, sepa_batch_ui_secure.load_unpaid_invoices_secure):
            with self.subTest(load=load.__name__):
                rows = load(date_range="all", membership_type=self._membership_type(self.chain))
                self.assertEqual([(r["invoice"], flt(r["amount"], 2)) for r in rows], [(self.name, 15.0)])
        info = sepa_batch_ui.get_invoice_mandate_info(self.name)
        self.assertEqual(info["mandate_reference"], self.chain["mandate"].mandate_id)

    def _assert_created_for_the_remainder_4741(self, create):
        refused = create(**self._create_payload_4741(self.chain, 25.0))
        self.assertIs(refused["success"], False)
        self.assertIn("Amount mismatch", " ".join(refused["errors"]))
        created = create(**self._create_payload_4741(self.chain, 15.0))
        self.assertIs(created["success"], True, created)
        self.assertEqual(flt(self._row_4741(created["batch_name"], self.chain).amount, 2), 15.0)

    def test_manual_create(self):
        self._assert_created_for_the_remainder_4741(sepa_batch_ui.create_sepa_batch_validated)

    def test_manual_create_secure_twin(self):
        self._assert_created_for_the_remainder_4741(sepa_batch_ui_secure.create_sepa_batch_validated_secure)

    def test_create_under_lock_and_conflict_check(self):
        manager = SEPABatchRaceConditionManager()
        locked = manager._lock_invoices_for_processing([self.name])
        for amount, accepted in ((15.0, True), (25.0, False)):
            with self.subTest(amount=amount):
                request = [{"invoice": self.name, "amount": amount}]
                result = manager._validate_invoice_availability(locked, {"invoice_list": request})
                self.assertIs(result["valid"], accepted, result)
                conflicts = SEPAConflictDetector()._detect_amount_conflicts(request)
                self.assertEqual(
                    [c.conflict_type for c in conflicts], [] if accepted else ["amount_mismatch"]
                )

    def test_the_banks_acceptance_is_noted_on_the_invoice(self):
        mark_payment_successful(build_end_to_end_id(self.name))
        self.assertTrue(
            frappe.db.exists(
                "Comment", {"reference_name": self.name, "content": ["like", "%accepted by bank%"]}
            )
        )

    def test_the_eligibility_checks_look_at_it(self):
        """Without a mandate it cannot be collected, and both staff checks must say so."""
        from verenigingen.api.dues_invoice_workflow import validate_sepa_eligibility

        # Shortcut: status written directly, to leave the member without a usable mandate.
        frappe.db.set_value(
            "SEPA Mandate", self.chain["mandate"].name, {"status": "Cancelled", "is_active": 0}
        )
        pending = dd_batch_optimizer.validate_all_pending_invoices()
        self.assertIn(self.name, [row["invoice"] for row in pending["missing_mandates"]])
        checked = validate_sepa_eligibility()["data"]
        self.assertIn(self.name, [row["invoice"] for row in checked["ineligible_invoices"]])


class TestAStaleRowNeverCollectsTheFullAmount4741(PartlyPaidBase4741):
    """A draft row of 25.00 whose invoice is then paid 10.00 must not reach the bank as 25.00."""

    def _draft_with_stale_row_4741(self, first_name, overdue=False):
        chain = self._chain_4741(first_name, overdue=overdue)
        (name,) = self._optimizer_batches_4741()
        self._pay_4741(chain["invoice"].name, 10)
        return chain, frappe.get_doc("Direct Debit Batch", name)

    def test_the_submit_is_refused_until_the_row_is_corrected(self):
        for overdue in (False, True):
            with self.subTest(overdue=overdue), patch(XML_GENERATION_4741):
                chain, batch = self._draft_with_stale_row_4741(f"Stale{overdue}", overdue=overdue)
                with self.assertRaises(frappe.ValidationError) as refused:
                    batch.submit()
                for fact in (chain["invoice"].name, "25.00", "15.00"):
                    self.assertIn(fact, str(refused.exception))
                self.assertEqual(frappe.db.get_value("Direct Debit Batch", batch.name, "docstatus"), 0)

                batch.reload()
                batch.invoices[0].amount = 15
                batch.submit()
                self.assertEqual(batch.docstatus, 1)

    def test_collecting_less_than_the_remainder_is_allowed(self):
        self.expectErrorLog("SEPA Batch - Debited And Booked Amounts Differ")
        chain, batch = self._draft_with_stale_row_4741("StaleLess")
        batch.invoices[0].amount = 12
        with patch(XML_GENERATION_4741):
            batch.submit()
        batch.db_set("sepa_file_generated", 1)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        # Booked as before (#4718): what is owed, with the difference reported.
        self.assertEqual(self._booked_4741(batch.name, chain), [15.0])
        self.assertIn("collects 12.00, but 15.00", self._row_4741(batch.name, chain).result_message)

    def test_a_draft_whose_file_exists_can_still_be_submitted(self):
        """Its file may be at the bank already: refusing would keep the collection out of the books."""
        _chain, batch = self._draft_with_stale_row_4741("StaleFile")
        batch.db_set("sepa_file_generated", 1)
        batch.submit()
        self.assertEqual(batch.docstatus, 1)


class TestRetryOfAPartlyPaidInvoice4741(PartlyPaidBase4741):
    """#4741: the retry collects the remainder, and only a full payment resolves it."""

    def _retry_4741(self, chain):
        retry = frappe.new_doc("SEPA Payment Retry")
        retry.update(
            {
                "invoice": chain["invoice"].name,
                "member": chain["member"].name,
                "membership": chain["membership"].name,
                "original_amount": chain["invoice"].outstanding_amount,
                "status": "Scheduled",
                "retry_count": 1,
                "next_retry_date": today(),
            }
        )
        retry.insert()
        return retry

    def _status_4741(self, retry):
        return frappe.db.get_value("SEPA Payment Retry", retry.name, "status")

    def test_a_partial_payment_leaves_the_retry_open_and_the_rest_is_collected(self):
        chain = self._chain_4741("RetryPart")
        retry = self._retry_4741(chain)
        self._pay_4741(chain["invoice"].name, 10)
        self.assertEqual(self._invoice_state_4741(chain), ("Partly Paid", 15.0))
        self.assertEqual(self._status_4741(retry), "Scheduled")

        with patch(XML_GENERATION_4741):
            result = execute_payment_retry(retry_record=retry.name)
        self.assertIs(result["success"], True, result)
        self.assertEqual(flt(self._row_4741(result["data"]["batch"], chain).amount, 2), 15.0)
        self.assertEqual(self._status_4741(retry), "Retried")

    def test_the_payment_that_settles_the_invoice_resolves_the_retry(self):
        for amounts in ((25,), (10, 15)):
            with self.subTest(amounts=amounts):
                chain = self._chain_4741(f"RetryFull{len(amounts)}")
                retry = self._retry_4741(chain)
                for amount in amounts:
                    self.assertEqual(self._status_4741(retry), "Scheduled")
                    self._pay_4741(chain["invoice"].name, amount)
                self.assertEqual(self._status_4741(retry), "Resolved")
                retry.reload()
                self.assertEqual([r.reason_code for r in retry.retry_log], ["SUCCESS"])


class TestRollbackKeepsTheMembersOwnPayment4741(PartlyPaidBase4741):
    def test_only_the_batchs_payment_entry_is_cancelled(self):
        """Cancelling the member's own 10.00 too would make the next batch collect 25.00."""
        chain = self._chain_4741("RollbackOwn")
        own = self._pay_4741(chain["invoice"].name, 10)
        batch = self._submitted_batch_4741(chain)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))

        result = initiate_sepa_batch_rollback(batch.name, "technical_error", "full_batch")
        self.assertIs(result["success"], True, result)
        self.assertEqual(self._booked_4741(batch.name, chain), [])
        self.assertEqual(frappe.db.get_value("Payment Entry", own.name, "docstatus"), 1)
        self.assertEqual(self._invoice_state_4741(chain)[1], 15.0)

        (again,) = self._optimizer_batches_4741()
        self.assertEqual(flt(self._row_4741(again, chain).amount, 2), 15.0)


class TestFileOfAPartlyPaidInvoice4741(ConfiguredBase4741):
    """The real pain.008, built in memory only (dry run: nothing written, nothing sent)."""

    def test_from_partial_payment_to_paid_invoice(self):
        """25.00 invoiced, 10.00 paid: row 15.00, InstdAmt 15.00, 15.00 booked, invoice Paid."""
        chain = self._chain_4741("EndToEnd", paid=10)
        self.assertEqual(self._invoice_state_4741(chain), ("Partly Paid", 15.0))
        batch = self._monthly_batch_4741()
        self._assert_row_and_usage_4741(batch.name, chain, 15.0)

        with patch(XML_GENERATION_4741) as generate:
            batch.submit()
        generate.assert_called_once()
        control_sum, instructed = self._instructed_4741(batch)
        self.assertEqual(control_sum, "15.00")
        self.assertEqual(instructed, {build_end_to_end_id(chain["invoice"].name): "15.00"})
        batch.db_set("sepa_file_generated", 1)  # what the patched generator would have recorded

        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        self.assertEqual(self._booked_4741(batch.name, chain), [15.0])
        self.assertEqual(self._invoice_state_4741(chain), ("Paid", 0.0))
        self.assertNotIn("Settle the difference", self._row_4741(batch.name, chain).result_message)

    def test_a_first_file_leaves_out_a_row_above_the_remainder(self):
        stale, control, batch = self._deferred_batch_4741()
        self.expectErrorLog("SEPA XML Adapter - Transaction Build Error")
        # Mock justified: the alert would be an e-mail; the file itself is built for real, in memory.
        with patch.object(SEPAXMLAdapter, "_send_validation_alert"):
            xml = SEPAXMLAdapter().generate_xml_for_batch(batch, "MSG-4741", "PMT-4741")
        self.assertEqual(
            self._amounts_in_4741(xml), ("25.00", {build_end_to_end_id(control["invoice"].name): "25.00"})
        )
        row = self._row_4741(batch.name, stale)
        self.assertEqual(row.status, "Failed")
        self.assertIn("only 15.00 is still owed", row.result_message)

        # The form offers the remainder for another batch. (The two scheduled jobs do not while this
        # batch exists: they skip every invoice that has a row in a live batch.)
        rows = sepa_batch_ui.load_unpaid_invoices(date_range="all", limit=1000)
        offered = {r["invoice"]: flt(r["amount"], 2) for r in rows}
        self.assertEqual(offered.get(stale["invoice"].name), 15.0)
        self.assertNotIn(control["invoice"].name, offered)
