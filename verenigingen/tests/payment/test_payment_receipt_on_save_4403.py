"""#4403: ticking "paid" on a saved donation sends the donor the receipt, once.

Jobs are counted by recording frappe.enqueue (counted, not run); the document is saved for real.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

RECEIPT = "send_payment_confirmation_email"


class TestPaymentReceiptOnSave4403(EnhancedTestCase):
    def _receipts_4403(self, donation):
        """Save the donation; return how many receipts that queued."""
        with patch("verenigingen.verenigingen.doctype.donation.donation.frappe.enqueue") as enqueue:
            donation.save()
        names = [c.args[0].rsplit(".", 1)[-1] for c in enqueue.call_args_list if c.args]
        return names.count(RECEIPT)

    def test_ticking_paid_queues_exactly_one_receipt(self):
        # Drafts only: paid is not allow_on_submit, so the save path can flip it only before submit.
        donor = self.create_test_donor()
        donation = frappe.new_doc("Donation")
        donation.donor = donor.name
        donation.amount = 25
        donation.donation_date = frappe.utils.today()
        donation.mode_of_payment = "Bank Transfer"
        donation.insert()
        self.assertEqual(self._receipts_4403(donation), 0)  # control: still unpaid

        donation.paid = 1
        self.assertEqual(self._receipts_4403(donation), 1)
        donation.payment_id = f"REF-{frappe.generate_hash(length=8)}"
        self.assertEqual(self._receipts_4403(donation), 0)  # already paid: no second one
