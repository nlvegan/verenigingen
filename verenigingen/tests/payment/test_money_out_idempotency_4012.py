"""#4012 (slice: Mollie create_refund / create_payment and the refund double submit).

Only the HTTP session under the REAL mollie-api-python Client is faked (a recording
`requests.Session` stand-in), so the SDK's own Idempotency-Key handling, MollieClient, its
retry policy, MolliePaymentService and initiate_refund all run for real. Nothing here
calls a live API.

Run:
    PYTHONPATH=<worktree> bench --site test_site_19 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_money_out_idempotency_4012
"""

import json
from unittest.mock import patch

import frappe
import requests
from mollie.api.client import Client as SdkClient

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.sepa_test_company import get_eur_bank_account, get_eur_test_company
from verenigingen.verenigingen_payments.mollie.core.client import MollieClient
from verenigingen.verenigingen_payments.mollie.tests.mollie_test_helper import (
    ensure_mollie_reversal_accounts,
)
from verenigingen.verenigingen_payments.utils.payment_services.refund_utility import initiate_refund

_SLEEP = "verenigingen.verenigingen_payments.core.resilience.retry_policy.time.sleep"
_LOST = "lost"


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body
        self.headers = {"Content-Type": "application/hal+json"}
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _RecordingSession:
    """Stands in for requests.Session. POST outcomes are scripted; `_LOST` = response lost in transit."""

    def __init__(self, post_outcomes):
        self.post_outcomes = list(post_outcomes)
        self.post_keys = []

    def request(self, method, url, headers=None, **kwargs):
        if method == "GET":
            return _Resp(200, {"resource": "payment", "id": url.rsplit("/", 1)[-1], "status": "paid"})
        self.post_keys.append((headers or {}).get("Idempotency-Key"))
        outcome = self.post_outcomes.pop(0) if self.post_outcomes else None
        if outcome == _LOST:
            raise requests.exceptions.ConnectionError("response lost")
        if "refunds" in url:
            return _Resp(201, {"resource": "refund", "id": "re_stub1", "status": "queued",
                               "amount": {"currency": "EUR", "value": "10.00"}})
        return _Resp(201, {"resource": "payment", "id": "tr_stub1", "status": "open",
                           "amount": {"currency": "EUR", "value": "10.00"}})


def _sdk_over(session):
    sdk = SdkClient()
    sdk.set_api_key("test_" + "a" * 30)
    sdk._client = session
    return sdk


class _SdkBoundaryCase(EnhancedTestCase):
    def mollie_client_over(self, session):
        patchers = [
            patch.object(MollieClient, "_get_api_key", return_value="test_dummy"),
            patch.object(MollieClient, "_get_mollie_client", return_value=_sdk_over(session)),
            patch(_SLEEP),
        ]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.expectErrorLog("Mollie Client")
        return MollieClient()


class TestRetryReusesOneKey(_SdkBoundaryCase):
    AMOUNT = {"amount": {"currency": "EUR", "value": "10.00"}}

    def test_refund_retry_after_a_lost_response_replays_the_same_key(self):
        session = _RecordingSession([_LOST, None])
        self.mollie_client_over(session).create_refund("tr_pay1", dict(self.AMOUNT))
        self.assertEqual(len(session.post_keys), 2, "the lost response must have been retried")
        self.assertEqual(len(set(session.post_keys)), 1, f"retry minted a new key: {session.post_keys}")
        self.assertTrue(session.post_keys[0])

    def test_payment_retry_after_a_lost_response_replays_the_same_key(self):
        session = _RecordingSession([_LOST, None])
        self.mollie_client_over(session).create_payment(dict(self.AMOUNT))
        self.assertEqual(len(session.post_keys), 2)
        self.assertEqual(len(set(session.post_keys)), 1, f"retry minted a new key: {session.post_keys}")

    def test_two_separate_refunds_do_not_share_a_key(self):
        # Control for an always-same-key "fix": distinct logical refunds are distinct requests.
        session = _RecordingSession([None, None])
        client = self.mollie_client_over(session)
        client.create_refund("tr_pay1", dict(self.AMOUNT))
        client.create_refund("tr_pay1", dict(self.AMOUNT))
        self.assertEqual(len(session.post_keys), 2)
        self.assertNotEqual(session.post_keys[0], session.post_keys[1])

    def test_two_separate_payments_do_not_share_a_key(self):
        session = _RecordingSession([None, None])
        client = self.mollie_client_over(session)
        client.create_payment(dict(self.AMOUNT))
        client.create_payment(dict(self.AMOUNT))
        self.assertNotEqual(session.post_keys[0], session.post_keys[1])

    def test_a_caller_supplied_key_is_the_one_sent(self):
        session = _RecordingSession([_LOST, None])
        self.mollie_client_over(session).create_refund(
            "tr_pay1", dict(self.AMOUNT), idempotency_key="caller-key-4012"
        )
        self.assertEqual(session.post_keys, ["caller-key-4012", "caller-key-4012"])


