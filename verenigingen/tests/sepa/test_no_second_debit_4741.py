"""A partly paid invoice is never debited twice (#4741).

Around the collection of a remainder: a rebuilt file, a second batch, a copied batch and a bank
transfer. Amounts: 25.00 invoiced, 10.00 paid by the member, 15.00 left.
"""

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, today
from MySQLdb import ProgrammingError
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import (
    XML_GENERATION_4741,
    ConfiguredBase4741,
    PartlyPaidBase4741,
)
from verenigingen.tests.support.invoice_payments import receive_against_invoice
from verenigingen.tests.support.sepa_test_company import get_eur_bank_account
from verenigingen.utils.status_transition_guard import AUTOMATED_BATCH_PROCESSING, server_context
from verenigingen.verenigingen_payments.api import dd_batch_optimizer, sepa_batch_ui
from verenigingen.verenigingen_payments.api.dd_batch_workflow_controller import trigger_sepa_generation
from verenigingen.verenigingen_payments.api.sepa_reconciliation import process_individual_return
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter
from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
    PaymentReconciliationManager,
)
from verenigingen.verenigingen_payments.utils.collection_rows import InvoiceInAnotherOpenBatch
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE, row_left_out_of_file
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id
from verenigingen.verenigingen_payments.utils.sepa_rollback_manager import initiate_sepa_batch_rollback

BUILD_ERROR = "SEPA XML Adapter - Transaction Build Error"


