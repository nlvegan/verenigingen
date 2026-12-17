"""#4403 (ruling 2026-12-17): a manual payment confirmation sends the donor the receipt, once.

manual_payment_confirmation writes `paid` with db_set, which never runs Donation.on_update,
so the "payment received" receipt (send_payment_confirmation_email) was never queued. Jobs
are counted by recording frappe.enqueue (counted, not run); the endpoint runs for real.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.utils import payment_gateways as pg

RECEIPT = "send_payment_confirmation_email"


class TestManualConfirmationReceipt4403(EnhancedTestCase):
    def _donation_4403(self, paid=0):
        return self.create_test_donation(paid=paid, mode_of_payment="Bank Transfer")

    def _confirm_4403(self, donation_name, reference):
        """Run the real endpoint; return (result, names of the jobs it queued)."""
        with patch("verenigingen.verenigingen.doctype.donation.donation.frappe.enqueue") as enqueue:
            result = pg.manual_payment_confirmation(donation_name, reference)
        jobs = [(c.args[0].rsplit(".", 1)[-1], c.kwargs) for c in enqueue.call_args_list if c.args]
        return result, jobs

    def _receipts_4403(self, jobs):
        return [kwargs for name, kwargs in jobs if name == RECEIPT]

    def test_confirming_an_unpaid_donation_queues_exactly_one_receipt(self):
        donation = self._donation_4403(paid=0)
        result, jobs = self._confirm_4403(donation.name, f"REF-{frappe.generate_hash(length=8)}")
        self.assertTrue(result["success"])
        receipts = self._receipts_4403(jobs)
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["donation_id"], donation.name)
        self.assertEqual(receipts[0]["queue"], "short")

    def test_control_reconfirming_a_paid_donation_queues_no_second_receipt(self):
        donation = self._donation_4403(paid=0)
        self._confirm_4403(donation.name, f"REF-{frappe.generate_hash(length=8)}")
        again, jobs = self._confirm_4403(donation.name, f"REF-{frappe.generate_hash(length=8)}")
        self.assertTrue(again["success"])
        self.assertEqual(frappe.db.get_value("Donation", donation.name, "paid"), 1)
        self.assertEqual(self._receipts_4403(jobs), [])

    def test_control_a_donation_created_paid_gets_no_receipt_from_a_confirmation(self):
        donation = self._donation_4403(paid=1)
        result, jobs = self._confirm_4403(donation.name, f"REF-{frappe.generate_hash(length=8)}")
        self.assertTrue(result["success"])
        self.assertEqual(self._receipts_4403(jobs), [])

    def test_control_a_duplicate_reference_queues_no_receipt_and_leaves_it_unpaid(self):
        self.expectErrorLog("Payment Confirmation")
        reference = f"REF-{frappe.generate_hash(length=8)}"
        first = self._donation_4403(paid=0)
        self.assertTrue(self._confirm_4403(first.name, reference)[0]["success"])

        second = self._donation_4403(paid=0)
        result, jobs = self._confirm_4403(second.name, reference)
        self.assertFalse(result["success"])
        self.assertEqual(frappe.db.get_value("Donation", second.name, "paid"), 0)
        self.assertEqual(self._receipts_4403(jobs), [])

    def test_control_a_save_path_zero_to_one_still_queues_exactly_one_receipt(self):
        # Drafts only: paid is not allow_on_submit, so the save path can flip it only before submit.
        donor = self.create_test_donor()
        donation = frappe.new_doc("Donation")
        donation.donor = donor.name
        donation.amount = 25
        donation.donation_date = frappe.utils.today()
        donation.mode_of_payment = "Bank Transfer"
        donation.insert()
        donation.paid = 1
        with patch("verenigingen.verenigingen.doctype.donation.donation.frappe.enqueue") as enqueue:
            donation.save()
        names = [c.args[0].rsplit(".", 1)[-1] for c in enqueue.call_args_list if c.args]
        self.assertEqual(names.count(RECEIPT), 1)
