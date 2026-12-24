"""A partly paid invoice is never debited twice (#4741).

Around the collection of a remainder: a rebuilt file, a second batch, a copied batch and a bank
transfer. Amounts: 25.00 invoiced, 10.00 paid by the member, 15.00 left.
"""

import json
import os
from unittest.mock import patch

import frappe
from frappe.utils import add_days, flt, today

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.sepa.test_partly_paid_direct_debit_4741 import (
    XML_GENERATION_4741,
    ConfiguredBase4741,
    PartlyPaidBase4741,
)
from verenigingen.verenigingen_payments.api import dd_batch_optimizer
from verenigingen.verenigingen_payments.api.dd_batch_workflow_controller import trigger_sepa_generation
from verenigingen.verenigingen_payments.doctype.direct_debit_batch.direct_debit_batch import (
    mark_invoices_as_paid,
)
from verenigingen.verenigingen_payments.services.sepa_xml_adapter import SEPAXMLAdapter
from verenigingen.verenigingen_payments.utils.bank_transaction_reconciliation import (
    PaymentReconciliationManager,
)
from verenigingen.verenigingen_payments.utils.sepa_constants import ROW_NOT_IN_FILE_CODE
from verenigingen.verenigingen_payments.utils.sepa_end_to_end_id import build_end_to_end_id

BUILD_ERROR = "SEPA XML Adapter - Transaction Build Error"


class SecondDebitBase4741(ConfiguredBase4741):
    def setUp(self):
        super().setUp()
        self.expectErrorLog(BUILD_ERROR)
        # Mock justified: the alert would be an e-mail.
        alert = patch.object(SEPAXMLAdapter, "_send_validation_alert")
        alert.start()
        self.addCleanup(alert.stop)

    def _generate_4741(self, batch_name):
        """The real generation, file and all. Returns (control sum, {EndToEndId: InstdAmt})."""
        url = frappe.get_doc("Direct Debit Batch", batch_name).generate_sepa_xml()
        content = frappe.get_doc("File", {"file_url": url}).get_content()
        return self._amounts_in_4741(content.decode() if isinstance(content, bytes) else content)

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
        # The sequence type is not the subject here; this flag records it instead of refusing.
        batch._automated_processing = True
        batch.insert()
        if submit:
            with patch(XML_GENERATION_4741):
                batch.submit()
            batch.db_set("sepa_file_generated", 1)
        return batch

    def _left_out_4741(self):
        """The first file of batch A holds the control only; the stale row was left out of it."""
        stale, control, batch = self._deferred_batch_4741()
        first = self._generate_4741(batch.name)
        self.assertEqual(first, ("25.00", {build_end_to_end_id(control["invoice"].name): "25.00"}))
        return stale, control, batch, first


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

    def _rebuilt_4741(self, batch_name):
        return self._instructed_and_recorded_4741(frappe.get_doc("Direct Debit Batch", batch_name))

    def _instructed_and_recorded_4741(self, batch):
        """As generate_sepa_xml() builds it. Not through the upload guard, which refuses an identical file."""
        return self._amounts_in_4741(
            SEPAXMLAdapter().generate_xml_for_batch(batch, batch.sepa_message_id, batch.sepa_payment_info_id)
        )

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
        for fact in (chain["invoice"].name, "only 15.00 is still owed", "cancel it"):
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


class TestACopiedBatchHasNoFile4741(PartlyPaidBase4741):
    def test_the_file_and_row_results_are_not_copied(self):
        """Read from the JSON, so it holds on a site that has not migrated yet."""
        root = os.path.join(frappe.get_app_path("verenigingen"), "verenigingen_payments", "doctype")
        for doctype, fields in {
            "direct_debit_batch": (
                "sepa_file_generated",
                "sepa_file",
                "sepa_message_id",
                "sepa_payment_info_id",
                "sepa_generation_date",
            ),
            "direct_debit_batch_invoice": ("status", "result_code", "result_message"),
        }.items():
            with open(os.path.join(root, doctype, f"{doctype}.json"), encoding="utf-8") as f:
                no_copy = {d["fieldname"] for d in json.load(f)["fields"] if d.get("no_copy")}
            self.assertEqual(set(fields) - no_copy, set(), doctype)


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