class SecondDebitBase4741(ConfiguredBase4741):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # What receive_against_invoice reads. Here and not in a test: it commits.
        get_eur_bank_account()

    def setUp(self):
        super().setUp()
        self.expectErrorLog(BUILD_ERROR)
        # Mock justified: the alert would be an e-mail.
        alert = patch.object(SEPAXMLAdapter, "_send_validation_alert")
        alert.start()
        self.addCleanup(alert.stop)

    def _create_stored_rows_4887(self):
        """Store the rows made so far: for a second connection, or as a step of the upload that commits."""
        frappe.db.commit()

    def _generate_4741(self, batch_name):
        """The real generation, file and all. Returns (control sum, {EndToEndId: InstdAmt})."""
        url = frappe.get_doc("Direct Debit Batch", batch_name).generate_sepa_xml()
        content = frappe.get_doc("File", {"file_url": url}).get_content()
        return self._amounts_in_4741(content.decode() if isinstance(content, bytes) else content)

    @contextmanager
    def _before_1222_4741(self):
        """Batches saved or submitted before #1222, when two of them could hold one invoice.

        Shortcut: the existing rows are cancelled meanwhile. The check on save skips such a row, and
        the check when the file is made does not."""
        row = "Direct Debit Batch Invoice"
        invoices = frappe.get_all("Sales Invoice", {"customer": ["in", self._customers_4741]}, pluck="name")
        hidden = frappe.get_all(
            row, {"invoice": ["in", invoices], "docstatus": ["!=", 2]}, ["name", "docstatus"]
        )
        for r in hidden:
            frappe.db.set_value(row, r.name, "docstatus", 2, update_modified=False)
        yield
        for r in hidden:
            if frappe.db.get_value(row, r.name, "docstatus") == 2:  # not submitted meanwhile
                frappe.db.set_value(row, r.name, "docstatus", r.docstatus, update_modified=False)

    def _another_batch_4741(self, chain, amount, invoice=None, submit=True):
        """What staff make with the form: a batch of one row. Its file is marked present on submit."""
        batch = frappe.new_doc("Direct Debit Batch")
        batch.update({"batch_date": add_days(today(), 6), "batch_description": "4741", "currency": "EUR"})
        batch.append(
            "invoices",
            {
                "invoice": invoice or chain["invoice"].name,
                "member": chain["member"].name,
                "member_name": chain["member"].full_name,
                "membership": chain["membership"].name,
                "amount": amount,
                "currency": "EUR",
                "iban": chain["mandate"].iban,
                "mandate_reference": chain["mandate"].mandate_id,
                "sequence_type": "FRST",
            },
        )
        # The sequence type is not the subject here; this context records it instead of refusing.
        with server_context(AUTOMATED_BATCH_PROCESSING):
            batch.insert()
            if submit:
                with patch(XML_GENERATION_4741):
                    batch.submit()
        if submit:
            batch.db_set("sepa_file_generated", 1)
        return batch

    def _second_draft_4741(self, chain, amount):
        with self._before_1222_4741():
            return self._another_batch_4741(chain, amount, submit=False)

    def _duplicate_4741(self, batch_name):
        """The form's Duplicate."""
        copy = frappe.copy_doc(frappe.get_doc("Direct Debit Batch", batch_name), ignore_no_copy=False)
        copy.docstatus = 0  # copy_doc clears it everywhere except in a test
        return copy

    def _rollback_4741(self, batch_name, scope="full_batch", invoices=None):
        return initiate_sepa_batch_rollback(batch_name, "technical_error", scope, affected_invoices=invoices)

    def _return_4741(self, chain, amount=15.0):
        return process_individual_return(
            {
                "member_reference": frappe.db.get_value("Member", chain["member"].name, "member_id"),
                "amount": amount,
                "return_reason": "Insufficient funds",
                "return_code": "AM04",
            }
        )

    def _second_invoice_4741(self, chain, total, paid=0):
        invoice = self.factory.create_test_sales_invoice(
            customer=chain["invoice"].customer, member=chain["member"].name, grand_total=total, submit=True
        )
        if paid:
            self._pay_4741(invoice.name, paid)
        return invoice

    def _bank_made_entry_4741(self, chain, amount, **fields):
        """As the bank matcher books it: the bank's own reference, no batch, only the mode of payment.

        ``fields`` are filled in before the submit, as staff would."""
        return receive_against_invoice(self, chain["invoice"].name, amount, "SEPA Direct Debit", **fields)[1]

    def _mark_collected_4741(self, batch):
        """Shortcut: the row status the bank reconciliation needs before it books an entry."""
        frappe.db.set_value("Direct Debit Batch Invoice", batch.invoices[0].name, "status", "Successful")

    def _docstatus_4741(self, entry_name):
        return frappe.db.get_value("Payment Entry", entry_name, "docstatus")

    def _cancel_entry_4741(self, entry_name):
        frappe.get_doc("Payment Entry", entry_name).cancel()

    def _unreconcile_entry_4741(self, entry_name):
        """ERPNext's "UnReconcile" button: the entry stays submitted and loses its invoice."""
        unreconcile = frappe.new_doc("Unreconcile Payment")
        unreconcile.update(
            {
                "company": frappe.db.get_value("Payment Entry", entry_name, "company"),
                "voucher_type": "Payment Entry",
                "voucher_no": entry_name,
            }
        )
        unreconcile.add_references()
        unreconcile.insert()
        unreconcile.submit()
        self.assertFalse(frappe.db.exists("Payment Entry Reference", {"parent": entry_name}))

    def _collected_by_hand_instead_4741(self, first_name, naming_field, undo):
        """Batch A booked 15.00, staff undid that entry, and the member then transferred 15.00.

        Returns (chain, batch A, the entry of the member's transfer)."""
        chain = self._chain_4741(first_name, paid=10)
        batch = self._another_batch_4741(chain, 15)
        self.assertEqual(mark_invoices_as_paid(batch.name), 1)
        (booked,) = frappe.get_all("Payment Entry", {"reference_no": batch.name, "docstatus": 1}, pluck="name")
        if naming_field != "reference_no":
            frappe.db.set_value("Payment Entry", booked, {"reference_no": "BANK-4741", naming_field: batch.name})
        undo(booked)
        self.assertEqual(self._row_4741(batch.name, chain).status, "Successful")
        return chain, batch, self._bank_made_entry_4741(chain, 15)

    def _left_out_4741(self):
        """The first file of batch A holds the control only; the stale row was left out of it."""
        stale, control, batch = self._deferred_batch_4741()
        first = self._generate_4741(batch.name)
        self.assertEqual(first, ("25.00", {build_end_to_end_id(control["invoice"].name): "25.00"}))
        return stale, control, batch, first

    def _stored_4741(self, batch_name):
        """(total, {EndToEndId: amount}) of the rows that the stored batch says are in its file."""
        batch = frappe.get_doc("Direct Debit Batch", batch_name)
        rows = [r for r in batch.invoices if not row_left_out_of_file(r.status, r.result_code)]
        self.assertEqual(batch.entry_count, len(rows))
        return f"{batch.total_amount:.2f}", {
            build_end_to_end_id(r.invoice): f"{r.amount:.2f}" for r in rows
        }

    def _rebuilt_4741(self, batch_name):
        return self._instructed_and_recorded_4741(frappe.get_doc("Direct Debit Batch", batch_name))

    def _instructed_and_recorded_4741(self, batch):
        """As generate_sepa_xml() builds it. Not through the upload guard, which refuses an identical file."""
        return self._amounts_in_4741(
            SEPAXMLAdapter().generate_xml_for_batch(batch, batch.sepa_message_id, batch.sepa_payment_info_id)
        )


