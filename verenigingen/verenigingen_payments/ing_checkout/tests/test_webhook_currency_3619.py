# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
The non-plan ING payment webhook must not store a figure that is not EUR as EUR (#3619).

``_process_payment_webhook`` read ``object.amount.value`` / 100 with no currency check and handed
it to ``get_or_create_transaction``, which stores it when no ING Checkout Transaction row exists
for the order yet (sibling of #3607, which fixed the Payment Plan path).

Driven through the real ``_process_payment_webhook`` and the real DocType; nothing is stubbed.
The status is Pending (code 0) so no Payment Entry path runs: the harm under test is the stored
amount. Not established: that a live Pay.nl exchange can reach this branch row-less.
"""

import frappe
from frappe.utils import flt

from verenigingen.tests.support.webhook_service_user import ensure_webhook_service_user
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.doctype.ing_checkout_transaction.ing_checkout_transaction import (
    get_or_create_transaction,
)
from verenigingen.verenigingen_payments.ing_checkout.api import webhook as webhook_api
from verenigingen.verenigingen_payments.ing_checkout.utils.webhook_security import INGCheckoutWebhookError


class TestPaymentWebhookCurrency3619(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        ensure_webhook_service_user()  # the handlers switch to it after the signature check (#4712)

    def _order_id(self):
        return f"EX-3619-{frappe.generate_hash(length=8)}"

    def _payload(self, order_id, amount):
        order = {"reference": "", "status": {"code": 0}}
        if amount is not None:
            order["amount"] = amount
        return {"id": order_id, "object": order}

    def _row_count(self, order_id):
        return frappe.db.count("ING Checkout Transaction", {"transaction_id": order_id})

    def _refused(self, amount, expected_text):
        order_id = self._order_id()
        with self.assertRaises(INGCheckoutWebhookError) as ctx:
            webhook_api._process_payment_webhook(order_id, self._payload(order_id, amount))
        self.assertIn(expected_text, str(ctx.exception))
        self.assertEqual(self._row_count(order_id), 0, "a refused exchange must not store a row")

    def test_non_eur_amount_for_an_unknown_order_is_refused_and_not_stored(self):
        self._refused({"value": 2500, "currency": "USD"}, "currency USD, not EUR")

    def test_amount_without_currency_for_an_unknown_order_is_refused_and_not_stored(self):
        self._refused({"value": 2500}, "currency missing")

    def test_eur_amount_for_an_unknown_order_is_stored(self):
        """Control: the guard must not refuse a normal EUR exchange (cents -> EUR)."""
        order_id = self._order_id()

        webhook_api._process_payment_webhook(order_id, self._payload(order_id, {"value": 2550, "currency": "EUR"}))

        stored = frappe.db.get_value("ING Checkout Transaction", {"transaction_id": order_id}, "amount")
        self.assertEqual(flt(stored), 25.50)

    def test_non_eur_amount_for_a_known_order_keeps_the_stored_amount(self):
        """Control: with a row already stored (reference-checked, #3023) the payload figure is unused."""
        order_id = self._order_id()
        get_or_create_transaction(transaction_id=order_id, amount=17.25)

        webhook_api._process_payment_webhook(order_id, self._payload(order_id, {"value": 9900, "currency": "USD"}))

        stored = frappe.db.get_value("ING Checkout Transaction", {"transaction_id": order_id}, "amount")
        self.assertEqual(flt(stored), 17.25)
        self.assertEqual(self._row_count(order_id), 1)
