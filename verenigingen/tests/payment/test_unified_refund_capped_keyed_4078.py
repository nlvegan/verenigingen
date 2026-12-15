"""#4078: unified_payment_api.initiate_refund (raw Mollie payment id) must carry the same
over-refund cap and content Idempotency-Key as refund_utility.initiate_refund (#4012).

Only the HTTP session under the REAL mollie-api-python Client is faked (see
test_money_out_idempotency_4012), so the endpoint, MollieClient, its retry policy and the
refund core all run for real.

Run:
    PYTHONPATH=<worktree> bench --site test_site_6 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_unified_refund_capped_keyed_4078
"""

import json
from contextlib import contextmanager

import frappe

from verenigingen.tests.payment.test_money_out_idempotency_4012 import (
    _Resp,
    _RecordingSession,
    _SdkBoundaryCase,
    _supplier,
)
from verenigingen.tests.support.sepa_test_company import get_eur_bank_account, get_eur_test_company
from verenigingen.verenigingen_payments.mollie.api import unified_payment_api
from verenigingen.verenigingen_payments.mollie.tests.mollie_test_helper import (
    ensure_mollie_reversal_accounts,
)


class _RemainingSession(_RecordingSession):
    """GET payment answers with amountRemaining (or an HTTP error status); POSTs are recorded."""

    def __init__(self, remaining="100.00", get_status=200):
        super().__init__([None] * 4)
        self.remaining, self.get_status, self.gets = remaining, get_status, 0
        self.posted_amounts = []

    def request(self, method, url, headers=None, **kwargs):
        if method != "GET":
            self.posted_amounts.append(((kwargs.get("data") and json.loads(kwargs["data"]) or {}).get("amount") or {}).get("value"))
            return super().request(method, url, headers=headers, **kwargs)
        self.gets += 1
        if self.get_status != 200:
            return _Resp(self.get_status, {"status": self.get_status, "title": "Service Unavailable"})
        body = {"resource": "payment", "id": url.rsplit("/", 1)[-1], "status": "paid"}
        if self.remaining is not None:
            body["amountRemaining"] = {"currency": "EUR", "value": self.remaining}
        return _Resp(200, body)


