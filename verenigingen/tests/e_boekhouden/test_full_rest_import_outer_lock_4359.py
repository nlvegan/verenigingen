"""#4359: a 1213 / 1205 raised OUTSIDE start_full_rest_import's per-type loop must escape the call.

The outer ``except Exception`` turned it into ``{"success": False}`` (no rollback, no re-raise), so
``run_full_rest_import_job`` never saw it and Frappe's ``execute_job`` lock retry (QueryDeadlockError /
QueryTimeoutError, only when the exception escapes the job) never ran (#3060 class).

Fault injection, stated: the lock error is injected at the DRIVER (``driver_lock_fault.driver_fault``),
below ``db_set`` / ``frappe.db.sql``, on the real migration document's UPDATEs. Two sites outside the loop:
the opening "Starting REST API import..." write and the final progress write after the loop. The iterator
class is replaced by the canned fake of test_rest_orchestration_start (no HTTP). The third site named in
the issue (iterator construction) is exercised by a lock error raised from the fake's constructor seam; that
one is an injected exception, not a driver error. The control is an ORDINARY error at the same site, which
must keep returning ``success: False`` (so the fix is not "re-raise everything").
"""

from unittest.mock import patch

import frappe

from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import start_full_rest_import
from verenigingen.tests.e_boekhouden.test_rest_orchestration_start import (
    ITERATOR_TARGET,
    _FakeIterator,
    _StartImportBase,
)
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

_ROLLBACK_FOR = {1213: "ROLLBACK", 1205: None}


def _is_final_progress_write_4359(text, args):
    # db_set inlines the number: the in-loop writes are 10, the opening one 5, the final one 100
    return "`tabE-Boekhouden Migration`" in text and "`progress_percentage`=100" in text


class TestFullRestImportOuterLock4359(_StartImportBase):
    def test_lock_error_at_opening_write_escapes(self):
        for code in (1213, 1205):
            with self.subTest(code=code):
                doc = self._make_migration()
                self.expectErrorLog("eBoekhouden Import")
                with patch(ITERATOR_TARGET, new=_FakeIterator(per_type={})):
                    with driver_fault(
                        code,
                        frames={"start_full_rest_import"},
                        write_only=True,
                        match="`tabE-Boekhouden Migration`",
                        rollback_sql=_ROLLBACK_FOR[code],
                    ) as fired:
                        with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                            start_full_rest_import(doc.name, mutation_types=[1])
                self.assertTrue(fired, "the fault must have fired on the opening migration UPDATE")

    def test_lock_error_at_final_progress_write_escapes(self):
        for code in (1213, 1205):
            with self.subTest(code=code):
                doc = self._make_migration()
                self.expectErrorLog("eBoekhouden Import")
                with patch(ITERATOR_TARGET, new=_FakeIterator(per_type={})):
                    with driver_fault(
                        code,
                        frames={"start_full_rest_import"},
                        predicate=_is_final_progress_write_4359,
                        rollback_sql=_ROLLBACK_FOR[code],
                    ) as fired:
                        with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                            start_full_rest_import(doc.name, mutation_types=[1])
                self.assertTrue(fired, "the fault must have fired on the final progress UPDATE")

    def test_lock_error_at_iterator_construction_escapes(self):
        for error_class in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            with self.subTest(error=error_class.__name__):
                doc = self._make_migration()
                self.expectErrorLog("eBoekhouden Import")
                # Mock justified: the construction seam; the real constructor's own reads are not driver-injected
                with patch(ITERATOR_TARGET, side_effect=error_class()):
                    with self.assertRaises(NON_RESUMABLE_DB_ERRORS):
                        start_full_rest_import(doc.name, mutation_types=[1])

    def test_ordinary_error_outside_the_loop_still_returns_failure(self):
        """Control: only lock errors escape; any other error at the same site is still reported."""
        doc = self._make_migration()
        self.expectErrorLog("eBoekhouden Import")
        self.expectErrorLog("Error in start_full_rest_import")
        # Mock justified: the construction seam, raising an ordinary error
        with patch(ITERATOR_TARGET, side_effect=ValueError("not a lock error")):
            result = start_full_rest_import(doc.name, mutation_types=[1])
        self.assertFalse(result["success"])
        self.assertIn("not a lock error", result["error"])

    def test_lost_connection_outside_the_loop_escapes(self):
        """#731 shape at the outer handler: 2013 is not a NON_RESUMABLE_DB_ERRORS class."""
        doc = self._make_migration()
        self.expectErrorLog("eBoekhouden Import")
        # Mock justified: the construction seam, raising a real driver OperationalError(2013)
        with patch(ITERATOR_TARGET, side_effect=frappe.db.OperationalError(2013, "Lost connection")):
            with self.assertRaises(frappe.db.OperationalError):
                start_full_rest_import(doc.name, mutation_types=[1])
