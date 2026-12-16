"""#4259 ruling 2: a Donation inserted with paid=1 queues ONLY the "donation received" mail.

Frappe runs on_update on insert too, where has_value_changed("paid") reads True for a new
doc, so the "payment received" receipt used to be queued as well. The receipt belongs to a
later 0 -> 1 change of `paid`. Jobs are counted by recording frappe.enqueue (counted, not run).

Exception kept on purpose: a recurring CHARGE donation (recurring_origin_donation set) is
inserted paid=1 and after_insert sends it no confirmation, so the receipt on insert is its
only mail.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

CONFIRMATION = "send_donation_confirmation_email"
RECEIPT = "send_payment_confirmation_email"


class TestDonationInsertReceipt4259(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.donor = self.create_test_donor()

    def _donation_4259(self, **values):
        donation = frappe.new_doc("Donation")
        donation.donor = self.donor.name
        donation.amount = 25
        donation.donation_date = frappe.utils.today()
        donation.mode_of_payment = values.pop("mode_of_payment", self._mode_4259())
        for key, value in values.items():
            setattr(donation, key, value)
        return donation

    def _mode_4259(self):
        name = "Bank Transfer"
        if not frappe.db.exists("Mode of Payment", name):
            frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": name, "type": "Bank"}).insert()
        return name

    def _jobs_4259(self, action):
        with patch("verenigingen.verenigingen.doctype.donation.donation.frappe.enqueue") as enqueue:
            action()
        return [c.args[0].rsplit(".", 1)[-1] for c in enqueue.call_args_list if c.args]

    def test_inserting_a_paid_donation_queues_only_the_confirmation(self):
        jobs = self._jobs_4259(lambda: self._donation_4259(paid=1).insert())
        self.assertEqual(jobs.count(CONFIRMATION), 1)
        self.assertEqual(jobs.count(RECEIPT), 0)

    def test_control_marking_an_unpaid_donation_paid_queues_the_receipt_once(self):
        donation = self._donation_4259(paid=0)
        donation.insert()
        donation.paid = 1
        jobs = self._jobs_4259(donation.save)
        self.assertEqual(jobs.count(RECEIPT), 1)
        self.assertEqual(jobs.count(CONFIRMATION), 0)

    def test_control_saving_an_already_paid_donation_again_queues_no_receipt(self):
        donation = self._donation_4259(paid=1)
        donation.insert()
        donation.donation_notes = "edited"
        self.assertEqual(self._jobs_4259(donation.save).count(RECEIPT), 0)

    def test_control_a_recurring_charge_donation_still_gets_its_receipt_on_insert(self):
        origin = self._donation_4259(paid=0)
        origin.insert()
        jobs = self._jobs_4259(lambda: self._donation_4259(paid=1, recurring_origin_donation=origin.name).insert())
        self.assertEqual(jobs.count(RECEIPT), 1)
        self.assertEqual(jobs.count(CONFIRMATION), 0)