class TestUnifiedRefundCappedAndKeyed(_SdkBoundaryCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._bank_company = get_eur_test_company()
        get_eur_bank_account(cls._bank_company)

    def setUp(self):
        super().setUp()
        ensure_mollie_reversal_accounts()
        self.payment_id = f"tr_uni_{frappe.generate_hash(length=8)}"
        self.pe = self._receive_pe_4078(self.payment_id, 100.0)
        self.session = _RecordingSession([None] * 8)
        self.mollie_client_over(self.session)

    def _receive_pe_4078(self, payment_id, amount, submit=True, party=None):
        # The fixture defaults to a DRAFT; a draft is not booked money, so the PE-backed tests
        # must submit (the draft case has its own test).
        extra = {"party": party} if party else {}
        return self.create_test_payment_entry(
            payment_type="Receive",
            company=self._bank_company,
            paid_amount=amount,
            reference_no=payment_id,
            submit=submit,
            **extra,
        )

    @contextmanager
    def _as_admin_form_4078(self, **form):
        with self.set_user("Administrator"):
            frappe.local.form_dict = frappe._dict(form)
            yield

    def _call_unified_refund_4078(self, payment_id=None, **form):
        """Returns the endpoint result, or the exception class when it refuses."""
        with self._as_admin_form_4078(payment_id=payment_id or self.payment_id, **form):
            try:
                return unified_payment_api.initiate_refund()
            except frappe.ValidationError as e:
                return type(e)

    def _book_reversal_4078(self, amount, reversal_type="Refund"):
        # A real booked reversal row, as the refund/chargeback webhook writes it.
        self.create_test_payment_entry(
            payment_type="Pay",
            company=self._bank_company,
            paid_amount=amount,
            reference_no=f"re_uni_{frappe.generate_hash(length=8)}",
            party_type="Supplier",
            party=_supplier(self),
            custom_original_payment_id=self.payment_id,
            custom_reversal_type=reversal_type,
            submit=True,
        )

    def test_a_double_submit_sends_the_same_key_so_mollie_dedupes(self):
        self.assertEqual(self._call_unified_refund_4078(amount="40")["status"], "success")
        self.assertEqual(self._call_unified_refund_4078(amount="40")["status"], "success")
        keys = self.session.post_keys
        self.assertEqual(len(keys), 2)
        self.assertTrue(keys[0])
        self.assertEqual(keys[0], keys[1])

    def test_a_different_amount_or_payment_is_a_different_refund(self):
        # Controls for an always-same-key fix.
        other_id = f"tr_oth_{frappe.generate_hash(length=8)}"
        self._receive_pe_4078(other_id, 100.0)
        self._call_unified_refund_4078(amount="40")
        self._call_unified_refund_4078(amount="25")
        self._call_unified_refund_4078(payment_id=other_id, amount="40")
        self.assertEqual(len(set(self.session.post_keys)), 3, self.session.post_keys)

    def test_a_legitimate_partial_refund_still_works(self):
        result = self._call_unified_refund_4078(amount="40", description="member request")
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["payment_id"], self.payment_id)
        self.assertEqual(len(self.session.post_keys), 1)

    def test_a_refund_beyond_the_payment_amount_is_refused_before_mollie(self):
        self.assertIs(self._call_unified_refund_4078(amount="150"), frappe.ValidationError)
        self.assertEqual(self.session.post_keys, [], "an over-refund reached Mollie")

    def test_a_refund_beyond_what_is_left_after_a_booked_reversal_is_refused(self):
        self._book_reversal_4078(40.0)
        self.assertIs(self._call_unified_refund_4078(amount="70"), frappe.ValidationError)
        self.assertEqual(self.session.post_keys, [])
        # Control: exactly what is left is still allowed (a real row for the wrong fix to find).
        self.assertEqual(self._call_unified_refund_4078(amount="60")["status"], "success")

    def test_a_booked_chargeback_counts_against_the_cap_too(self):
        self._book_reversal_4078(40.0, reversal_type="Chargeback")
        self.assertIs(self._call_unified_refund_4078(amount="70"), frappe.ValidationError)
        self.assertEqual(self.session.post_keys, [])

    def test_a_full_refund_request_of_an_already_partly_refunded_payment_is_refused(self):
        # No amount = "refund everything": the cap must apply to the default amount too.
        self._book_reversal_4078(40.0)
        self.assertIs(self._call_unified_refund_4078(), frappe.ValidationError)
        self.assertEqual(self.session.post_keys, [])

    def test_a_payment_without_a_payment_entry_still_gets_a_stable_key(self):
        self._use_session_4078(_RemainingSession("100.00"))
        bare_id = f"tr_bare_{frappe.generate_hash(length=8)}"
        self._call_unified_refund_4078(payment_id=bare_id, amount="5")
        self._call_unified_refund_4078(payment_id=bare_id, amount="5")
        self.assertEqual(len(self.session.post_keys), 2)
        self.assertTrue(self.session.post_keys[0])
        self.assertEqual(self.session.post_keys[0], self.session.post_keys[1])

    def _use_session_4078(self, session):
        self.session = session
        self.mollie_client_over(session)

    def test_no_pe_refund_within_amount_remaining_is_sent(self):
        session = _RemainingSession("100.00")
        self._use_session_4078(session)
        bare_id = f"tr_bare_{frappe.generate_hash(length=8)}"
        self.assertEqual(self._call_unified_refund_4078(payment_id=bare_id, amount="60")["status"], "success")
        self.assertEqual(self._call_unified_refund_4078(payment_id=bare_id, amount="100")["status"], "success")
        self.assertEqual(len(session.post_keys), 2)

    def test_no_pe_refund_above_amount_remaining_is_refused_before_mollie(self):
        session = _RemainingSession("30.00")
        self._use_session_4078(session)
        bare_id = f"tr_bare_{frappe.generate_hash(length=8)}"
        self.assertIs(self._call_unified_refund_4078(payment_id=bare_id, amount="30.01"), frappe.ValidationError)
        self.assertEqual(session.post_keys, [], "an over-refund reached Mollie")
        self.assertEqual(session.gets, 1, "the refundable amount must have been fetched")

    def test_no_pe_refund_fails_closed_when_the_payment_cannot_be_read(self):
        session = _RemainingSession(get_status=503)
        self._use_session_4078(session)
        self.expectErrorLog("Refund remaining amount unreadable")
        bare_id = f"tr_bare_{frappe.generate_hash(length=8)}"
        with self._as_admin_form_4078(payment_id=bare_id, amount="5"):
            with self.assertRaises(frappe.ValidationError) as ctx:
                unified_payment_api.initiate_refund()
        self.assertIn("Could not verify the refundable amount", str(ctx.exception))
        self.assertEqual(session.post_keys, [])

    def test_a_payment_with_a_pe_does_not_need_the_remaining_fetch(self):
        # Payments with a booked PE keep the local cap; the session here answers GET without
        # amountRemaining, so a fetch-dependent path would refuse.
        self.assertEqual(self._call_unified_refund_4078(amount="40")["status"], "success")

    def test_a_draft_payment_entry_is_not_booked_money_so_mollie_remaining_caps(self):
        draft_id = f"tr_draft_{frappe.generate_hash(length=8)}"
        self._receive_pe_4078(draft_id, 100.0, submit=False)
        session = _RemainingSession("30.00")
        self._use_session_4078(session)
        self.assertIs(self._call_unified_refund_4078(payment_id=draft_id, amount="80"), frappe.ValidationError)
        self.assertEqual(session.post_keys, [])
        self.assertEqual(session.gets, 1, "a draft must route to the Mollie-remaining cap")

    def test_several_submitted_payment_entries_for_one_payment_are_refused(self):
        shared_id = f"tr_multi_{frappe.generate_hash(length=8)}"
        self._receive_pe_4078(shared_id, 100.0)
        customer = frappe.get_doc(
            {"doctype": "Customer", "customer_name": f"Multi4078 {frappe.generate_hash(length=6)}"}
        ).insert()
        self.track_doc("Customer", customer.name)
        self._receive_pe_4078(shared_id, 40.0, party=customer.name)
        self.assertIs(self._call_unified_refund_4078(payment_id=shared_id, amount="10"), frappe.ValidationError)
        self.assertEqual(self.session.post_keys, [])

    def test_an_absent_amount_remaining_is_unreadable_with_or_without_an_amount(self):
        session = _RemainingSession(remaining=None)
        self._use_session_4078(session)
        self.expectErrorLog("Refund remaining amount unreadable")
        bare_id = f"tr_bare_{frappe.generate_hash(length=8)}"
        for form in ({"amount": "5"}, {}):
            with self._as_admin_form_4078(payment_id=bare_id, **form):
                with self.assertRaises(frappe.ValidationError) as ctx:
                    unified_payment_api.initiate_refund()
            self.assertIn("Could not verify the refundable amount", str(ctx.exception))
        self.assertEqual(session.post_keys, [])

    def test_no_pe_full_refund_sends_exactly_what_mollie_has_left(self):
        session = _RemainingSession("42.50")
        self._use_session_4078(session)
        bare_id = f"tr_bare_{frappe.generate_hash(length=8)}"
        self.assertEqual(self._call_unified_refund_4078(payment_id=bare_id)["status"], "success")
        self.assertEqual(len(session.post_keys), 1)
        self.assertEqual(session.posted_amounts, ["42.50"])

    def test_a_zero_amount_is_refused_not_read_as_a_full_refund(self):
        # Deliberate, unruled tightening (#4078): "0" used to mean "no amount" = full refund.
        for zero in ("0", 0, "0.00"):
            self.assertIs(self._call_unified_refund_4078(amount=zero), frappe.ValidationError, zero)
        self.assertEqual(self.session.post_keys, [])

    def test_access_is_unchanged(self):
        self.assertIn(unified_payment_api.initiate_refund, frappe.whitelisted)
        frappe.is_whitelisted(unified_payment_api.initiate_refund)  # raises PermissionError if refused
