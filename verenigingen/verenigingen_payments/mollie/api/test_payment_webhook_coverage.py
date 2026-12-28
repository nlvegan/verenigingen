"""
Coverage for ``_create_customer_for_donor`` in ``mollie/api/payment_webhook.py``.

``_create_customer_for_donor`` (guest-donation customer creation) is not part of the
dead "legacy helper" cluster: ``PaymentEntryFactory._create_customer_for_donor`` imports and
calls it. No production code builds that factory today: the live donation webhook books a
Journal Entry and creates no Customer (#4654). The rest of that cluster (``process_successful_payment*``,
``create_payment_entry_for_donation`` and their helpers) was deleted in #4167 because it had no
non-test caller. ``verenigingen.integrations.mollie`` is a deprecated shim, not a live public
surface; it still re-exports ``find_donation_for_payment_by_id``.

The tests run the genuine business logic against the real database with NO mocking of the
logic under test.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.mollie.api.payment_webhook import _create_customer_for_donor


class TestCreateCustomerForDonor(EnhancedTestCase):
    """_create_customer_for_donor — guest-donation customer creation (factory path
    reused by payment_entry_factory)."""

    def test_creates_customer_linked_to_donor(self):
        donor = self.create_test_donor(donor_name="GuestCust Donor")
        customer_name = _create_customer_for_donor(donor)

        self.assertIsNotNone(customer_name)
        self.assertTrue(frappe.db.exists("Customer", customer_name))
        self.factory.track_document("Customer", customer_name)

        customer = frappe.get_doc("Customer", customer_name)
        self.assertEqual(customer.customer_type, "Individual")
        self.assertTrue(customer.customer_name)
        self.assertEqual(customer.donor, donor.name)

    def test_creating_the_customer_leaves_the_callers_donor_saveable(self):
        """The payment path loads the Donor, creates the Customer, then saves that same Donor
        object. Filling Customer.donor arms the Customer on_update hook
        ``sync_customer_to_donor``; if it saved the Donor here, the caller's copy would be stale,
        its save would raise TimestampMismatchError and the payment would be left without a
        customer (#4654)."""
        donor = self.create_test_donor(donor_name="Stale Copy Donor")
        self.assertFalse(donor.customer)

        customer_name = _create_customer_for_donor(donor)
        self.factory.track_document("Customer", customer_name)
        self.assertEqual(frappe.db.get_value("Customer", customer_name, "donor"), donor.name)

        donor.customer = customer_name
        donor.save()
        self.assertEqual(frappe.db.get_value("Donor", donor.name, "customer"), customer_name)

    def test_invalid_email_is_dropped_not_fatal(self):
        """A malformed donor email is detected and cleared (email_id left blank),
        exercising the invalid-email guard branch -- customer creation still
        succeeds. The bad email is set in-memory only (the Donor doctype rejects
        an invalid email on save), which is exactly what the guard reads."""
        donor = self.create_test_donor(donor_name="BadEmail Donor")
        donor.donor_email = "not-a-valid-email"  # in-memory; not persisted

        customer_name = _create_customer_for_donor(donor)
        self.assertIsNotNone(customer_name)
        self.factory.track_document("Customer", customer_name)
        self.assertFalse(frappe.db.get_value("Customer", customer_name, "email_id"))
