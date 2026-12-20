"""
#3467: the chargeback reason Mollie supplies must survive discovery -> booking.

``book_pending_chargebacks`` hands ``chargeback.get("reason") or None`` to
``process_reversal_webhook``, which uses it for exactly one thing: the
``Chargeback <id> - Reason: <code>: <description>`` text in the booked record's
remark. Before this module no test failed when that argument was dropped (a
``reason=None`` mutant left five reversal modules green).

What Mollie documents (https://docs.mollie.com/reference/get-chargeback): a chargeback
carries ``reason: {code, description}``, e.g. ``AC04`` "Account closed". The Mollie TEST
account on this bench returned 0 chargebacks, so the payload shape is from the docs.

Only the Mollie HTTP client is stubbed. Discovery
(``UnifiedIdempotencyManager.check_payment_processing_state``) and booking
(``book_pending_chargebacks`` -> ``process_reversal_webhook``) are the real code. The
reason lands in the remark of whatever the booker writes:

* dues: Journal Entry ``user_remark``
* donation booked forward as a Payment Entry: reversing Payment Entry ``remarks``

Run:
    PYTHONPATH=<worktree> scripts/testing/run_without_credentials.sh test_site_7 \\
        verenigingen.tests.payment.test_mollie_chargeback_reason_discovery_3467
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_mollie_dues_reversal_booking import _DuesReversalFixture
from verenigingen.tests.payment.test_mollie_reversal_single_booking import (
    _ensure_mollie_named_bank_account,
)
from verenigingen.tests.payment.test_unified_idempotency_manager import (
    _FakeMollieClient,
    _FakePayment,
)
from verenigingen.tests.services.test_donation_refund_journal_entry_creator_coverage import (
    COMPANY,
    _RefundFixtureMixin,
)
from verenigingen.tests.support.mollie_settings import (
    pin_mollie_clearing_account,
    pin_mollie_settings_bank_account,
    pin_verenigingen_settings,
)
from verenigingen.verenigingen_payments.mollie.services.unified_idempotency_manager import (
    UnifiedIdempotencyManager,
)
from verenigingen.verenigingen_payments.mollie.services.webhook_wrapper_service_unified import (
    UnifiedWebhookWrapperService,
)
from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import build_reversal_key
from verenigingen.verenigingen_payments.mollie.utils.unified_payment_entry_creator import (
    create_unified_payment_entry,
)

CLIENT = "verenigingen.verenigingen_payments.mollie.core.client.MollieClient"

#: A Mollie-shaped chargeback reason: SEPA return code AC04 (closed account).
REASON_CODE = "AC04"
REASON_DESCRIPTION = "Account closed"


def _chargeback_row(chargeback_id, amount, reason):
    row = {
        "id": chargeback_id,
        "amount": {"value": f"{amount:.2f}", "currency": "EUR"},
        "createdAt": "2026-01-15T12:00:00+00:00",
        "reversedAt": None,
    }
    if reason is not None:
        row["reason"] = reason
    return row


def _discover_and_book(payment_id, chargeback_row):
    """Real discovery, then the real ``book_pending_chargebacks`` on what it found."""
    with patch(CLIENT, return_value=_FakeMollieClient(payment=_FakePayment((), [chargeback_row]))):
        state = UnifiedIdempotencyManager().check_payment_processing_state(
            payment_id, include_mollie_api=True
        )
    assert not state.chargeback_check_failed, "fixture problem: chargeback discovery failed"
    assert len(state.pending_chargebacks) == 1, "fixture problem: chargeback was not discovered"
    return UnifiedWebhookWrapperService().book_pending_chargebacks(payment_id, state)


class _ReasonAssertions:
    """The assertions shared by the dues and the donation route."""

    def _assert_reason_stored(self, remark):
        self.assertIn(f"{REASON_CODE}: {REASON_DESCRIPTION}", remark or "")

    def _book(self, chargeback_id, reason):
        results = _discover_and_book(self.payment_id, _chargeback_row(chargeback_id, self.AMOUNT, reason))
        self.assertEqual([r["status"] for r in results], ["success"], results)

    def test_the_reason_code_and_description_are_stored_on_the_booking(self):
        chargeback_id = f"chb_reason_{frappe.generate_hash(length=6)}"
        self._book(chargeback_id, {"code": REASON_CODE, "description": REASON_DESCRIPTION})
        self._assert_reason_stored(self._remark(chargeback_id))
        self.assertIn(f"Chargeback {chargeback_id} - Reason:", self._remark(chargeback_id))

    def test_control_a_chargeback_without_a_reason_stores_the_plain_description(self):
        """What the code stores when Mollie sends no reason: no 'Reason:' text, nothing invented."""
        chargeback_id = f"chb_noreason_{frappe.generate_hash(length=6)}"
        self._book(chargeback_id, None)
        remark = self._remark(chargeback_id)
        self.assertIn(f"Chargeback {chargeback_id} of", remark)
        self.assertNotIn("Reason:", remark)
        self.assertNotIn(REASON_CODE, remark)


class TestDuesChargebackReason3467(_ReasonAssertions, _DuesReversalFixture):
    """Dues: Sales Invoice forward booking, reversal is a Journal Entry."""

    AMOUNT = _DuesReversalFixture.INVOICE_AMOUNT

    def _remark(self, chargeback_id):
        names = self._journal_entries_for(chargeback_id, "chargeback")
        self.assertEqual(len(names), 1, "the chargeback was not booked exactly once")
        return frappe.db.get_value("Journal Entry", names[0], "user_remark")


class TestDonationChargebackReason3467(_ReasonAssertions, _RefundFixtureMixin, EnhancedTestCase):
    """Donation booked forward as a Payment Entry: the reversal is a Payment Entry."""

    AMOUNT = 100.0

    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("Mollie", "Bank")
        self.ensure_mode_of_payment("Mollie Refund", "Bank")
        self.clearing_account = self._ensure_clearing_account()
        self._ensure_income_account()
        self._ensure_bank_account(self.clearing_account)
        _ensure_mollie_named_bank_account()
        # Blank the bank-account setting so the by-name "Mollie" route is the one
        # taken; a leaked value (#4307) would otherwise redirect the booking (#4308).
        pin_mollie_settings_bank_account(self, "")
        self.receivable = frappe.get_value(
            "Account", {"company": COMPANY, "account_type": "Receivable", "is_group": 0}, "name"
        )
        pin_verenigingen_settings(self, company=COMPANY, donation_receivable_account=self.receivable)
        pin_mollie_clearing_account(self, self.clearing_account)

        self.donor = self._make_donor()
        frappe.get_doc("Donor", self.donor).get_or_create_customer()
        self.payment_id = f"tr_don_{frappe.generate_hash(length=8)}"
        self.donation = self._make_donation(self.donor, self.AMOUNT)
        frappe.db.set_value("Donation", self.donation.name, "payment_id", self.payment_id)
        self.donation.payment_id = self.payment_id
        forward = create_unified_payment_entry(
            donation_doc=self.donation,
            mollie_payment_id=self.payment_id,
            amount=self.AMOUNT,
            payment_type="Receive",
        )
        self.assertIsNotNone(forward, "forward Payment Entry not booked - fixture problem")

    def _remark(self, chargeback_id):
        key = build_reversal_key(self.payment_id, "chargeback", chargeback_id)
        names = frappe.get_all("Payment Entry", filters={"reference_no": key, "docstatus": ["!=", 2]}, pluck="name")
        self.assertEqual(len(names), 1, "the chargeback was not booked exactly once")
        return frappe.db.get_value("Payment Entry", names[0], "remarks")
