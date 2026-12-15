"""#3199: ``_get_ledger_code_from_id`` must let a 1213/1205 reach the caller.

Moved verbatim from the deleted ``test_transaction_utils_invoice_lines.py`` (#3062): this class
never touched ``transaction_utils``; it drives the LIVE ``eboekhouden_rest_full_migration``
lookup and its ``except NON_RESUMABLE_DB_ERRORS: raise``.

Run with:
    bench --site test_site_9 run-tests --app verenigingen \
        --module verenigingen.tests.e_boekhouden.test_ledger_code_lookup_lock_errors_3199
"""

from unittest import mock

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

COMPANY = "TEST EBkh TxLines Co"


class TestLedgerCodeLookupReraisesLockErrors3199(EnhancedTestCase):
    """#3199 defect 1: a 1213/1205 from the mapping fetch became "Missing Account
    Mapping". The fault is INJECTED into the fetch helper (the layer #3060 makes
    re-raise); the lookup, the mapping table query and the throw are real."""

    UNMAPPED = "EBTL-3199-NOMAP"

    def _lookup3199(self, side_effect):
        from verenigingen.e_boekhouden.utils import eboekhouden_rest_full_migration as mig

        self.assertFalse(
            frappe.db.exists("E-Boekhouden Ledger Mapping", {"ledger_id": self.UNMAPPED}),
            "fixture precondition: the ledger id must be unmapped",
        )
        # Mock justified: fault injection at the network/DB-fetch helper.
        with mock.patch.object(mig, "_fetch_and_create_missing_ledger_mapping", side_effect=side_effect):
            return mig._get_ledger_code_from_id(self.UNMAPPED, COMPANY, [])

    def test_deadlock_propagates(self):
        with self.assertRaises(frappe.QueryDeadlockError):
            self._lookup3199(frappe.QueryDeadlockError("1213"))

    def test_lock_wait_timeout_propagates(self):
        with self.assertRaises(frappe.QueryTimeoutError):
            self._lookup3199(frappe.QueryTimeoutError("1205"))

    def test_ordinary_failure_still_ends_in_the_mapping_throw(self):
        """Control: a non-lock error keeps the old contract."""
        with self.assertRaises(frappe.ValidationError) as ctx:
            self._lookup3199(RuntimeError("api down"))
        self.assertIn("No account mapping found", str(ctx.exception))
