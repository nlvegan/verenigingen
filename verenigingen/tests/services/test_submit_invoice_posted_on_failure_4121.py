"""#4121: ``InvoiceGenerator._submit_invoice`` must not report a failure for a posted invoice.

Frappe runs the Sales Invoice controller's ``on_submit`` (GL posting) BEFORE the
``doc_events`` hooks, and has no savepoint around submit. So a 1205 raised from a hook
(re-raised since #4114) leaves ``docstatus=1`` plus GL entries in the DB while
``_submit_invoice`` returned ``fail(submitted=False)``; the dues orchestrator then throws,
the schedule does not advance and the next run bills the same period again.

FAULT INJECTION: ``get_member_for_customer`` is patched to raise only when its caller is
``_emit_invoice_event`` (the ``emit_invoice_submitted`` hook's own read, which runs after GL
posting). The injected 1205/1213 does NOT kill the transaction (fixtures would go with it);
only the exception type is injected. A real 1213 rolls the whole transaction back, so the
DB then holds neither the posting nor the draft; that case cannot be reproduced here.
"""

from unittest.mock import patch

import frappe

from verenigingen.services.billing.invoice_generator import InvoiceGenerator
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.invoice_hook_seam_faults import fault_at_invoice_hook_seam


class TestSubmitInvoicePostedOnFailure4121(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        member = self.create_test_member(first_name="Posted", last_name="Inv4121", birth_date="1990-01-01")
        member.db_set(
            "email", f"posted4121.{frappe.generate_hash(length=8)}@example.invalid", update_modified=False
        )
        self.invoice = self.create_test_sales_invoice(member.name, status="Draft")
        schedule = frappe._dict(
            member=member.name, billing_frequency="Annual", dues_rate=100, name="SCHED-4121"
        )
        self.generator = InvoiceGenerator(schedule)

    def _db_state(self):
        docstatus = frappe.db.get_value("Sales Invoice", self.invoice.name, "docstatus")
        gl = frappe.db.count("GL Entry", {"voucher_type": "Sales Invoice", "voucher_no": self.invoice.name})
        return docstatus, gl

    def _assert_result_matches_db(self, result):
        """The result must tell the truth about the DB, whichever way it points."""
        docstatus, gl = self._db_state()
        self.assertEqual(
            bool(result.metadata.get("submitted")),
            docstatus == 1,
            f"result says submitted={result.metadata.get('submitted')} but DB docstatus={docstatus}, GL={gl}",
        )
        self.assertEqual(docstatus == 1, gl > 0, "docstatus and GL entries must agree")

    def test_control_hook_free_submit_succeeds(self):
        result = self.generator._submit_invoice(self.invoice)
        self.assertTrue(result.success)
        self.assertTrue(result.metadata["submitted"])
        docstatus, gl = self._db_state()
        self.assertEqual(docstatus, 1)
        self.assertGreater(gl, 0, "a real submit must post GL entries (else the other tests prove nothing)")

    def test_lock_timeout_from_hook_leaves_no_posted_invoice(self):
        hits = fault_at_invoice_hook_seam(self, lambda: frappe.QueryTimeoutError("(1205, 'Lock wait timeout')"))
        result = self.generator._submit_invoice(self.invoice)
        self.assertTrue(hits, "the fault must have been raised from inside the hook")
        self.assertFalse(result.success)
        self.assertEqual(self._db_state(), (0, 0))
        self._assert_result_matches_db(result)
        self.assertEqual(result.metadata.get("invoice").docstatus, 0, "in-memory doc must match the DB")

    def test_deadlock_exhausting_retries_leaves_no_posted_invoice(self):
        hits = fault_at_invoice_hook_seam(self, lambda: frappe.QueryDeadlockError("(1213, 'Deadlock found')"))
        result = self.generator._submit_invoice(self.invoice)
        self.assertEqual(len(hits), 3, "all three retry attempts must have reached the hook")
        self.assertFalse(result.success)
        self.assertEqual(self._db_state(), (0, 0))
        self._assert_result_matches_db(result)

    def test_deadlock_retry_that_then_succeeds_submits_once(self):
        """Control: the retry path still works (first attempt faulted, second clean)."""
        hits = fault_at_invoice_hook_seam(self, lambda: frappe.QueryDeadlockError("(1213, 'Deadlock found')"), times=1)
        result = self.generator._submit_invoice(self.invoice)
        self.assertEqual(len(hits), 1)
        self.assertTrue(result.success, result.error_message if not result.success else "")
        self.assertTrue(result.metadata["submitted"])
        docstatus, gl = self._db_state()
        self.assertEqual(docstatus, 1)
        self.assertGreater(gl, 0)

    def test_real_deadlock_that_rolled_back_the_draft_returns_fail_instead_of_raising(self):
        """A real 1213 discards the whole transaction, the draft insert included.

        Simulated: a full ``frappe.db.rollback()`` inside the first submit (the savepoint goes
        with it), the draft row deleted by hand (the fixture's draft is committed, a
        production one is not, so the rollback alone would not remove it here), then
        QueryDeadlockError. Later attempts run the REAL submit, which is what raised
        DoesNotExistError out of the except handler on ea2318a00.
        """
        from erpnext.accounts.doctype.sales_invoice.sales_invoice import SalesInvoice

        name = self.invoice.name
        real_submit = SalesInvoice.submit
        calls = []

        def _killed_submit(doc, *args, **kwargs):
            calls.append(1)
            if len(calls) > 1:
                return real_submit(doc, *args, **kwargs)
            frappe.db.rollback()
            frappe.db.sql("delete from `tabSales Invoice` where name = %s", name)
            raise frappe.QueryDeadlockError("(1213, 'Deadlock found')")

        with patch.object(SalesInvoice, "submit", _killed_submit):
            result = self.generator._submit_invoice(self.invoice)  # must not raise
        self.assertEqual(len(calls), 1, "no retry against a draft that no longer exists")
        self.assertFalse(result.success)
        self.assertFalse(result.metadata["submitted"])
        self.assertIs(result.metadata["invoice"], self.invoice)
