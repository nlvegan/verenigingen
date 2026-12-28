"""A Bank Transaction that the overwrite cannot delete fails the overwrite (#4635, failed-write gate).

``_import_mutation_unit`` deletes two kinds of bank line of the mutation it replaces: an ORPHANED one
(reference ``EB-<mutation>``, no linked payment) and the ones linked to the Payment Entry it cancels.
Both used to swallow a failed delete (``frappe.logger().warning``) and carry on, inside what is now one
atomic unit. The payment importer reuses a bank line it finds by reference (``_create_and_link_bank_
transaction``), so the swallow re-linked the STALE line (old amount) to the new payment and the overwrite
reported success.

Faults are injected below ``frappe.db.sql`` with the shared ``driver_fault`` fixture; only the HTTP layer is
stubbed. Probe shortcut, said here once: the orphaned bank line is made by deleting the link row of an
importer-made line (``Bank Transaction Payments``), the state legacy imports left behind.

Run with:
    cd /home/frappeuser/frappe-bench && PYTHONPATH=<worktree> bench --site test_site_2 run-tests \
        --app verenigingen --module verenigingen.tests.e_boekhouden.test_import_single_mutation_bank_line_delete_4635
"""

from unittest.mock import patch

import frappe
import MySQLdb
from frappe.utils import flt

from verenigingen.e_boekhouden.doctype.e_boekhouden_migration import e_boekhouden_migration
from verenigingen.e_boekhouden.utils.overwrite_rebook import _hold_state
from verenigingen.e_boekhouden.utils.security_helper import DEFER_COMMIT_FLAG
from verenigingen.tests.e_boekhouden.test_import_single_mutation_rebook_payments_4635 import (
    _EXPECTED_ERROR_LOGS_4635,
    _books_state_4635,
    _delete_of_4635,
    _RebookBase,
)
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault


def _bank_line_fault_4635(line, code=None):
    """Fail the delete of the Bank Transaction ``line`` (an ordinary error by default, else a lock error)."""
    only_this_line = _delete_of_4635("Bank Transaction", line)
    if code:
        return driver_fault(
            code, predicate=only_this_line, write_only=True, rollback_sql="ROLLBACK" if code == 1213 else None
        )
    return driver_fault(
        1064,
        predicate=only_this_line,
        write_only=True,
        persistent=True,
        error_class=MySQLdb.ProgrammingError,
    )


class _BankLineBase(_RebookBase):
    def _book_paid_invoice_4635(self):
        invoice_mutation, payments, doctype, _invoice = self._book_invoice_with_payments_4635(amounts=(100.0,))
        return invoice_mutation, payments[0], doctype

    def _bank_line_4635(self, payment_mutation):
        return frappe.db.get_value("Bank Transaction", {"reference_number": f"EB-{payment_mutation['id']}"}, "name")

    def _orphan_the_bank_line_4635(self, payment_mutation):
        line = self._bank_line_4635(payment_mutation)
        frappe.db.delete("Bank Transaction Payments", {"parent": line})
        self._create_commit_point_4635()
        return line

    def _assert_nothing_left_held_4635(self):
        self.assertIsNone(frappe.flags.get(DEFER_COMMIT_FLAG))
        self.assertIsNone(_hold_state())


