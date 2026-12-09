"""
#4009 (slice Q28-03): the default "hybrid" Mollie bulk import.

Before: hybrid booked a gross deposit for EVERY payment of any status AND a deposit
for the settlement that pays those payments out into the same bank account (double
counting), booked failed payments, and never booked refunds or chargebacks.

Ruling (maintainer, 2026-12-08): hybrid imports settlements (net) plus
refunds/chargebacks and NO gross payments. The "payments" and "settlements"
strategies are unchanged.

Only the Mollie HTTP boundary is stubbed (hand-written stub clients); the importer
and the Bank Transaction creator run for real.
"""

from datetime import datetime, timezone

import frappe

from verenigingen.tests.payment.test_bulk_transaction_importer_sweep import (
    _BulkImporterSweepBase,
    _payment,
    _StubPaymentsClient,
    _StubSettlementsClient,
)
from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import build_reversal_key

_FROM = datetime(2024, 3, 1, tzinfo=timezone.utc)
_TO = datetime(2024, 3, 31, tzinfo=timezone.utc)


class _SettlementsWithReversalsStub(_StubSettlementsClient):
    """Settlements plus the per-settlement refund/chargeback listings (HTTP boundary)."""

    def __init__(self, settlements, refunds=(), chargebacks=()):
        super().__init__(settlements)
        self._refunds = list(refunds)
        self._chargebacks = list(chargebacks)

    def list_settlement_refunds(self, settlement_id, limit=250):
        return list(self._refunds)

    def list_settlement_chargebacks(self, settlement_id, limit=250):
        return list(self._chargebacks)


class TestHybridImportsSettlementsAndReversalsOnly(_BulkImporterSweepBase):
    def setUp(self):
        super().setUp()
        self.paid_id = f"tr_4009c_paid_{self.uid}"
        self.failed_id = f"tr_4009c_failed_{self.uid}"
        self.settlement_id = f"stl_4009c_{self.uid}"
        self.refund_id = f"re_4009c_{self.uid}"
        self.chargeback_id = f"chb_4009c_{self.uid}"
        self.refund_key = build_reversal_key(self.paid_id, "refund", self.refund_id)
        self.chargeback_key = build_reversal_key(self.paid_id, "chargeback", self.chargeback_id)

    def _stub_mollie(self, with_reversals=True):
        # The paid payment (25.00) and a FAILED one (25.00) are what a payments listing returns.
        self.imp.payments_client = _StubPaymentsClient(
            [
                _payment(self.paid_id, value="25.00"),
                _payment(self.failed_id, value="25.00", status="failed"),
            ]
        )
        settlement = {
            "id": self.settlement_id,
            "reference": f"ref-{self.uid}",
            # Net of the paid 25.00, after the 10.00 refund and 5.00 chargeback
            "amount": {"value": "10.00", "currency": "EUR"},
            "settledAt": "2024-03-12T00:00:00.000Z",
        }
        refunds = [
            {
                "id": self.refund_id,
                "paymentId": self.paid_id,
                "amount": {"value": "10.00", "currency": "EUR"},
                "createdAt": "2024-03-11T09:00:00.000Z",
                "status": "refunded",
            }
        ]
        chargebacks = [
            {
                "id": self.chargeback_id,
                "paymentId": self.paid_id,
                "amount": {"value": "5.00", "currency": "EUR"},
                "createdAt": "2024-03-11T10:00:00.000Z",
            }
        ]
        self.imp.settlements_client = _SettlementsWithReversalsStub(
            [settlement], refunds if with_reversals else [], chargebacks if with_reversals else []
        )

    def _run(self, strategy):
        return self.imp.import_transactions(_FROM, _TO, strategy, self.company, self.bank_account)

    def _rows(self, **filters):
        return frappe.get_all(
            "Bank Transaction",
            filters={"bank_account": self.bank_account, "docstatus": ["!=", 2], **filters},
            fields=["name", "deposit", "withdrawal", "reference_number", "date"],
        )

    def _payment_rows(self):
        return [
            r
            for r in self._rows()
            if r.reference_number in (self.paid_id, self.failed_id)
        ]

    def test_hybrid_books_no_gross_payment_and_no_failed_payment(self):
        self._stub_mollie()
        results = self._run("hybrid")

        self.assertEqual(results["status"], "completed", results.get("errors"))
        self.assertEqual(self._payment_rows(), [], "hybrid must not book gross payments of any status")
        self.assertEqual(results["transactions"]["payments_imported"], 0)

    def test_hybrid_books_the_settlement_net_once(self):
        self._stub_mollie()
        self._run("hybrid")

        settlement_rows = self._rows(custom_mollie_settlement_id=self.settlement_id)
        self.assertEqual(len(settlement_rows), 1)
        self.assertEqual(settlement_rows[0].deposit, 10.0)

    def test_hybrid_books_refund_and_chargeback_under_the_reversal_key(self):
        self._stub_mollie()
        results = self._run("hybrid")

        refund = self._rows(reference_number=self.refund_key)
        chargeback = self._rows(reference_number=self.chargeback_key)
        self.assertEqual([(r.withdrawal, r.deposit) for r in refund], [(10.0, 0)])
        self.assertEqual([(r.withdrawal, r.deposit) for r in chargeback], [(5.0, 0)])
        self.assertEqual(results["transactions"]["total_imported"], 3)

    def test_refund_is_booked_although_its_payment_already_has_a_bank_transaction(self):
        """The payment id is a key too: a refund keyed by it would be swallowed (Q28-04)."""
        self._stub_mollie()
        self._run("payments")  # an earlier payments import leaves BTs keyed by the payment ids
        self.assertEqual(len(self._payment_rows()), 2)

        self._run("hybrid")

        self.assertEqual(len(self._rows(reference_number=self.refund_key)), 1)

    def test_hybrid_is_idempotent_for_reversals(self):
        self._stub_mollie()
        self._run("hybrid")
        self._run("hybrid")

        self.assertEqual(len(self._rows(reference_number=self.refund_key)), 1)
        self.assertEqual(len(self._rows(reference_number=self.chargeback_key)), 1)
        self.assertEqual(len(self._rows(custom_mollie_settlement_id=self.settlement_id)), 1)

    def test_failed_refund_is_not_booked(self):
        self._stub_mollie()
        self.imp.settlements_client._refunds[0]["status"] = "failed"
        self._run("hybrid")

        self.assertEqual(self._rows(reference_number=self.refund_key), [])

    # ---- the other strategies are untouched ---------------------------------
    def test_payments_strategy_still_imports_every_payment(self):
        self._stub_mollie()
        self._run("payments")

        self.assertEqual(len(self._payment_rows()), 2)
        self.assertEqual(self._rows(reference_number=self.refund_key), [])

    def test_settlements_strategy_still_imports_settlements_only(self):
        self._stub_mollie()
        results = self._run("settlements")

        self.assertEqual(len(self._rows(custom_mollie_settlement_id=self.settlement_id)), 1)
        self.assertEqual(self._payment_rows(), [])
        self.assertEqual(self._rows(reference_number=self.refund_key), [])
        self.assertEqual(results["transactions"]["total_imported"], 1)

    def test_hybrid_estimate_does_not_count_payments(self):
        self._stub_mollie()
        estimate = self.imp.estimate_import_size(_FROM, _TO, "hybrid")

        self.assertNotIn("estimated_payments", estimate)
