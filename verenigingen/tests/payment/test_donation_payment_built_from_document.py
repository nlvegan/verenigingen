"""The Mollie payment for a donation is built from the Donation document.

CompletePaymentService is handed a ``form_data`` dict by its callers. What it sends to
Mollie -- amount, currency, return URL, payment method, sequence type -- must be what the
Donation and the app say, whatever the dict contains. The Mollie client here is a
recording fake, and the HTTP layer raises if anything reaches it.
"""

from unittest.mock import patch
from urllib.parse import urlparse

import frappe
from frappe.utils import flt, get_url, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.mollie.exceptions import MolliePaymentError
from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
    CompletePaymentService,
)

_SERVICE_MODULE = "verenigingen.verenigingen_payments.mollie.services.complete_payment_service"


class _RecordingMollieClient:
    """Stands in for MollieClient: records what would have been sent to Mollie."""

    def __init__(self):
        self.created_payments = []

    def get_webhook_url(self):
        return "https://webhook.invalid/mollie"

    def create_payment(self, payment_data, idempotency_key=None):
        self.created_payments.append(payment_data)
        return _FakePayment(payment_data)

    def create_customer(self, payload, idempotency_key=None):
        return type("Customer", (), {"id": "cst_recording_fake"})()


class _FakePayment:
    def __init__(self, payment_data):
        self.id = f"tr_fake{len(payment_data['metadata']['donation_id'])}"
        self.checkout_url = "https://checkout.invalid/pay"
        self.amount = dict(payment_data["amount"])


def _no_network(*args, **kwargs):
    raise AssertionError("a request left the process")