class TestRebuiltFile4741(SecondDebitBase4741):
    """A rebuilt file repeats the first one: what that one left out only comes back when it is safe."""

    def test_not_when_the_remainder_was_collected_in_another_batch(self):
        stale, _control, batch, first = self._left_out_4741()
        other = self._another_batch_4741(stale, 15)
        self.assertEqual(mark_invoices_as_paid(other.name), 1)
        self.assertEqual(self._invoice_state_4741(stale), ("Paid", 0.0))
        self.assertEqual(self._rebuilt_4741(batch.name), first)
        self.assertEqual(self._row_4741(batch.name, stale).status, "Failed")

    def test_not_while_the_row_asks_more_than_is_owed(self):
        stale, _control, batch, first = self._left_out_4741()
        self.assertEqual(self._rebuilt_4741(batch.name), first)
        self.assertIn("only 15.00 is still owed", self._row_4741(batch.name, stale).result_message)

    def test_not_while_another_batch_holds_the_invoice(self):
        """The amount fits again (the part payment was cancelled), but batch B asks for it too."""
        stale, _control, batch, first = self._left_out_4741()
        self._another_batch_4741(stale, 15)
        self._cancel_own_payment_4741(stale)
        self.assertEqual(self._rebuilt_4741(batch.name), first)
        self.assertIn("another batch", self._row_4741(batch.name, stale).result_message)

    def test_it_returns_when_the_amount_fits_and_no_other_batch_has_it(self):
        stale, _control, batch, _first = self._left_out_4741()
        self._cancel_own_payment_4741(stale)
        control_sum, instructed = self._rebuilt_4741(batch.name)
        self.assertEqual(control_sum, "50.00")
        self.assertEqual(instructed[build_end_to_end_id(stale["invoice"].name)], "25.00")
        self.assertEqual(self._row_4741(batch.name, stale).status, "Pending")

    def test_it_returns_when_the_other_batch_let_go_of_the_invoice(self):
        def cancelled(other):
            other.cancel()

        def cancelled_before_1230(other):
            """Until #1230 a cancel did not store the status."""
            other.cancel()
            other.db_set("status", "Generated")

        def rolled_back(other):
            self.assertIs(self._rollback_4741(other.name)["success"], True)

        def left_out_there_too(other):
            """Shortcut: what the generator writes on a row it leaves out."""
            frappe.db.set_value(
                "Direct Debit Batch Invoice",
                other.invoices[0].name,
                {"status": "Failed", "result_code": ROW_NOT_IN_FILE_CODE},
            )

        for let_go in (cancelled, cancelled_before_1230, rolled_back, left_out_there_too):
            with self.subTest(let_go=let_go.__name__):
                stale, _control, batch, first = self._left_out_4741()
                other = self._another_batch_4741(stale, 15)
                self._cancel_own_payment_4741(stale)
                self.assertEqual(self._rebuilt_4741(batch.name), first)
                let_go(other)
                control_sum, instructed = self._rebuilt_4741(batch.name)
                self.assertEqual(control_sum, "50.00")
                self.assertIn(build_end_to_end_id(stale["invoice"].name), instructed)

    def test_the_end_of_the_job_while_a_row_returns_makes_no_file(self):
        """Swallowed, the file asked for the row while the row said that it was left out."""
        stale, _control, batch, first = self._left_out_4741()
        self._cancel_own_payment_4741(stale)
        with driver_fault(
            0, frames={"_release_row_left_out_earlier"}, write_only=True, error_class=JobTimeoutException
        ) as fired:
            with self.assertRaises(JobTimeoutException):
                self._rebuilt_4741(batch.name)
        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(self._stored_4741(batch.name), first)

    def test_a_row_that_cannot_be_released_is_not_in_the_file(self):
        stale, _control, batch, first = self._left_out_4741()
        self._cancel_own_payment_4741(stale)
        with driver_fault(
            1064, frames={"_release_row_left_out_earlier"}, write_only=True, error_class=ProgrammingError
        ) as fired:
            rebuilt = self._rebuilt_4741(batch.name)
        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(rebuilt, self._stored_4741(batch.name))
        self.assertEqual(rebuilt, first)

        # Control: without the fault the row returns, in the file and in the batch.
        rebuilt = self._rebuilt_4741(batch.name)
        self.assertEqual(rebuilt, self._stored_4741(batch.name))
        self.assertEqual(rebuilt[0], "50.00")

    def test_a_row_of_the_first_file_is_repeated_after_a_payment(self):
        """That file may be at the bank, so the rebuilt one must ask the same."""
        _stale, control, batch, first = self._left_out_4741()
        self._pay_4741(control["invoice"].name, 10)
        self.assertEqual(self._instructed_4741(frappe.get_doc("Direct Debit Batch", batch.name)), first)
        self.assertEqual(self._row_4741(batch.name, control).status, "Pending")

    def test_the_approval_screen_checks_the_left_out_row_too(self):
        stale, _control, batch, _first = self._left_out_4741()
        frappe.db.set_value("Direct Debit Batch", batch.name, "approval_status", "Approved")
        self.expectErrorLog("DD SEPA Generation Error")
        with self.assertRaises(frappe.ValidationError) as refused:
            trigger_sepa_generation(batch.name)
        message = str(refused.exception)
        self.assertIn(stale["invoice"].name, message)
        self.assertIn("only 15.00 is still owed", message)
        # A submitted batch cannot be edited, so it must not be told to.
        for impossible in ("cannot be saved", "Change the amount", "before saving"):
            self.assertNotIn(impossible, message)

    def _cancel_own_payment_4741(self, chain):
        (entry,) = frappe.get_all("Payment Entry", {"party": chain["invoice"].customer, "docstatus": 1})
        frappe.get_doc("Payment Entry", entry.name).cancel()
        self.assertEqual(self._invoice_state_4741(chain)[1], 25.0)