class TestRefundDoubleSubmit(_SdkBoundaryCase):
    """initiate_refund twice, before any webhook books a reversal (the issue's double click)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._bank_company = get_eur_test_company()
        get_eur_bank_account(cls._bank_company)

    def setUp(self):
        super().setUp()
        ensure_mollie_reversal_accounts()
        self.payment_id = f"tr_dbl_{frappe.generate_hash(length=8)}"
        self.pe = self.create_test_payment_entry(
            payment_type="Receive", paid_amount=100.0, reference_no=self.payment_id, submit=True
        )
        self.session = _RecordingSession([None] * 6)
        self.mollie_client_over(self.session)

    def _refund(self, amount, reason="double click"):
        result = initiate_refund(payment_entry_name=self.pe.name, amount=amount, reason=reason)
        self.assertEqual(result["status"], "success", result)
        return self.session.post_keys[-1]

    def test_a_double_submit_sends_the_same_key_so_mollie_dedupes(self):
        first = self._refund(40.0)
        second = self._refund(40.0)
        self.assertTrue(first)
        self.assertEqual(first, second)

    def test_a_different_amount_is_a_different_refund(self):
        # Control: an always-same-key fix would collapse two genuinely different refunds.
        self.assertNotEqual(self._refund(40.0), self._refund(25.0))

    def test_a_different_reason_is_a_different_refund(self):
        self.assertNotEqual(self._refund(40.0, "a"), self._refund(40.0, "b"))

    def test_a_different_payment_is_a_different_refund(self):
        # Same amount, reason and reversal state (0, 0) on two distinct Mollie payments.
        other_id = f"tr_oth_{frappe.generate_hash(length=8)}"
        other_pe = self.create_test_payment_entry(
            payment_type="Receive", paid_amount=100.0, reference_no=other_id, submit=True
        )
        first = self._refund(40.0)
        result = initiate_refund(payment_entry_name=other_pe.name, amount=40.0, reason="double click")
        self.assertEqual(result["status"], "success", result)
        self.assertNotEqual(first, self.session.post_keys[-1])

    def test_once_a_reversal_is_booked_the_same_amount_is_a_new_refund(self):
        # Real booked reversal row (as the webhook writes it), so the guard state really moved.
        first = self._refund(40.0)
        self.create_test_payment_entry(
            payment_type="Pay",
            company=self._bank_company,
            paid_amount=40.0,
            reference_no=f"re_dbl_{frappe.generate_hash(length=8)}",
            party_type="Supplier",
            party=_supplier(self),
            custom_original_payment_id=self.payment_id,
            custom_reversal_type="Refund",
            submit=True,
        )
        self.assertNotEqual(first, self._refund(40.0))


class TestRefundRequiresSubmittedPaymentEntry(_SdkBoundaryCase):
    """#4097: only booked money (docstatus 1) can be the refund basis."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._bank_company = get_eur_test_company()
        get_eur_bank_account(cls._bank_company)

    def setUp(self):
        super().setUp()
        ensure_mollie_reversal_accounts()
        self.payment_id = f"tr_sub_{frappe.generate_hash(length=8)}"
        self.session = _RecordingSession([None] * 4)
        self.mollie_client_over(self.session)

    def _pe(self, submit):
        return self.create_test_payment_entry(
            payment_type="Receive", paid_amount=100.0, reference_no=self.payment_id, submit=submit
        )

    def test_a_draft_payment_entry_is_refused_and_nothing_is_sent(self):
        pe = self._pe(submit=False)
        self.assertEqual(pe.docstatus, 0)
        result = initiate_refund(payment_entry_name=pe.name, amount=80.0)
        self.assertEqual(result["status"], "error", result)
        self.assertEqual(result["error_code"], "PAYMENT_ENTRY_NOT_SUBMITTED", result)
        self.assertEqual(self.session.post_keys, [], "a refund POST was sent against a draft PE")

    def test_a_cancelled_payment_entry_is_refused_and_nothing_is_sent(self):
        pe = self._pe(submit=True)
        pe.cancel()
        self.assertEqual(pe.docstatus, 2)
        result = initiate_refund(payment_entry_name=pe.name, amount=80.0)
        self.assertEqual(result["status"], "error", result)
        self.assertEqual(result["error_code"], "PAYMENT_ENTRY_NOT_SUBMITTED", result)
        self.assertEqual(self.session.post_keys, [])

    def test_a_submitted_payment_entry_still_refunds(self):
        pe = self._pe(submit=True)
        self.assertEqual(pe.docstatus, 1)
        result = initiate_refund(payment_entry_name=pe.name, amount=80.0)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(len(self.session.post_keys), 1)


def _supplier(test_case):
    from verenigingen.services.supplier_group_resolver import resolve_non_group_supplier_group

    supplier = frappe.new_doc("Supplier")
    supplier.supplier_name = f"Idem4012 Supplier {frappe.generate_hash(length=6)}"
    supplier.supplier_group = resolve_non_group_supplier_group()
    supplier.save()
    test_case.track_doc("Supplier", supplier.name)
    return supplier.name
