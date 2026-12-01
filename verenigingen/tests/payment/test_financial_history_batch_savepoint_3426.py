"""#3426: queue entries must not outlive a SAVEPOINT rollback that undid their rows.

#3223 clears the queues on a full ``frappe.db.rollback()`` (``before_rollback``), but
``rollback(save_point=...)`` only runs ``ROLLBACK TO SAVEPOINT`` and fires no callback, so
entries queued after the savepoint survived and drained later naming rows that no longer exist.

Shortcuts, stated: the savepoint and its rollback are REAL (``frappe.database.savepoint``
context manager against MariaDB). The fault is a plain ``RuntimeError`` raised by the test's
own body INSIDE the ``with`` block, i.e. the caller failing after queueing; nothing below
``savepoint()`` is patched. Entries are queued through the real public
``queue_payment_operation`` / ``queue_expense_operation`` with synthetic names. The 30 s
window is forced by stamping ``_last_processed`` so entries are held, not drained inline.
"""

import frappe
from frappe.database import savepoint
from frappe.tests import IntegrationTestCase
from frappe.utils import now

from verenigingen.utils.financial_history_batch_processor import FinancialHistoryBatchProcessor as BP


class TestQueueRestoredOnSavepointRollback3426(IntegrationTestCase):
    def setUp(self):
        super().setUp()
        saved_clock = dict(BP._last_processed)
        self.addCleanup(self._restore_clock3426, saved_clock)
        BP.reset_queues()
        self.addCleanup(BP.reset_queues)
        BP._last_processed["payments"] = now()
        BP._last_processed["expenses"] = now()

    @staticmethod
    def _restore_clock3426(saved):
        BP._last_processed.clear()
        BP._last_processed.update(saved)

    @staticmethod
    def _fail_inside_savepoint3426(queue_fn, *args):
        with savepoint(catch=RuntimeError):
            queue_fn(*args)
            raise RuntimeError("caller failed after queueing")

    def test_payment_entry_queued_inside_a_rolled_back_savepoint_is_dropped(self):
        BP.queue_payment_operation("M-3426", "INV-BEFORE", "remove")
        self._fail_inside_savepoint3426(BP.queue_payment_operation, "M-3426", "INV-INSIDE", "remove")
        self.assertNotIn("INV-INSIDE", BP._payment_queue.get("M-3426", {}))
        # Control: the entry queued BEFORE the savepoint belongs to the surviving work.
        self.assertIn("INV-BEFORE", BP._payment_queue["M-3426"])

    def test_expense_entry_queued_inside_a_rolled_back_savepoint_is_dropped(self):
        BP.queue_expense_operation("M-3426", "EXP-BEFORE", "remove")
        self._fail_inside_savepoint3426(BP.queue_expense_operation, "M-3426", "EXP-INSIDE", "remove")
        self.assertNotIn("EXP-INSIDE", BP._expense_queue.get("M-3426", {}))
        self.assertIn("EXP-BEFORE", BP._expense_queue["M-3426"])

    def test_savepoint_opened_before_the_first_entry_drops_it_too(self):
        """The queue was EMPTY when the savepoint opened (no tracking installed yet)."""
        self._fail_inside_savepoint3426(BP.queue_payment_operation, "M-3426", "INV-FIRST", "remove")
        self.assertNotIn("M-3426", BP._payment_queue)

    def test_entry_queued_inside_a_savepoint_that_is_released_is_kept(self):
        with savepoint(catch=RuntimeError):
            BP.queue_payment_operation("M-3426", "INV-KEPT", "remove")
        self.assertIn("INV-KEPT", BP._payment_queue["M-3426"])

    def test_entry_overwritten_inside_a_rolled_back_savepoint_is_restored(self):
        BP.queue_payment_operation("M-3426", "INV-SAME", "remove")
        self._fail_inside_savepoint3426(
            BP.queue_payment_operation, "M-3426", "INV-SAME", "add_update", {"attempts": 2}
        )
        self.assertEqual(BP._payment_queue["M-3426"]["INV-SAME"]["operation"], "remove")

    def test_inner_rollback_leaves_entries_of_the_outer_savepoint(self):
        with savepoint(catch=RuntimeError):
            BP.queue_payment_operation("M-3426", "INV-OUTER", "remove")
            self._fail_inside_savepoint3426(BP.queue_payment_operation, "M-3426", "INV-INNER", "remove")
        self.assertIn("INV-OUTER", BP._payment_queue["M-3426"])
        self.assertNotIn("INV-INNER", BP._payment_queue["M-3426"])

    def test_outer_rollback_after_an_inner_release_drops_both(self):
        with savepoint(catch=RuntimeError):
            with savepoint(catch=RuntimeError):
                BP.queue_payment_operation("M-3426", "INV-INNER", "remove")
            BP.queue_payment_operation("M-3426", "INV-OUTER", "remove")
            raise RuntimeError("outer fails")
        self.assertNotIn("M-3426", BP._payment_queue)

    def test_a_commit_drain_after_a_savepoint_does_not_resurrect_entries(self):
        self._fail_inside_savepoint3426(BP.queue_payment_operation, "M-3426", "INV-GONE", "remove")
        BP.queue_payment_operation("M-3426", "INV-NEXT", "remove")
        frappe.db.before_commit.run()
        self.assertNotIn("M-3426", BP._payment_queue)
        self.assertEqual(BP._savepoint_snapshots, {})
