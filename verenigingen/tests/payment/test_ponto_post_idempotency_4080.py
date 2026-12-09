"""#4080: a Ponto payment POST must not be replayed once it may have reached the bank.

Ponto Connect documents NO idempotency key for its POST endpoints (the
``Ibanity-Idempotency-Key`` header belongs to consent/xs2a/isabel endpoints), so the only
safe retry is a connect-phase failure, where the request was never sent. A read timeout
or any HTTP response is surfaced instead of replayed.

Only the HTTP session under the real PontoClient / PontoPaymentClient is faked (nothing
reaches the network); retry, header building and error mapping are real.
"""

from unittest.mock import MagicMock, patch

import requests
import urllib3
from frappe.tests.utils import FrappeTestCase

from verenigingen.verenigingen_payments.ponto.clients.payment_client import PontoPaymentClient
from verenigingen.verenigingen_payments.ponto.core.ponto_client import PontoClient
from verenigingen.verenigingen_payments.ponto.exceptions import PontoAPIError


def _response_4080(status, body=None):
    response = MagicMock()
    response.ok = status < 400
    response.status_code = status
    response.text = "x"
    response.headers = {}
    response.json.return_value = body if body is not None else {}
    return response


class _ScriptedSession4080:
    """Plays back `outcomes` in order: an exception is raised, anything else returned."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def _call(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        outcome = self.outcomes[len(self.calls) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def post(self, url, **kwargs):
        return self._call("POST", url, **kwargs)

    def get(self, url, **kwargs):
        return self._call("GET", url, **kwargs)


class TestPontoPostNotReplayed4080(FrappeTestCase):
    PAYMENT_BODY = {"data": {"id": "pay-1", "attributes": {"status": "pending", "amount": "10.00"}}}

    def _client(self, session):
        token_manager = MagicMock()
        token_manager.get_valid_token.return_value = "tok"
        client = PontoClient(token_manager=token_manager)
        client._session = session
        return client

    def _payment_client(self, session):
        with patch("verenigingen.verenigingen_payments.ponto.clients.payment_client.PontoClient"):
            payment_client = PontoPaymentClient()
        payment_client._client = self._client(session)
        return payment_client

    def _create_payment(self, payment_client):
        return payment_client.create_payment(
            account_id="acc-1",
            amount=10.0,
            currency="EUR",
            creditor_name="Supplier",
            creditor_iban="NL91ABNA0417164300",
            remittance_info="INV-1",
        )

    def test_read_timeout_on_payment_post_is_sent_once_and_surfaces(self):
        # Old behaviour (8353c6473 and develop): "a lost response must still be retried".
        # That premise was wrong: the bank may have executed it, so it must NOT be replayed.
        session = _ScriptedSession4080([requests.ReadTimeout("lost"), _response_4080(201, self.PAYMENT_BODY)])
        with patch("time.sleep"), self.assertRaises(PontoAPIError):
            self._create_payment(self._payment_client(session))
        self.assertEqual(len(session.calls), 1)

    def test_503_response_on_payment_post_is_not_retried(self):
        session = _ScriptedSession4080([_response_4080(503), _response_4080(201, self.PAYMENT_BODY)])
        with patch("time.sleep"), self.assertRaises(PontoAPIError) as ctx:
            self._create_payment(self._payment_client(session))
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(len(session.calls), 1)

    def test_connect_timeout_is_retried_and_succeeds(self):
        session = _ScriptedSession4080(
            [requests.ConnectTimeout("never connected"), _response_4080(201, self.PAYMENT_BODY)]
        )
        with patch("time.sleep"):
            payment = self._create_payment(self._payment_client(session))
        self.assertEqual(payment.id, "pay-1")
        self.assertEqual(len(session.calls), 2)

    def test_refused_connection_is_retried(self):
        refused = requests.ConnectionError(
            urllib3.exceptions.MaxRetryError(None, "/", reason=urllib3.exceptions.NewConnectionError(None, "x"))
        )
        session = _ScriptedSession4080([refused, _response_4080(201, self.PAYMENT_BODY)])
        with patch("time.sleep"):
            self._create_payment(self._payment_client(session))
        self.assertEqual(len(session.calls), 2)

    def test_connection_reset_mid_flight_is_not_retried(self):
        # A plain ConnectionError (peer closed after the request was written) may follow
        # execution, so it is NOT treated as connect-phase.
        reset = requests.ConnectionError("Connection aborted.", ConnectionResetError(104, "reset"))
        session = _ScriptedSession4080([reset, _response_4080(201, self.PAYMENT_BODY)])
        with patch("time.sleep"), self.assertRaises(PontoAPIError):
            self._create_payment(self._payment_client(session))
        self.assertEqual(len(session.calls), 1)

    def test_401_is_retried_because_nothing_was_executed(self):
        session = _ScriptedSession4080([_response_4080(401), _response_4080(201, self.PAYMENT_BODY)])
        with patch("time.sleep"):
            self._create_payment(self._payment_client(session))
        self.assertEqual(len(session.calls), 2)

    def test_connect_timeouts_give_up_after_max_attempts(self):
        session = _ScriptedSession4080([requests.ConnectTimeout("x")] * 5)
        with patch("time.sleep"), self.assertRaises(PontoAPIError):
            self._client(session).post("/accounts/a/payments", data={})
        self.assertEqual(len(session.calls), PontoClient.DEFAULT_RETRY_CONFIG.max_attempts)

    def test_get_is_still_retried_on_read_timeout(self):
        session = _ScriptedSession4080([requests.ReadTimeout("slow"), _response_4080(200, {"data": []})])
        with patch("time.sleep"):
            self._client(session).get("/accounts")
        self.assertEqual(len(session.calls), 2, "GET keeps its retry")

    def test_no_idempotency_header_is_sent(self):
        session = _ScriptedSession4080([_response_4080(201, self.PAYMENT_BODY)])
        self._client(session).post("/accounts/a/payments", data={})
        self.assertFalse([h for h in session.calls[0][2]["headers"] if "idempotency" in h.lower()])