class TestAnOrdinaryFailedBankLineDeleteFailsTheOverwrite(_BankLineBase):
    def test_a_linked_bank_line_that_cannot_be_deleted_restores_everything(self):
        _invoice_mutation, payment_mutation, _doctype = self._book_paid_invoice_4635()
        before = _books_state_4635(self.company)
        payment_mutation["rows"][0]["amount"] = 70.0  # the provider corrected the amount
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)

        with _bank_line_fault_4635(self._bank_line_4635(payment_mutation)) as fired:
            result = self._import(payment_mutation, overwrite_existing=True)

        self.assertTrue(fired)
        self.assertFalse(result["success"], result)
        self._assert_unrefused_state_unchanged_4635(before, "after a bank line that could not be deleted")
        self._assert_nothing_left_held_4635()

    def test_an_orphaned_bank_line_that_cannot_be_deleted_restores_everything(self):
        _invoice_mutation, payment_mutation, _doctype = self._book_paid_invoice_4635()
        self._orphan_the_bank_line_4635(payment_mutation)
        before = _books_state_4635(self.company)
        payment_mutation["rows"][0]["amount"] = 70.0
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)

        with _bank_line_fault_4635(self._bank_line_4635(payment_mutation)) as fired:
            result = self._import(payment_mutation, overwrite_existing=True)

        self.assertTrue(fired)
        self.assertFalse(result["success"], result)
        self._assert_unrefused_state_unchanged_4635(before, "after an orphaned bank line that could not be deleted")
        self._assert_nothing_left_held_4635()


