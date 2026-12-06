"""#3904 (slice: payment-entry creation wrapper chain): a 1213/1205 must reach the caller (#958).

The chain is migration ``_create_payment_entry`` / ``PaymentProcessor.process`` ->
``consolidated.create_payment_entry`` -> ``PaymentEntryHandler.process_payment_mutation``
(retry loop). The loop used to log and ``return None`` after its final 1213/1205, so the
``except NON_RESUMABLE_DB_ERRORS: raise`` guards above it (#958) could never fire: the caller saw
``frappe.ValidationError('Payment creation returned None')``.

Fault injected, stated: at the DRIVER (``Cursor.execute``), on EVERY ``INSERT INTO `tabPayment
Entry``` statement, i.e. below the retry loop and every layer that swallows on the real path. The
deadlock is injected, not provoked, and no server ROLLBACK is issued; the question is only which
class the caller sees. This replaces the earlier #958 test, which patched the impl above them.
"""

import itertools
from unittest.mock import patch

import frappe

from verenigingen.e_boekhouden.utils.consolidated.payment_entry_creation import create_payment_entry
from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import _create_payment_entry
from verenigingen.e_boekhouden.utils.processors.payment_processor import PaymentProcessor
from verenigingen.tests.e_boekhouden.test_rest_migration_payments import (
    BANK_LEDGER,
    INCOME_LEDGER,
    _PaymentTestBase,
)

_ERRORS_3904 = {1213: frappe.QueryDeadlockError, 1205: frappe.QueryTimeoutError}


def _lock_error_on_payment_entry_insert_3904(code, times=None, message="injected at the driver"):
    """Raise OperationalError(code, message) on every `tabPayment Entry` INSERT (first *times* if given).
    Returns (patcher, hits)."""
    hits = []
    cursor_cls = frappe.db._cursor.__class__
    real_execute = cursor_cls.execute

    def execute(cursor, query, *args, **kwargs):
        if (
            isinstance(query, str)
            and query.lstrip().upper().startswith("INSERT")
            and "`tabPayment Entry`" in query
        ):
            hits.append(query)
            if times is None or len(hits) <= times:
                raise frappe.db.OperationalError(code, message)
        return real_execute(cursor, query, *args, **kwargs)

    # Mock justified: fault injection at the driver; calls through for every other statement
    return patch.object(cursor_cls, "execute", execute), hits


class TestPaymentEntryCreationChainLockErrors3904(_PaymentTestBase):
    _seq_3904 = itertools.count(7904001)

    def setUp(self):
        super().setUp()
        # Do not sleep through the retry backoff (0.5s, 1.0s) in every subTest.
        patcher = patch("time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _mutation_3904(self):
        n = next(self._seq_3904)
        return {
            "id": self._uid() + n,
            "type": 3,
            "date": frappe.utils.today(),
            "amount": 31.0,
            "ledgerId": BANK_LEDGER,
            "relationId": "REL-CUST-1",
            "invoiceNumber": "",
            "description": "chain 3904",
            "rows": [{"ledgerId": INCOME_LEDGER, "amount": 31.0, "description": "row"}],
        }

    def _entry_points_3904(self):
        return {
            "consolidated": lambda m: create_payment_entry(m, self.company, self.cost_center, []),
            "migration": lambda m: _create_payment_entry(m, self.company, self.cost_center, []),
            "processor": lambda m: PaymentProcessor(self.company, cost_center=self.cost_center).process(m),
        }

    def _no_pe_3904(self, mutation):
        self.assertFalse(frappe.db.exists("Payment Entry", {"eboekhouden_mutation_nr": str(mutation["id"])}))

    def test_a_persistent_lock_error_reaches_every_entry_point_with_its_class(self):
        self.expectErrorLog("E-Boekhouden Payment Import")
        for name, call in self._entry_points_3904().items():
            for code, error in _ERRORS_3904.items():
                with self.subTest(entry=name, code=code):
                    mutation = self._mutation_3904()
                    inject, hits = _lock_error_on_payment_entry_insert_3904(code)
                    with inject, self.assertRaises(error):
                        call(mutation)
                    self.assertGreaterEqual(len(hits), 3, "the loop must have retried to its limit")
                    self._no_pe_3904(mutation)

    def test_a_transient_deadlock_is_still_retried_and_the_payment_entry_is_created(self):
        """Control: retry is kept. One 1213 then success must still yield a Payment Entry."""
        mutation = self._mutation_3904()
        inject, hits = _lock_error_on_payment_entry_insert_3904(1213, times=1)
        with inject:
            pe = create_payment_entry(mutation, self.company, self.cost_center, [])
        self.assertGreaterEqual(len(hits), 2)
        self.assertEqual(pe.doctype, "Payment Entry")
        self.assertEqual(pe.eboekhouden_mutation_nr, str(mutation["id"]))

    def test_an_ordinary_error_is_still_a_validation_error_and_not_retried(self):
        """Control: only lock errors escape as their own class; an ordinary driver failure keeps
        the ValidationError contract and is not retried. The message contains '1205' on purpose:
        the old substring match treated any such message as a lock timeout and retried it."""
        self.expectErrorLog("E-Boekhouden Payment Import")
        self.expectErrorLog("Payment Entry Creation")
        mutation = self._mutation_3904()
        inject, hits = _lock_error_on_payment_entry_insert_3904(1054, message="Unknown column 'x1205'")
        with inject, self.assertRaises(frappe.ValidationError):
            create_payment_entry(mutation, self.company, self.cost_center, [])
        self.assertEqual(len(hits), 1, "an ordinary error must not be retried")
        self._no_pe_3904(mutation)
