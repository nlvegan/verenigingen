# Copyright (c) 2026, Verenigingen
# License: MIT

"""Recording stand-in for the Mollie payment service of the public donation flow.

Patch ``MOLLIE_PAYMENT_SERVICE_PATH`` with ``RecordingMolliePaymentService``: it records which
donation reached the Mollie boundary and answers with a redirect, so nothing leaves the machine.
"""

MOLLIE_PAYMENT_SERVICE_PATH = (
    "verenigingen.verenigingen_payments.mollie.services.complete_payment_service.CompletePaymentService"
)
REDIRECT_URL = "https://pay.example.test/checkout/recorded"


class RecordingMolliePaymentService:
    reached = []

    def __init__(self, client=None):
        self.client = client

    @classmethod
    def reset(cls):
        cls.reached = []

    def _redirect(self, donation_doc, form_data):
        type(self).reached.append((donation_doc.name, form_data))
        return {"status": "redirect_required", "payment_url": REDIRECT_URL}

    def create_donation_payment(self, donation_doc, form_data):
        return self._redirect(donation_doc, form_data)

    def create_recurring_donation_payment(self, donation_doc, form_data):
        return self._redirect(donation_doc, form_data)
