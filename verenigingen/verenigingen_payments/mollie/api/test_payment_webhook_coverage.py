"""
Coverage sweep (Tier-2 integration) for the high-level processing orchestrators
in ``mollie/api/payment_webhook.py`` that the existing sibling suites do not
reach:

- ``process_successful_payment``              (PE + history + status enrichment)
- ``process_successful_payment_with_idempotency`` (ordered idempotent processing)
- ``_create_customer_for_donor``              (guest-donation customer creation)

These functions are part of the file's documented "legacy helper" cluster
(see the LEGACY HELPER FUNCTIONS banner around line 84): production webhook
processing now flows through the service-layer WebhookService / payment
processors, and only ``create_payment_entry_for_donation`` /
``find_donation_for_payment_by_id`` / ``_create_customer_for_donor`` are still
re-exported on the live public surface (verenigingen/integrations/mollie and
payment_entry_factory). The remaining orchestrators are exercised through real
test utilities, so the tests below run the genuine business logic against the
real database with NO mocking of the logic under test; the only stubbed boundary
is the Mollie SDK payment object (a types.SimpleNamespace attribute carrier).
"""

import types

import frappe
from frappe.utils import getdate

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.mollie.api.payment_webhook import (
    _create_customer_for_donor,
    process_successful_payment,
    process_successful_payment_with_idempotency,
)


def _company():
    return frappe.db.get_single_value(
        "Verenigingen Settings", "company"
    ) or frappe.defaults.get_global_default("company")


def _make_unsubmitted_donation(test_case, donor_name="WebhookCov Donor", amount=60.0):
    """Create a docstatus=0 Donation so its child tables can be appended/saved.

    Module-scope so the insert is a recognised factory setup pattern.
    """
    donor = test_case.create_test_donor(donor_name=donor_name)
    donation = frappe.get_doc(
        {
            "doctype": "Donation",
            "company": _company(),
            "donor": donor.name,
            "amount": amount,
            "donation_date": getdate(),
            "currency": "EUR",
            "paid": 0,
            "mode_of_payment": "Bank Transfer",
        }
    ).insert()
    factory = getattr(test_case, "factory", None)
    if factory is not None and hasattr(factory, "track_document"):
        factory.track_document("Donation", donation.name)
        factory.track_document("Donor", donor.name)
    return donation, donor


def _fake_payment(payment_id, **extra):
    """Minimal Mollie SDK payment stand-in (attribute carrier only)."""
    p = types.SimpleNamespace(
        id=payment_id,
        status="paid",
        amount={"value": "60.00", "currency": "EUR"},
        method="ideal",
        customer_id=None,
        mandate_id=None,
        subscription_id=None,
        created_at="2024-02-01T10:00:00+00:00",
        paid_at="2024-02-01T10:05:00+00:00",
        description=None,
        metadata={},
        sequence_type=None,
    )
    for k, v in extra.items():
        setattr(p, k, v)
    return p


class TestProcessSuccessfulPayment(EnhancedTestCase):
    """process_successful_payment — end-to-end status/history enrichment.

    create_payment_entry_for_donation may return None in a minimal test
    environment (it never raises -- it catches and logs), so we assert on the
    deterministic donation side effects that this function owns: paid flag,
    One-time/Recurring status, and a populated result envelope.
    """

    def test_one_time_payment_marks_paid_and_one_time(self):
        donation, _ = _make_unsubmitted_donation(self, donor_name="OneTime Donor")
        payment = _fake_payment(f"tr_succ_{frappe.generate_hash()[:8]}")

        result = process_successful_payment(donation, payment)

        self.assertEqual(result["donation_id"], donation.name)
        self.assertEqual(result["mollie_payment_id"], payment.id)
        fresh = frappe.get_doc("Donation", donation.name)
        self.assertEqual(fresh.paid, 1)
        self.assertEqual(fresh.status, "One-time")

    def test_recurring_payment_marks_recurring(self):
        donation, _ = _make_unsubmitted_donation(self, donor_name="Recurring Donor")
        # sequence_type=recurring is the highest-priority recurring signal.
        payment = _fake_payment(
            f"tr_rec_{frappe.generate_hash()[:8]}", sequence_type="recurring", subscription_id="sub_rec_1"
        )

        result = process_successful_payment(donation, payment)

        fresh = frappe.get_doc("Donation", donation.name)
        self.assertEqual(fresh.paid, 1)
        self.assertEqual(fresh.status, "Recurring")
        # Mollie subscription id persisted via update_donation_with_mollie_data.
        self.assertEqual(fresh.mollie_subscription_id, "sub_rec_1")
        self.assertEqual(result["amount"], fresh.amount)


class TestProcessSuccessfulPaymentWithIdempotency(EnhancedTestCase):
    """process_successful_payment_with_idempotency — ordered, idempotent processing.

    We drive the deterministic branches by supplying an idempotency_status that
    skips the Payment-Entry creation step (which is accounting-environment heavy
    and exercised elsewhere), so the function runs its history-skip + status-update
    logic for real against the donation document.
    """

    def _status(self, **overrides):
        base = {
            "payment_entry_created": True,
            "payment_history_exists": True,
            "donation_status_updated": False,
            "all_complete": False,
        }
        base.update(overrides)
        return base

    def test_status_update_sets_paid_and_one_time(self):
        donation, _ = _make_unsubmitted_donation(self, donor_name="Idem OneTime Donor")
        payment = _fake_payment(f"tr_idem_{frappe.generate_hash()[:8]}")

        results = process_successful_payment_with_idempotency(donation, payment, self._status())

        self.assertEqual(results["donation_id"], donation.name)
        self.assertIn("status_updated", results["components_processed"])
        self.assertIn("paid_flag_set", results["components_processed"])
        fresh = frappe.get_doc("Donation", donation.name)
        self.assertEqual(fresh.paid, 1)
        self.assertEqual(fresh.status, "One-time")

    def test_status_update_sets_recurring(self):
        donation, _ = _make_unsubmitted_donation(self, donor_name="Idem Recurring Donor")
        payment = _fake_payment(
            f"tr_idemrec_{frappe.generate_hash()[:8]}",
            metadata={"subscription_setup": "true"},
        )

        process_successful_payment_with_idempotency(donation, payment, self._status())

        fresh = frappe.get_doc("Donation", donation.name)
        self.assertEqual(fresh.status, "Recurring")

    def test_all_components_complete_is_noop_but_returns_envelope(self):
        """When every idempotency flag is already set, the function performs no
        writes but still returns the populated result envelope."""
        donation, _ = _make_unsubmitted_donation(self, donor_name="Idem Complete Donor")
        payment = _fake_payment(f"tr_idemdone_{frappe.generate_hash()[:8]}")

        results = process_successful_payment_with_idempotency(
            donation,
            payment,
            self._status(donation_status_updated=True),
        )

        self.assertEqual(results["donation_id"], donation.name)
        self.assertEqual(results["payment_method"], "ideal")
        # No status work was queued.
        self.assertNotIn("status_updated", results["components_processed"])


class TestCreateCustomerForDonor(EnhancedTestCase):
    """_create_customer_for_donor — guest-donation customer creation (live path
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
