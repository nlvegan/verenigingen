"""#4080: a retried Ponto POST must replay ONE Ibanity-Idempotency-Key.

Only the HTTP session under the real PontoClient / PontoPaymentClient is faked
(nothing reaches the network); retry, header building and payload code are real.
Ponto documents ``Ibanity-Idempotency-Key`` (UUID, optional, POST/PATCH) so a
response lost after the bank acted does not create a second payment.
"""

import uuid
from unittest.mock import MagicMock, patch

import requests
from frappe.tests.utils import FrappeTestCase

from verenigingen.verenigingen_payments.ponto.clients.payment_client import PontoPaymentClient
from verenigingen.verenigingen_payments.ponto.core.ponto_client import PontoClient

KEY_HEADER = "Ibanity-Idempotency-Key"


def _ok_response(body):
    response = MagicMock()
    response.ok = True
    response.status_code = 201
    response.text = "x"
    response.json.return_value = body
    return response


class _FlakySession4080:
    """Fails the first `fail_first` calls with a lost-response timeout, then succeeds."""

    def __init__(self, fail_first, body):
        self.fail_first = fail_first
        self.body = body
        self.calls = []

    def _call(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if len(self.calls) <= self.fail_first:
            raise requests.ReadTimeout("response lost after the bank acted")
        return _ok_response(self.body)

    def post(self, url, **kwargs):
        return self._call("POST", url, **kwargs)

    def get(self, url, **kwargs):
        return self._call("GET", url, **kwargs)

    def keys(self):
        return [c[2]["headers"].get(KEY_HEADER) for c in self.calls]


class TestPontoPostIdempotency4080(FrappeTestCase):
    PAYMENT_BODY = {"data": {"id": "pay-1", "attributes": {"status": "pending", "amount": "10.00"}}}

    def _client(self, session):
        token_manager = MagicMock()
        token_manager.get_valid_token.return_value = "tok"
        client = PontoClient(token_manager=token_manager)
        client._session = session
        return client

    def _create_payment(self, payment_client):
        return payment_client.create_payment(
            account_id="acc-1",
            amount=10.0,
            currency="EUR",
            creditor_name="Supplier",
            creditor_iban="NL91ABNA0417164300",
            remittance_info="INV-1",
        )

    def _payment_client(self, session):
        with patch("verenigingen.verenigingen_payments.ponto.clients.payment_client.PontoClient"):
            payment_client = PontoPaymentClient()
        payment_client._client = self._client(session)
        return payment_client

    def test_retried_payment_post_replays_one_key(self):
        session = _FlakySession4080(fail_first=1, body=self.PAYMENT_BODY)
        with patch("time.sleep"):
            self._create_payment(self._payment_client(session))
        keys = session.keys()
        self.assertEqual(len(keys), 2, "the lost response must still be retried")
        self.assertTrue(keys[0], "payment initiation POST carries an idempotency key")
        self.assertEqual(keys[0], keys[1], "the retry must replay the SAME key")
        uuid.UUID(keys[0])  # documented format

    def test_separate_logical_payments_get_distinct_keys(self):
        session = _FlakySession4080(fail_first=0, body=self.PAYMENT_BODY)
        payment_client = self._payment_client(session)
        self._create_payment(payment_client)
        self._create_payment(payment_client)
        first, second = session.keys()
        self.assertTrue(first and second)
        self.assertNotEqual(first, second, "a new payment must not reuse the previous key")

    def test_caller_supplied_key_is_sent_on_every_attempt(self):
        session = _FlakySession4080(fail_first=2, body=self.PAYMENT_BODY)
        with patch("time.sleep"):
            self._client(session).post("/accounts/a/payments", data={}, idempotency_key="caller-key")
        self.assertEqual(session.keys(), ["caller-key"] * 3)

    def test_get_is_still_retried_and_sends_no_key(self):
        session = _FlakySession4080(fail_first=1, body={"data": []})
        with patch("time.sleep"):
            self._client(session).get("/accounts")
        self.assertEqual(len(session.calls), 2, "GET keeps its retry")
        self.assertEqual(session.keys(), [None, None])