class TestFirstFileWithoutRows4741(SecondDebitBase4741):
    def test_the_refusal_names_every_reason_and_the_way_out(self):
        chain = self._chain_4741("AllLeftOut")
        (name,) = self._optimizer_batches_4741()
        batch = frappe.get_doc("Direct Debit Batch", name)
        with patch(XML_GENERATION_4741):
            batch.submit()
        self._pay_4741(chain["invoice"].name, 10)
        self.expectErrorLog("SEPA Direct Debit Batch Error")
        with self.assertRaises(frappe.ValidationError) as refused:
            frappe.get_doc("Direct Debit Batch", name).generate_sepa_xml()
        for fact in (chain["invoice"].name, "only 15.00 is still owed", f"Cancel batch {name}"):
            self.assertIn(fact, str(refused.exception))

        # The advice works: the remainder is collectable again.
        frappe.get_doc("Direct Debit Batch", name).cancel()
        eligible = {r["invoice"]: r["amount"] for r in dd_batch_optimizer.get_eligible_invoices_for_batching()}
        self.assertEqual(flt(eligible[chain["invoice"].name], 2), 15.0)

    def test_a_lock_error_is_not_a_reason_to_leave_a_row_out(self):
        chain = self._chain_4741("LockFault")
        batch = self._another_batch_4741(chain, 25, submit=False)
        with driver_fault(1213, frames={"_refuse_a_second_debit"}) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                SEPAXMLAdapter().generate_xml_for_batch(batch, "MSG-4741", "PMT-4741")
        self.assertTrue(fired, "the fault never fired")
        self.assertNotEqual(batch.invoices[0].result_code, ROW_NOT_IN_FILE_CODE)

    def test_the_mandate_lookup_does_not_hide_a_lock_error_or_the_end_of_the_job(self):
        chain = self._chain_4741("LookupFault")
        batch = self._another_batch_4741(chain, 25, submit=False)
        # Not Active, so the single lookup after the prefetch runs too.
        frappe.db.set_value("SEPA Mandate", chain["mandate"].name, "status", "Suspended")
        for frame in ("_prefetch_mandate_data", "_lookup_mandate_sign_date"):
            for code, error_class, expected in (
                (1213, None, frappe.QueryDeadlockError),
                (1205, None, frappe.QueryTimeoutError),
                (0, JobTimeoutException, JobTimeoutException),
            ):
                with self.subTest(frame=frame, expected=expected.__name__):
                    with driver_fault(code, frames={frame}, error_class=error_class) as fired:
                        with self.assertRaises(expected):
                            SEPAXMLAdapter().generate_xml_for_batch(
                                batch, "MSG-4741", "PMT-4741", dry_run=True
                            )
                    self.assertTrue(fired, "the fault never fired")


class TestRowAboveTheOutstanding4741(PartlyPaidBase4741):
    def test_an_unpaid_invoice_is_not_collected_for_more_than_it_owes(self):
        chain = self._chain_4741("Above")
        (name,) = self._optimizer_batches_4741()
        batch = frappe.get_doc("Direct Debit Batch", name)
        batch.invoices[0].amount = 40
        with self.assertRaises(frappe.ValidationError) as refused:
            batch.save()
        for fact in (chain["invoice"].name, "40.00", "25.00"):
            self.assertIn(fact, str(refused.exception))


