"""#4343: BankTransactionCreator.create_from_dict must re-raise a 1205 like a 1213 (ruling #3308).

It re-raised only QueryDeadlockError; a 1205 fell to the generic handler and returned None, so
PaymentEntryHandler logged "proceeding with Payment Entry only" and the Payment Entry was submitted
with no Bank Transaction.

Fault injected, stated: at the DRIVER (``Cursor.execute``), on the first ``INSERT INTO `tabBank
Transaction``` issued by the REAL ``create_from_dict`` (through secure_document_operation, no mock on
any layer). The error is injected, not provoked.

Scope, stated: this tests the CREATOR. The caller (PaymentEntryHandler._create_bank_transaction_for_payment)
still catches only QueryDeadlockError on develop, so end to end a 1205 is still logged and swallowed
there until the #3354 revive re-raises it in the handler; that file is not edited here.
"""

import itertools
from unittest.mock import patch

import frappe
from frappe.utils import nowdate

from verenigingen.tests.e_boekhouden.test_payment_entry_creation_chain_lock_errors_3904 import (
    _driver_error_on_insert_3904,
)
from verenigingen.tests.e_boekhouden.test_payment_processor_sweep import _PayProcBase
from verenigingen.verenigingen_payments.services.bank_transaction_creator import BankTransactionCreator

_BT_INSERT_4343 = "`tabBank Transaction`"


class TestBankTransactionCreatorLockTimeout4343(_PayProcBase):
    _seq_4343 = itertools.count(7434001)

    def _reference_4343(self):
        return f"EB-{next(self._seq_4343)}"

    def _create_4343(self, reference):
        return BankTransactionCreator().create_from_dict(
            {
                "date": nowdate(),
                "amount": 33.0,
                "currency": "EUR",
                "description": "creator 4343",
                "reference_number": reference,
            },
            bank_account=self.bank_account,
            company=self.company,
            source_type="E-Boekhouden Import",
        )

    def _bt_rows_4343(self, reference):
        return frappe.db.count("Bank Transaction", {"reference_number": reference})

    def test_a_lock_error_on_the_bank_transaction_insert_reaches_the_caller(self):
        for code, error in ((1205, frappe.QueryTimeoutError), (1213, frappe.QueryDeadlockError)):
            with self.subTest(code=code):
                reference = self._reference_4343()
                inject, hits = _driver_error_on_insert_3904(_BT_INSERT_4343, code)
                with inject, self.assertRaises(error):
                    self._create_4343(reference)
                self.assertEqual(len(hits), 1, "a lock error must not be retried in place")
                self.assertEqual(self._bt_rows_4343(reference), 0)

    def test_an_error_reaching_the_generic_handler_still_returns_none(self):
        """Control: only lock errors escape. A non-lock exception reaches the generic handler, which
        keeps its log-and-None contract (a raise-everything fix fails here). A 1054 on the INSERT
        would NOT do: secure_document_operation absorbs it as success=False, never reaching the
        handler, so the exception is stood in for."""
        self.expectErrorLog("Bank Transaction Creation Error")
        reference = self._reference_4343()
        # Mock justified: ordinary-error control; the lock-error test above uses the real driver path
        with patch("verenigingen.utils.secure_operations.secure_document_operation", side_effect=ValueError("ordinary")):
            self.assertIsNone(self._create_4343(reference))
        self.assertEqual(self._bt_rows_4343(reference), 0)
        self.assertTrue(self._create_4343(reference), "the same call must succeed without the fault")
