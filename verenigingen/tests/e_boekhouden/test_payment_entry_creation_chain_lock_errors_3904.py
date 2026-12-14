"""#3904 (slice: payment-entry creation wrapper chain): a 1213/1205 must reach the caller at once (#958).

The chain is migration ``_create_payment_entry`` / ``PaymentProcessor.process`` ->
``consolidated.create_payment_entry`` -> ``PaymentEntryHandler.process_payment_mutation``.
The handler used to retry a lock error in place and, once the retries were spent, log and
``return None``: the ``except NON_RESUMABLE_DB_ERRORS: raise`` guards (#958) above it could never
fire, and the retry itself ran on top of a transaction the server had already rolled back (1213
destroys earlier work and savepoints; transaction_errors.py). A lock error now propagates at once,
with its class, and is NOT retried: retry belongs to the transaction owner.

Fault injected, stated: at the DRIVER (``Cursor.execute``), below every swallowing layer, on the
first ``INSERT INTO `tabPayment Entry``` (early) or ``INSERT INTO `tabGL Entry``` (late, after the
Payment Entry row exists). The lock error is injected, not provoked; for 1213 no server ROLLBACK is
issued (the real server discards the whole transaction), so "no Payment Entry left" is asserted
only for 1205, where the transaction stays live and the handler itself must undo its unit.
"""


import itertools
from unittest.mock import patch

import frappe

from verenigingen.e_boekhouden.utils.consolidated.payment_entry_creation import create_payment_entry
from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import _create_payment_entry
from verenigingen.e_boekhouden.utils.payment_processing.payment_entry_handler import PaymentEntryHandler
from verenigingen.e_boekhouden.utils.processors.payment_processor import PaymentProcessor
from verenigingen.tests.e_boekhouden.test_rest_migration_payments import (
    BANK_LEDGER,
    INCOME_LEDGER,
    _PaymentTestBase,
)

_ERRORS_3904 = {1213: frappe.QueryDeadlockError, 1205: frappe.QueryTimeoutError}
_PE_INSERT_3904 = "`tabPayment Entry`"
_GL_INSERT_3904 = "`tabGL Entry`"


def _driver_error_on_insert_3904(fragment, code, message="injected at the driver"):
    """Raise OperationalError(code, message) on EVERY INSERT whose text contains *fragment*.
    Returns (patcher, hits); ``hits`` counts the matching statements issued."""
    hits = []
    cursor_cls = frappe.db._cursor.__class__
    real_execute = cursor_cls.execute

    def execute(cursor, query, *args, **kwargs):
        if isinstance(query, str) and query.lstrip().upper().startswith("INSERT") and fragment in query:
            hits.append(query)
            raise frappe.db.OperationalError(code, message)
        return real_execute(cursor, query, *args, **kwargs)

    # Mock justified: fault injection at the driver; calls through for every other statement
    return patch.object(cursor_cls, "execute", execute), hits


class TestPaymentEntryCreationChainLockErrors3904(_PaymentTestBase):
    _seq_3904 = itertools.count(7904001)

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
            "handler": lambda m: PaymentEntryHandler(self.company, self.cost_center).process_payment_mutation(m),
        }

    def _pe_exists_3904(self, mutation):
        return frappe.db.exists("Payment Entry", {"eboekhouden_mutation_nr": str(mutation["id"])})

    def _lock_error_reaches_caller_3904(self, fragment):
        self.expectErrorLog("E-Boekhouden Payment Import")
        for name, call in self._entry_points_3904().items():
            for code, error in _ERRORS_3904.items():
                with self.subTest(entry=name, code=code, at=fragment):
                    mutation = self._mutation_3904()
                    inject, hits = _driver_error_on_insert_3904(fragment, code)
                    with inject, self.assertRaises(error):
                        call(mutation)
                    self.assertEqual(len(hits), 1, "a lock error must not be retried in place")
                    if code == 1205:
                        self.assertFalse(
                            self._pe_exists_3904(mutation), "the half-applied unit must be undone"
                        )

    def test_a_lock_error_on_the_payment_entry_insert_reaches_every_entry_point_unretried(self):
        self._lock_error_reaches_caller_3904(_PE_INSERT_3904)

    def test_a_lock_error_on_a_later_gl_entry_insert_reaches_every_entry_point_unretried(self):
        """The Payment Entry row exists by now: only a handler that undoes its own unit (1205) or
        a server that discards the transaction (1213) leaves no half-applied entry."""
        self._lock_error_reaches_caller_3904(_GL_INSERT_3904)

    def test_an_ordinary_error_is_still_a_validation_error_and_not_retried(self):
        """Control: only lock errors escape as their own class; an ordinary driver failure keeps
        the ValidationError contract and is hit exactly once. The message contains '1205' on purpose
        (the old substring match treated any such message as a lock timeout)."""
        self.expectErrorLog("E-Boekhouden Payment Import")
        self.expectErrorLog("Payment Entry Creation")
        mutation = self._mutation_3904()
        inject, hits = _driver_error_on_insert_3904(_PE_INSERT_3904, 1054, "Unknown column 'x1205'")
        with inject, self.assertRaises(frappe.ValidationError):
            create_payment_entry(mutation, self.company, self.cost_center, [])
        self.assertEqual(len(hits), 1)
        self.assertFalse(self._pe_exists_3904(mutation))

    def test_the_handler_itself_still_returns_none_for_an_ordinary_error(self):
        """Control for a 're-raise everything' fix: the handler's own contract for an ordinary
        failure is None, not an exception."""
        self.expectErrorLog("E-Boekhouden Payment Import")
        mutation = self._mutation_3904()
        inject, hits = _driver_error_on_insert_3904(_PE_INSERT_3904, 1054, "Unknown column 'x1205'")
        with inject:
            result = PaymentEntryHandler(self.company, self.cost_center).process_payment_mutation(mutation)
        self.assertIsNone(result)
        self.assertEqual(len(hits), 1)