class TestDonationPaymentBuiltFromDocument(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        network = patch("requests.sessions.Session.request", side_effect=_no_network)
        network.start()
        self.addCleanup(network.stop)
        self.client = _RecordingMollieClient()
        self.service = object.__new__(CompletePaymentService)
        self.service.client = self.client

    def _unpaid_mollie_donation(self, amount=100.0, email="g28-donor@example.com"):
        donor = self.create_test_donor(donor_email=email)
        doc = frappe.get_doc(
            {
                "doctype": "Donation",
                "donor": donor.name,
                "donation_date": today(),
                "amount": amount,
                "mode_of_payment": "Mollie",
                "status": "One-time",
                "donation_purpose_type": "General",
                "paid": 0,
            }
        )
        doc.insert()
        return doc

    def _honest_form(self, donation, **overrides):
        """The dict public_donation_service.process_mollie_payment builds."""
        form = {
            "amount": str(donation.amount),
            "currency": "EUR",
            "return_url": f"{get_url()}/donate?donation_id={donation.name}&token=abc",
        }
        form.update(overrides)
        return form

    def _assert_refused_and_nothing_sent(self, donation, form, expected_text, recurring=False):
        create = (
            self.service.create_recurring_donation_payment
            if recurring
            else self.service.create_donation_payment
        )
        with self.assertRaises(MolliePaymentError) as raised:
            create(donation, form)
        self.assertIn(expected_text, str(raised.exception))
        self.assertEqual(self.client.created_payments, [], "a refused payment must not reach Mollie")

    @staticmethod
    def _own_site_url_with(scheme=None, port=None):
        """This site's own host, but on another scheme or another port."""
        own = urlparse(get_url())
        host = own.hostname if port else own.netloc
        netloc = f"{host}:{port}" if port else host
        return f"{scheme or own.scheme}://{netloc}/donate"

    def _expected_payload(self, donation, form, **extra):
        payload = {
            "amount": {"value": f"{flt(donation.amount):.2f}", "currency": "EUR"},
            "description": f"Donation {donation.name}",
            "redirectUrl": form["return_url"],
            "webhookUrl": "https://webhook.invalid/mollie",
            "metadata": {
                "reference_doctype": "Donation",
                "reference_docname": donation.name,
                "donation_id": donation.name,
                "donation_type": "general",
            },
        }
        payload.update(extra)
        return payload

    # -- refusals (each RED on the old code: the dict's value was sent as given) -------------

    def test_an_amount_below_the_donation_is_refused(self):
        donation = self._unpaid_mollie_donation(amount=100.0)
        form = self._honest_form(donation, amount="1.00")
        self._assert_refused_and_nothing_sent(donation, form, "does not match donation")

    def test_an_amount_above_the_donation_is_refused(self):
        donation = self._unpaid_mollie_donation(amount=100.0)
        form = self._honest_form(donation, amount="150.00")
        self._assert_refused_and_nothing_sent(donation, form, "does not match donation")

    def test_a_mismatch_is_refused_on_the_recurring_path_too(self):
        donation = self._unpaid_mollie_donation(amount=100.0)
        form = self._honest_form(donation, amount="1.00", donor_email="g28-r@example.com", donor_name="R")
        self._assert_refused_and_nothing_sent(donation, form, "does not match donation", recurring=True)

    def test_a_refusal_leaves_an_error_log_a_maintainer_can_read(self):
        donation = self._unpaid_mollie_donation(amount=100.0)
        form = self._honest_form(donation, amount="1.00")
        with patch(f"{_SERVICE_MODULE}.frappe.log_error") as log_error:
            with self.assertRaises(MolliePaymentError):
                self.service.create_donation_payment(donation, form)
        logged = " ".join(str(v) for call in log_error.call_args_list for v in call.kwargs.values())
        self.assertIn(donation.name, logged)
        self.assertIn("does not match donation", logged)

    def test_an_amount_two_cents_off_is_refused(self):
        """The tolerance is one cent, not more."""
        donation = self._unpaid_mollie_donation(amount=25.0)
        form = self._honest_form(donation, amount="25.02")
        self._assert_refused_and_nothing_sent(donation, form, "does not match donation")

    def test_another_currency_is_refused(self):
        donation = self._unpaid_mollie_donation()
        form = self._honest_form(donation, currency="USD")
        self._assert_refused_and_nothing_sent(donation, form, "currency")

    def test_a_return_url_on_another_host_is_refused(self):
        donation = self._unpaid_mollie_donation()
        for url in (
            "https://evil.example/phish",
            # the own host appearing in the path, the query, or as userinfo is not the own host
            f"https://evil.example/{urlparse(get_url()).netloc}",
            f"https://evil.example/?next={get_url()}",
            f"{urlparse(get_url()).scheme}://{urlparse(get_url()).netloc}@evil.example/",
            "//evil.example/phish",
            "javascript:alert(1)",
            self._own_site_url_with(scheme="https" if urlparse(get_url()).scheme == "http" else "http"),
            self._own_site_url_with(port=65001),
        ):
            with self.subTest(url=url):
                form = self._honest_form(donation, return_url=url)
                self._assert_refused_and_nothing_sent(donation, form, "Return URL")

    def test_an_unknown_payment_method_is_refused(self):
        donation = self._unpaid_mollie_donation()
        form = self._honest_form(donation, method="not-a-mollie-method")
        self._assert_refused_and_nothing_sent(donation, form, "Unsupported payment method")

    # -- the sequence type is the service's own -------------------------------------------

    def test_a_passed_sequence_type_is_not_sent_on_a_one_off(self):
        donation = self._unpaid_mollie_donation()
        form = self._honest_form(donation, sequenceType="first")
        self.service.create_donation_payment(donation, form)
        (sent,) = self.client.created_payments
        self.assertNotIn("sequenceType", sent)

    def test_a_passed_sequence_type_cannot_change_a_recurring_payment(self):
        donation = self._unpaid_mollie_donation()
        form = self._honest_form(
            donation, sequenceType="recurring", donor_email="g28-seq@example.com", donor_name="S"
        )
        self.service.create_recurring_donation_payment(donation, form)
        (sent,) = self.client.created_payments
        self.assertEqual(sent["sequenceType"], "first")

    def test_a_passed_metadata_dict_does_not_reach_mollie(self):
        """The payment's metadata is built by the service; nothing passed is merged into it."""
        donation = self._unpaid_mollie_donation()
        passed = {
            "subscription_id": "sub_x",
            "payment_type": "membership",
            "member_id": "M-1",
            "invoice_id": "I-1",
        }
        form = self._honest_form(donation, metadata=passed)
        self.service.create_donation_payment(donation, form)
        (sent,) = self.client.created_payments
        self.assertEqual(sent["metadata"], self._expected_payload(donation, form)["metadata"])

    # -- controls: honest callers still get the same payload as before ---------------------

    def test_an_honest_one_off_sends_the_documents_payment(self):
        donation = self._unpaid_mollie_donation(amount=42.5)
        form = self._honest_form(donation)
        result = self.service.create_donation_payment(donation, form)
        self.assertEqual(result["status"], "redirect_required")
        self.assertEqual(self.client.created_payments, [self._expected_payload(donation, form)])

    def test_an_honest_recurring_payment_is_still_a_first_payment(self):
        donation = self._unpaid_mollie_donation(amount=12.0)
        form = self._honest_form(
            donation,
            donor_email="g28-honest@example.com",
            donor_name="H",
            subscription_interval="1 month",
        )
        self.service.create_recurring_donation_payment(donation, form)
        (sent,) = self.client.created_payments
        expected = self._expected_payload(donation, form, customerId="cst_recording_fake", sequenceType="first")
        expected["metadata"].update(
            {
                "subscription_setup": "true",
                "subscription_interval": "1 month",
                "subscription_amount": "12.00",
                "subscription_currency": "EUR",
                "customer_id": "cst_recording_fake",
            }
        )
        self.assertEqual(sent, expected)

    def test_a_known_payment_method_is_passed_on(self):
        donation = self._unpaid_mollie_donation()
        form = self._honest_form(donation, method="ideal")
        self.service.create_donation_payment(donation, form)
        (sent,) = self.client.created_payments
        self.assertEqual(sent["method"], "ideal")

    def test_a_retry_of_an_unpaid_donation_sends_the_same_payment(self):
        """The retry path rebuilds the dict from the stored Donation; it must still go through."""
        donation = self._unpaid_mollie_donation(amount=30.0)
        donation.db_set("payment_id", "tr_previous_attempt")
        donation.reload()
        form = self._honest_form(donation)
        self.service.create_donation_payment(donation, form)
        self.assertEqual(self.client.created_payments, [self._expected_payload(donation, form)])

    def test_a_cent_of_rounding_between_dict_and_donation_is_not_a_mismatch(self):
        """The donation keeps what was typed; the dict carries the cent-rounded value."""
        donation = self._unpaid_mollie_donation(amount=25.004)
        form = self._honest_form(donation, amount="25.00")
        self.service.create_donation_payment(donation, form)
        self.assertEqual(len(self.client.created_payments), 1)

    def test_what_is_sent_is_the_documents_amount_not_the_dicts(self):
        """Within the tolerance the document wins: the cent-off dict value is not what is sent."""
        donation = self._unpaid_mollie_donation(amount=25.01)
        form = self._honest_form(donation, amount="25.00")
        self.service.create_donation_payment(donation, form)
        (sent,) = self.client.created_payments
        self.assertEqual(sent["amount"], {"value": "25.01", "currency": "EUR"})