class TestACopiedBatchStartsAfresh4741(SecondDebitBase4741):
    """The form's Duplicate, on a batch that went through its whole life."""

    def test_the_copy_of_a_cancelled_batch_holds_its_invoice(self):
        chain = self._chain_4741("CopyCancelled")
        name = chain["invoice"].name
        original = self._another_batch_4741(chain, 25, submit=False)
        original.submit()
        original.cancel()
        self.assertIn(name, self._offered_4741())

        copy = self._duplicate_4741(original.name)
        copy.insert()
        copy.submit()
        copy.reload()
        content = frappe.get_doc("File", {"file_url": copy.sepa_file}).get_content()
        content = content.decode() if isinstance(content, bytes) else content
        self.assertEqual(self._amounts_in_4741(content), ("25.00", {build_end_to_end_id(name): "25.00"}))
        self.assertNotIn(name, self._offered_4741())
        self.assertNotIn(
            name, [r["invoice"] for r in dd_batch_optimizer.get_eligible_invoices_for_batching()]
        )
        self.assertEqual(SEPAXMLAdapter._other_batch_holding(name, original.name), copy.name)
        self.assertEqual(copy.status, "Generated")

    def _offered_4741(self):
        return [r["invoice"] for r in sepa_batch_ui.load_unpaid_invoices(date_range="all", limit=1000)]

    def test_nothing_the_original_went_through_is_copied(self):
        chain = self._chain_4741("CopyState")
        original = self._another_batch_4741(chain, 25)
        now = frappe.utils.now()
        lived = {
            "status": "Processed",
            "approval_status": "Approved",
            "risk_level": "High",
            "approval_notes": "approved",
            "approved_by": "Administrator",
            "approved_on": now,
            "related_bank_transactions": "[]",
            "validation_status": "Critical Errors",
            "validation_errors": "[]",
            "validation_warnings": "[]",
            "sepa_file_generated": 1,
            "sepa_file": "/private/files/4741.xml",
            "sepa_message_id": "MSG-4741",
            "sepa_payment_info_id": "PMT-4741",
            "sepa_generation_date": now,
            "submitted_on": now,
            "batch_log": "submitted",
        }
        lived_row = {"status": "Successful", "result_code": "PDNG", "result_message": "booked"}
        frappe.db.set_value("Direct Debit Batch", original.name, lived)
        frappe.db.set_value("Direct Debit Batch Invoice", original.invoices[0].name, lived_row)

        copy = self._duplicate_4741(original.name)
        self.assertEqual({f: copy.get(f) for f in lived if copy.get(f)}, {})
        self.assertEqual({f: copy.invoices[0].get(f) for f in lived_row if copy.invoices[0].get(f)}, {})
        # What staff duplicate a batch for does come along.
        self.assertEqual((copy.invoices[0].invoice, copy.invoices[0].amount), (chain["invoice"].name, 25))
        with self.assertRaises(InvoiceInAnotherOpenBatch):
            copy.insert()
        with self._before_1222_4741():
            copy.insert()
        self.assertEqual(
            (copy.status, copy.approval_status, copy.invoices[0].status),
            ("Draft", "Pending Approval", "Pending"),
        )


class TestTransferForTheRemainder4741(PartlyPaidBase4741):
    """The member transfers the last 15.00: matched, so the next batch does not debit it again."""

    def test_every_matcher_that_looks_for_an_open_invoice_finds_it(self):
        self.expectErrorLog("Mollie Account Configuration")
        chain = self._chain_4741("Transfer", paid=10)
        self.assertEqual(self._invoice_state_4741(chain), ("Partly Paid", 15.0))
        member, name = chain["member"], chain["invoice"].name
        manager = PaymentReconciliationManager()
        self.assertEqual(manager._unambiguous_member_invoice(member.name, 15.0), name)
        self.assertEqual(manager.get_member_unpaid_invoices(member.name, 15.0), [name])
        full_name = frappe.db.get_value("Member", member.name, "full_name")
        self.assertEqual(manager.fuzzy_match_member_name(full_name.upper(), 15.0)["reference"], name)
        # The total is no longer owed.
        self.assertEqual(manager.get_member_unpaid_invoices(member.name, 25.0), [])
        self.assertIsNone(manager.fuzzy_match_member_name(full_name.upper(), 25.0))
