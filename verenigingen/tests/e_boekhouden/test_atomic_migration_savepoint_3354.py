"""#3354: atomic_migration_operation must roll back its savepoint on a 1205 before re-raising.

A 1205 (``innodb_rollback_on_timeout=0``) rolls back only the statement, so a draft Payment Entry
written earlier in the block would survive the re-raise and be committed later by an unrelated
commit (no Bank Transaction, and the next import's duplicate check treats it as processed). A 1213
discards the whole transaction INCLUDING the savepoint, so the rollback must tolerate a missing
savepoint and the ORIGINAL lock error, never a 1305, must propagate.

Probe shortcut, stated: the lock error is injected at the DRIVER (the #3029 injector) on a real
Payment Entry write; no server ROLLBACK is issued for 1213. The "savepoint destroyed by 1213" case
is reproduced with ``RELEASE SAVEPOINT atomic_migration`` (no commit, so nothing leaks).
"""

import itertools
from unittest.mock import patch

import frappe
from frappe.utils import nowdate

from verenigingen.e_boekhouden.utils.security_helper import atomic_migration_operation
from verenigingen.tests.e_boekhouden.test_party_creation_lock_errors_3029 import _lock_error_at_driver_3029
from verenigingen.tests.e_boekhouden.test_payment_processor_sweep import _PayProcBase

_ERRORS_3354 = {1213: frappe.QueryDeadlockError, 1205: frappe.QueryTimeoutError}


class TestAtomicMigrationSavepoint3354(_PayProcBase):
    _seq_3354 = itertools.count(7435401)

    def _draft_pe_3354(self, n):
        pe = frappe.new_doc("Payment Entry")
        pe.payment_type = "Internal Transfer"
        pe.company = self.company
        pe.posting_date = nowdate()
        pe.paid_from = self.bank
        pe.paid_to = self.bank2
        pe.paid_amount = pe.received_amount = 25.0
        pe.source_exchange_rate = pe.target_exchange_rate = 1
        pe.reference_no = f"PROBE-3354-{n}"
        pe.reference_date = nowdate()
        pe.eboekhouden_mutation_nr = str(n)
        pe.insert()
        return pe

    def _pe_exists_3354(self, n):
        return frappe.db.exists("Payment Entry", {"eboekhouden_mutation_nr": str(n)})

    def test_a_lock_timeout_at_a_payment_entry_write_rolls_the_earlier_draft_back(self):
        """1205 only: an injected 1213 issues no server ROLLBACK, whereas the real one discards the
        transaction, so a surviving draft there would be an artefact of the injection."""
        for code, error in {1205: frappe.QueryTimeoutError}.items():
            with self.subTest(code=code):
                n = next(self._seq_3354)
                inject = hits = None
                with self.assertRaises(error):
                    with atomic_migration_operation("payment_processing"):
                        pe = self._draft_pe_3354(n)
                        self.assertTrue(self._pe_exists_3354(n), "fixture: the draft was really written")
                        inject, hits = _lock_error_at_driver_3029("`tabPayment Entry`", ("UPDATE",), code)
                        with inject:
                            frappe.db.set_value("Payment Entry", pe.name, "remarks", "second write")
                self.assertTrue(hits, "the injection must have fired")
                self.assertFalse(self._pe_exists_3354(n), "the draft Payment Entry must not be stranded")

    def test_a_missing_savepoint_still_propagates_the_original_lock_error(self):
        """1213 destroys the savepoint; an explicit RELEASE does the same here. The caller must see
        the 1213/1205, not a 1305 from the rollback."""
        self.expectErrorLog("Savepoint rollback skipped")
        for code, error in _ERRORS_3354.items():
            with self.subTest(code=code):
                n = next(self._seq_3354)
                with self.assertRaises(error):
                    with atomic_migration_operation("payment_processing"):
                        self._draft_pe_3354(n)
                        # Destroys the savepoint without committing, as a 1213 does
                        frappe.db.sql("RELEASE SAVEPOINT atomic_migration")
                        raise error("injected")

    def test_an_ordinary_error_still_rolls_back_and_propagates(self):
        """Control: unchanged behaviour for a non-lock error, with a real draft row to lose."""
        n = next(self._seq_3354)
        with self.assertRaises(ValueError):
            with atomic_migration_operation("payment_processing"):
                self._draft_pe_3354(n)
                self.assertTrue(self._pe_exists_3354(n))
                raise ValueError("ordinary")
        self.assertFalse(self._pe_exists_3354(n))

    def test_a_failing_rollback_does_not_replace_the_original_lock_error(self):
        """If the rollback itself raises something else, the caller must still see the lock error."""
        self.expectErrorLog("Atomic migration savepoint rollback failed")
        n = next(self._seq_3354)
        # Mock justified: the rollback helper's own failure modes are not reproducible on demand
        with patch(
            "verenigingen.e_boekhouden.utils.security_helper.rollback_to_savepoint",
            side_effect=ValueError("rollback blew up"),
        ):
            with self.assertRaises(frappe.QueryTimeoutError):
                with atomic_migration_operation("payment_processing"):
                    self._draft_pe_3354(n)
                    raise frappe.QueryTimeoutError("injected")
