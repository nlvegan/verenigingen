"""A Mollie settlement with a missing or unparseable amount is REFUSED, never booked as 0.00 (#4273).

Maintainer ruling 2026-12-11 (#4224): a missing amount is refused. #4212 applied it to balance
transactions; this is the settlement path. Real processor and real Settlement/Amount models; only
the Mollie client, the settlement cache, the config/duplicate lookups and the Bank Transaction
creator are faked (the same boundary as the tier-1 unit module). The fault is injected in the
Mollie-shaped payload: the ``amount`` key removed, or its ``value`` garbled.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.core.models.settlement import Settlement
from verenigingen.verenigingen_payments.mollie.tests.test_settlement_bank_transaction_processor_unit import (
    _FakeBTCreator,
    _FakeCache,
    _FakeSettlementsClient,
    _make_processor,
)

_GONE = object()


class TestSettlementMissingAmountIsRefused4273(EnhancedTestCase):
    ERROR_TITLE = "Settlement Amount Invalid"

    def _settlement_4273(self, amount=None, sid=None):
        data = {
            "id": sid or f"stl_{frappe.generate_hash(length=10)}",
            "reference": "1234.5678.90",
            "status": "paidout",
            "settledAt": "2025-01-15T10:00:00+00:00",
        }
        if amount is not _GONE:
            data["amount"] = amount if amount is not None else {"value": "100.00", "currency": "EUR"}
        return Settlement(data)

    def _processor_4273(self, settlement):
        proc = _make_processor(
            settlements_client=_FakeSettlementsClient(),
            cache=_FakeCache(settlement=settlement),
            bt=_FakeBTCreator(bt_name="BT-NEW"),
        )
        proc._validate_configuration = lambda: {"status": "valid", "bank_account": "M", "company": "C"}
        proc._check_existing_bank_transaction = lambda sid: {"exists": False, "name": None}
        proc._link_payment_entries = lambda *a, **k: {"linked_payment_entries": 0}
        return proc

    def _error_rows_4273(self, settlement_id):
        return frappe.get_all(
            "Error Log",
            filters={"method": self.ERROR_TITLE, "error": ["like", f"%Settlement {settlement_id} %"]},
            pluck="name",
        )

    def _assert_refused_4273(self, amount):
        settlement = self._settlement_4273(amount)
        proc = self._processor_4273(settlement)
        self.expectErrorLog(self.ERROR_TITLE)
        out = proc.process_settlement_deposit(settlement_id=settlement.id)
        self.assertEqual(out["status"], "error", out)
        self.assertEqual(proc.bank_tx_creator.calls, [], "a Bank Transaction was booked")
        self.assertEqual(len(self._error_rows_4273(settlement.id)), 1)

    def test_missing_amount_is_refused(self):
        self._assert_refused_4273(_GONE)

    def test_unparseable_amount_is_refused(self):
        for bad in ("abc", "", "NaN", "Infinity", None, 10):
            with self.subTest(value=bad):
                self._assert_refused_4273({"value": bad, "currency": "EUR"})

    def test_the_same_bad_settlement_retried_is_refused_each_time_with_one_audit_row(self):
        settlement = self._settlement_4273(_GONE)
        proc = self._processor_4273(settlement)
        self.expectErrorLog(self.ERROR_TITLE)
        for run in (1, 2):
            out = proc.process_settlement_deposit(settlement_id=settlement.id)
            self.assertEqual(out["status"], "error", f"run {run}: {out}")
        self.assertEqual(proc.bank_tx_creator.calls, [])
        self.assertEqual(len(self._error_rows_4273(settlement.id)), 1)

    def test_a_real_amount_still_books(self):
        settlement = self._settlement_4273({"value": "100.00", "currency": "EUR"})
        proc = self._processor_4273(settlement)
        out = proc.process_settlement_deposit(settlement_id=settlement.id)
        self.assertEqual(out["status"], "success", out)
        self.assertEqual(proc.bank_tx_creator.calls[0]["settlement_amount"], 100.0)
        self.assertEqual(self._error_rows_4273(settlement.id), [])

    def test_a_present_zero_amount_is_not_treated_as_missing(self):
        # Control for the wrong fix "refuse anything falsy": a present 0.00 is not a MISSING amount.
        # This issue does not change what happens to a genuine zero.
        settlement = self._settlement_4273({"value": "0.00", "currency": "EUR"})
        proc = self._processor_4273(settlement)
        out = proc.process_settlement_deposit(settlement_id=settlement.id)
        self.assertEqual(out["status"], "success", out)
        self.assertEqual(self._error_rows_4273(settlement.id), [])