class TestAHealthyOverwriteReplacesTheBankLine(_BankLineBase):
    """Controls: the faults above must not be what makes the overwrite refuse."""

    def test_a_linked_bank_line_is_replaced_with_the_providers_amount(self):
        _invoice_mutation, payment_mutation, _doctype = self._book_paid_invoice_4635()
        payment_mutation["rows"][0]["amount"] = 70.0

        result = self._import(payment_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        line = self._bank_line_4635(payment_mutation)
        self.assertEqual(frappe.db.count("Bank Transaction", {"reference_number": f"EB-{payment_mutation['id']}"}), 1)
        self.assertEqual(flt(frappe.db.get_value("Bank Transaction", line, "deposit")), 70.0)

    def test_an_orphaned_bank_line_is_replaced_with_the_providers_amount(self):
        _invoice_mutation, payment_mutation, _doctype = self._book_paid_invoice_4635()
        self._orphan_the_bank_line_4635(payment_mutation)
        payment_mutation["rows"][0]["amount"] = 70.0

        result = self._import(payment_mutation, overwrite_existing=True)

        self.assertTrue(result["success"], result)
        line = self._bank_line_4635(payment_mutation)
        self.assertEqual(frappe.db.count("Bank Transaction", {"reference_number": f"EB-{payment_mutation['id']}"}), 1)
        self.assertEqual(flt(frappe.db.get_value("Bank Transaction", line, "deposit")), 70.0)
        self.assertTrue(frappe.get_all("Bank Transaction Payments", filters={"parent": line}))


class TestALockErrorOnABankLineDeleteReachesTheRequestLayer(_BankLineBase):
    """A 1213 has already discarded the transaction, savepoint included; a 1205 undid one statement. Neither may
    be turned into "carry on and book the replacement" (the handlers here used to catch both)."""

    def _run_4635(self, orphaned, code, error_class):
        _invoice_mutation, payment_mutation, _doctype = self._book_paid_invoice_4635()
        if orphaned:
            self._orphan_the_bank_line_4635(payment_mutation)
        before = _books_state_4635(self.company)
        payment_mutation["rows"][0]["amount"] = 70.0

        with _bank_line_fault_4635(self._bank_line_4635(payment_mutation), code) as fired:
            with self.assertRaises(error_class):
                self._import(payment_mutation, overwrite_existing=True)

        self.assertTrue(fired)
        frappe.db.rollback()  # what the request layer does with the propagated error
        self._assert_unrefused_state_unchanged_4635(before, f"after a lock error {code}")
        self._assert_nothing_left_held_4635()

    def test_a_lock_wait_timeout_on_a_linked_bank_line(self):
        self._run_4635(False, 1205, frappe.QueryTimeoutError)

    def test_a_deadlock_on_a_linked_bank_line(self):
        self._run_4635(False, 1213, frappe.QueryDeadlockError)

    def test_a_lock_wait_timeout_on_an_orphaned_bank_line(self):
        self._run_4635(True, 1205, frappe.QueryTimeoutError)

    def test_a_deadlock_on_an_orphaned_bank_line(self):
        self._run_4635(True, 1213, frappe.QueryDeadlockError)


class TestTheTwoHandlersThatReportAFailedOverwrite(_BankLineBase):
    """``_import_mutation_unit`` has two broad handlers around the overwrite that the failed-write validator
    reads as RETURNS_TRUTHY because they ``return unrestored`` (a local). Each returns a failure dict in
    EVERY path: ``_rollback_overwrite`` gives back either None (restored: the handler returns its own
    ``{"success": False}``) or its own ``{"success": False}`` (not restorable). Pinned here per handler."""

    def _error_log_titles_4635(self, like):
        return frappe.get_all("Error Log", filters={"method": ["like", like]}, pluck="method")

    def _unpaid_invoice_4635(self):
        mutation = self._sales_invoice_mutation(f"EBOW-{self._new_id()}")
        self.assertTrue(self._import(mutation)["success"])
        self._create_commit_point_4635()
        return mutation

    def _delete_handler_4635(self, rollback_works):
        """The per-document delete handler: the old invoice cannot be deleted."""
        mutation = self._unpaid_invoice_4635()
        invoice_name = self._doc("Sales Invoice", mutation).name
        before = _books_state_4635(self.company)
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)
        fault = driver_fault(
            1064,
            predicate=_delete_of_4635("Sales Invoice", invoice_name),
            write_only=True,
            persistent=True,
            error_class=MySQLdb.ProgrammingError,
        )
        with fault as fired:
            if rollback_works:
                result = self._import(mutation, overwrite_existing=True)
            else:
                with patch.object(e_boekhouden_migration, "rollback_to_savepoint", return_value=False):
                    result = self._import(mutation, overwrite_existing=True)
        self.assertTrue(fired)
        self.assertFalse(result["success"], result)
        return mutation, before, result

    def test_the_delete_handler_restores_and_reports(self):
        mutation, before, result = self._delete_handler_4635(True)

        self.assertIn("Failed to delete existing Sales Invoice", result["error"])
        self.assertTrue(self._error_log_titles_4635("Failed to delete Sales Invoice%"))
        self._assert_unrefused_state_unchanged_4635(before, "after a document that could not be deleted")

    def test_the_delete_handler_reports_a_rollback_that_could_not_restore(self):
        _mutation, _before, result = self._delete_handler_4635(False)

        self.assertIn("rollback could not be completed", result["error"])

    def _outer_handler_4635(self, rollback_works):
        """The outer handler: the failure happens after the delete, outside any inner handler. A raise in the
        ledger-document check (``_REPLACEMENT_DOCTYPES``) is not natural; the bank-line delete of a PAYMENT
        overwrite is, now that it has no handler of its own."""
        _invoice_mutation, payment_mutation, _doctype = self._book_paid_invoice_4635()
        before = _books_state_4635(self.company)
        self.expectErrorLog(*_EXPECTED_ERROR_LOGS_4635)
        orphan = self._orphan_the_bank_line_4635(payment_mutation)
        self.assertTrue(orphan)
        before = _books_state_4635(self.company)
        with _bank_line_fault_4635(self._bank_line_4635(payment_mutation)) as fired:
            if rollback_works:
                result = self._import(payment_mutation, overwrite_existing=True)
            else:
                with patch.object(e_boekhouden_migration, "rollback_to_savepoint", return_value=False):
                    result = self._import(payment_mutation, overwrite_existing=True)
        self.assertTrue(fired)
        self.assertFalse(result["success"], result)
        return before, result

    def test_the_outer_handler_restores_and_reports(self):
        before, result = self._outer_handler_4635(True)

        self.assertIn("Unexpected error importing mutation", result["error"])
        self.assertTrue(self._error_log_titles_4635("Import Error - Mutation%"))
        self._assert_unrefused_state_unchanged_4635(before, "after the outer handler")

    def test_the_outer_handler_reports_a_rollback_that_could_not_restore(self):
        _before, result = self._outer_handler_4635(False)

        self.assertIn("rollback could not be completed", result["error"])
