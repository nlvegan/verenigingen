"""
#4009 (slice Q28-03): the default "hybrid" Mollie bulk import.

Before: hybrid booked a gross deposit for EVERY payment of any status AND a deposit
for the settlement that pays those payments out into the same bank account (double
counting), and booked failed payments.

Corrected ruling (maintainer, 2026-12-09): the bank account only receives Mollie's NET
settlement payout, with refunds, chargebacks and fees already deducted. Hybrid therefore
imports the settlement payouts ONLY (no gross payments, no separate refund/chargeback
rows). That no payment is asked for at all is pinned in
``test_mollie_bulk_import_payments_strategy_removed_4009``.

Only the Mollie HTTP boundary is stubbed (hand-written stub clients); the importer
and the Bank Transaction creator run for real.
"""

from datetime import datetime, timezone
from unittest.mock import patch

import frappe

from verenigingen.tests.payment.test_bulk_transaction_importer_sweep import (
    _BulkImporterSweepBase,
    _StubSettlementsClient,
)
from verenigingen.verenigingen_payments.services.bank_transaction_creator import BankTransactionCreator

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
        self.settlement_id = f"stl_4009c_{self.uid}"
        self.refund_id = f"re_4009c_{self.uid}"
        self.chargeback_id = f"chb_4009c_{self.uid}"

    def _settlement_4009c(self, value):
        return {
            "id": self.settlement_id,
            "reference": f"ref-{self.uid}",
            "amount": {"value": value, "currency": "EUR"},
            "settledAt": "2024-03-12T00:00:00.000Z",
        }

    def _stub_mollie(self):
        # Net of the paid 25.00, after the 10.00 refund and 5.00 chargeback
        settlement = self._settlement_4009c("10.00")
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
            [settlement], refunds, chargebacks
        )

    def _run(self, strategy):
        return self.imp.import_transactions(_FROM, _TO, strategy, self.company, self.bank_account)

    def _rows(self, **filters):
        return frappe.get_all(
            "Bank Transaction",
            filters={"bank_account": self.bank_account, "docstatus": ["!=", 2], **filters},
            fields=["name", "deposit", "withdrawal", "reference_number", "date"],
        )

    def test_hybrid_books_the_settlement_net_once(self):
        self._stub_mollie()
        self._run("hybrid")

        settlement_rows = self._rows(custom_mollie_settlement_id=self.settlement_id)
        self.assertEqual(len(settlement_rows), 1)
        self.assertEqual(settlement_rows[0].deposit, 10.0)

    def test_hybrid_books_no_refund_or_chargeback_withdrawal(self):
        """The settlement lists a refund and a chargeback, but the net payout already deducts them."""
        self._stub_mollie()
        results = self._run("hybrid")

        batch = frappe.get_all(
            "Bank Transaction",
            filters={"custom_import_batch_id": results["import_id"], "docstatus": ["!=", 2]},
            fields=["deposit", "withdrawal"],
        )
        self.assertEqual([(r.deposit, r.withdrawal) for r in batch], [(10.0, 0)])

    def test_hybrid_bank_sum_equals_the_net_payout(self):
        self._stub_mollie()
        results = self._run("hybrid")

        batch = frappe.get_all(
            "Bank Transaction",
            filters={"custom_import_batch_id": results["import_id"], "docstatus": ["!=", 2]},
            fields=["deposit", "withdrawal"],
        )
        self.assertEqual(sum(r.deposit - r.withdrawal for r in batch), 10.0)
        self.assertEqual(results["transactions"]["total_imported"], 1)

    def test_hybrid_is_idempotent(self):
        self._stub_mollie()
        self._run("hybrid")
        self._run("hybrid")

        self.assertEqual(len(self._rows(custom_mollie_settlement_id=self.settlement_id)), 1)

    def test_settlements_strategy_still_imports_settlements_only(self):
        self._stub_mollie()
        results = self._run("settlements")

        self.assertEqual(len(self._rows(custom_mollie_settlement_id=self.settlement_id)), 1)
        self.assertEqual(results["transactions"]["total_imported"], 1)

    def test_negative_settlement_is_a_withdrawal_not_a_deposit(self):
        self.imp.settlements_client = _StubSettlementsClient([self._settlement_4009c("-12.50")])
        results = self._run("hybrid")

        self.assertEqual(results["status"], "completed", results["errors"])
        rows = self._rows(custom_mollie_settlement_id=self.settlement_id)
        self.assertEqual([(r.deposit, r.withdrawal) for r in rows], [(0.0, 12.5)])

    def test_the_given_company_and_bank_account_reach_the_creator(self):
        """The booked row cannot show this: ERPNext takes its company from the Bank Account.

        The company does not exist, so no default can stand in for it.
        """
        self.expectErrorLog("Bulk Import Record")
        company = f"No Such Company 4009 {self.uid}"
        self.imp.settlements_client = _StubSettlementsClient([self._settlement_4009c("10.00")])
        with patch.object(BankTransactionCreator, "create_from_dict", return_value=None) as create:
            self.imp.import_transactions(_FROM, _TO, "hybrid", company, self.bank_account)

        create.assert_called_once()
        self.assertEqual(
            (create.call_args.kwargs["company"], create.call_args.kwargs["bank_account"]),
            (company, self.bank_account),
        )
