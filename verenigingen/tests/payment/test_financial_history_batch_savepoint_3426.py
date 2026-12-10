"""#3426: a queued entry must not be applied for work a SAVEPOINT rollback undid.

#3223 clears the queues on a full ``frappe.db.rollback()`` (``before_rollback``), but a rollback
to a savepoint fires no callback, so entries queued inside it survive. Frappe has no savepoint
hook, so the drain validates each entry against the database right before applying it: a queued
REMOVE applies only if its Sales Invoice / Expense Claim is really cancelled (or gone). A queued
add/update already skips a missing document (invoice miss -> bounded retry, #829).

LATENT: no real caller was shown to queue inside a savepoint.

Shortcuts, stated: savepoints and their rollbacks are REAL (``frappe.database.savepoint``
against MariaDB; a raw ``frappe.db.sql("savepoint ...")`` for the raw case). The fault is a
plain ``RuntimeError`` raised by the test body inside the block, i.e. the caller failing after
queueing; nothing at or below the savepoint is patched. The history rows are produced by the
real ``Member.add_invoice_to_payment_history`` plus a real drain. The 30 s window is forced by
stamping ``_last_processed`` so entries are held until the test drains them.
"""

import frappe
from frappe.database import savepoint
from frappe.utils import now, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.ledger_rows import purge_ledger_rows
from verenigingen.utils.financial_history_batch_processor import FinancialHistoryBatchProcessor as BP


class TestDrainValidatesQueuedEntries3426(EnhancedTestCase):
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
    def _hold_drain3426():
        """Re-stamp the 30 s drain gate right before a savepoint.

        setUp's stamp expires on a slow box, and the next queue call inside the savepoint then
        drains every earlier entry there, so the rollback undoes valid writes (#4119). Each
        test queues within one cancel/insert of this stamp, far inside the 30 s gate, so no
        inline drain fires inside the savepoint.
        """
        BP._last_processed["payments"] = now()
        BP._last_processed["expenses"] = now()

    def _member3426(self):
        member = self.create_test_member(
            first_name="Save3426", last_name="Point", email="save.3426@example.com"
        )
        if not member.customer:
            customer = frappe.new_doc("Customer")
            customer.customer_name = "Save3426 Point"
            customer.customer_type = "Individual"
            customer.member = member.name
            customer.save()
            member.customer = customer.name
            member.save()
        return member

    def _submitted_invoice_in_history3426(self, member):
        invoice = self.create_test_sales_invoice(
            customer=member.customer, is_membership_invoice=1, posting_date=today()
        )
        if invoice.docstatus == 0:
            invoice.submit()
        member.add_invoice_to_payment_history(invoice.name)
        BP.force_process_all()
        self.assertIn(invoice.name, self._history3426(member))  # control: the row exists
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 1)
        return invoice

    @staticmethod
    def _history3426(member):
        member.reload()
        return [row.invoice for row in member.payment_history]

    def test_a_rolled_back_cancel_does_not_remove_the_history_row(self):
        member = self._member3426()
        invoice = self._submitted_invoice_in_history3426(member)
        self._hold_drain3426()
        with savepoint(catch=RuntimeError):
            invoice.cancel()
            BP.queue_payment_operation(member.name, invoice.name, "remove")
            raise RuntimeError("caller failed after queueing")
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 1)
        BP.force_process_all()
        self.assertIn(invoice.name, self._history3426(member))

    def test_control_a_real_cancel_still_removes_the_history_row(self):
        member = self._member3426()
        invoice = self._submitted_invoice_in_history3426(member)
        self._hold_drain3426()
        with savepoint(catch=RuntimeError):
            invoice.cancel()
            BP.queue_payment_operation(member.name, invoice.name, "remove")
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 2)
        BP.force_process_all()
        self.assertNotIn(invoice.name, self._history3426(member))

    def test_a_raw_sql_savepoint_rollback_does_no_harm(self):
        """A savepoint no wrapper could see: a live entry queued before it, a doomed one after."""
        member = self._member3426()
        live = self._submitted_invoice_in_history3426(member)
        gone = self._submitted_invoice_in_history3426(member)
        live.cancel()  # committed-in-transaction cancel: its queued removal is LIVE
        BP.queue_payment_operation(member.name, live.name, "remove")
        self._hold_drain3426()
        frappe.db.sql("savepoint raw3426")
        gone.cancel()
        BP.queue_payment_operation(member.name, gone.name, "remove")
        frappe.db.rollback(save_point="raw3426")
        self.assertEqual(frappe.db.get_value("Sales Invoice", gone.name, "docstatus"), 1)
        BP.force_process_all()
        history = self._history3426(member)
        self.assertNotIn(live.name, history)  # the live removal was NOT dropped
        self.assertIn(gone.name, history)  # the rolled-back one was NOT applied

    def test_a_removal_for_a_deleted_document_still_applies(self):
        """Gone counts as cancelled: the row of an invoice that no longer exists is removed."""
        member = self._member3426()
        invoice = self._submitted_invoice_in_history3426(member)
        invoice.cancel()
        frappe.delete_doc("Sales Invoice", invoice.name, force=True)
        # delete_doc leaves the voucher's GL / Payment Ledger rows behind (#1343/#1387).
        purge_ledger_rows("Sales Invoice", invoice.name)
        BP.queue_payment_operation(member.name, invoice.name, "remove")
        BP.force_process_all()
        self.assertNotIn(invoice.name, self._history3426(member))

    def test_a_rolled_back_add_does_not_create_a_history_row(self):
        """Add/update path (already safe): the invoice was rolled back, so no row appears."""
        member = self._member3426()
        names = []
        self._hold_drain3426()
        with savepoint(catch=RuntimeError):
            invoice = self.create_test_sales_invoice(
                customer=member.customer, is_membership_invoice=1, posting_date=today()
            )
            names.append(invoice.name)
            BP.queue_payment_operation(member.name, invoice.name, "add_update")
            raise RuntimeError("caller failed after queueing")
        self.assertFalse(frappe.db.exists("Sales Invoice", names[0]))
        BP.force_process_all()
        self.assertNotIn(names[0], self._history3426(member))

    def test_control_a_kept_add_is_applied(self):
        member = self._member3426()
        self._hold_drain3426()
        with savepoint(catch=RuntimeError):
            invoice = self.create_test_sales_invoice(
                customer=member.customer, is_membership_invoice=1, posting_date=today()
            )
            BP.queue_payment_operation(member.name, invoice.name, "add_update")
        BP.force_process_all()
        self.assertIn(invoice.name, self._history3426(member))
