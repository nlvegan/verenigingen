"""
#3407: a failure after the orphan Sales Invoice but before the Payment Entry must not leave a new
invoice per retry.

Real flow ``process_orphaned_payment_with_invoice`` (real invoice, Bank Transaction, Payment Entry).
FAULT INJECTION: ``_create_orphan_payment_entry`` is made to return None once (what it returns when
the entry fails); every other step is real.

Run:
    PYTHONPATH=<worktree> bench --site test_site_8 run-tests --app verenigingen \\
        --module verenigingen.tests.payment.test_mollie_orphan_stray_invoice_3407
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.payment.mollie_orphan_payment_stub import orphan_payment_stub
from verenigingen.tests.payment.test_mollie_orchestrator_coverage_b2 import OrchestratorBase
from verenigingen.tests.support.mollie_settings import (
    pin_mollie_clearing_account,
    pin_payments_settings,
    pin_verenigingen_settings,
)
from verenigingen.verenigingen_payments.mollie.tests.fixtures.payment_entry_fixtures import (
    ensure_mollie_bank_gl_account,
)
from verenigingen.verenigingen_payments.services import mollie_payment_orchestrator as orch_mod

AMOUNT = 25.0
PE_WRITER = "_create_orphan_payment_entry"


class TestOrphanStrayInvoice3407(OrchestratorBase):
    def setUp(self):
        super().setUp()
        self.orch = orch_mod.MolliePaymentOrchestrator()
        clearing = ensure_mollie_bank_gl_account(self.company)
        self.assertTrue(clearing, "fixture problem: no Mollie clearing account")
        pin_verenigingen_settings(self, company=self.company)
        pin_mollie_clearing_account(self, clearing)
        pin_payments_settings(self, dues_income_account=self._get_or_create_income_account(self.company))

    def _flow(self, pid=None):
        pid = pid or self.pid
        return self.orch.process_orphaned_payment_with_invoice(pid, orphan_payment_stub(pid, AMOUNT, "orphan 3407"))

    def _flow_with_failing_pe(self, pid=None):
        with patch.object(self.orch, PE_WRITER, return_value=None):
            return self._flow(pid)

    def _live_orphan_invoices(self, pid=None):
        return frappe.get_all(
            "Sales Invoice",
            filters={"remarks": ["like", f"%{pid or self.pid}%"], "docstatus": 1},
            pluck="name",
        )

    def test_retry_after_failed_payment_entry_reuses_the_invoice(self):
        first = self._flow_with_failing_pe()
        self.assertEqual(first.status, "partial", f"fixture problem: {first.error}")
        self.assertEqual(len(self._live_orphan_invoices()), 1)

        second = self._flow()

        self.assertEqual(second.status, "success", second.error)
        self.assertEqual(self._live_orphan_invoices(), [first.sales_invoice])
        self.assertEqual(second.sales_invoice, first.sales_invoice)
        allocated = frappe.get_all(
            "Payment Entry Reference",
            filters={"reference_doctype": "Sales Invoice", "reference_name": first.sales_invoice},
            pluck="parent",
        )
        self.assertEqual(allocated, [second.payment_entry])

    def test_repeated_failures_never_add_a_second_invoice(self):
        first = self._flow_with_failing_pe()
        self._flow_with_failing_pe()
        self._flow_with_failing_pe()
        self.assertEqual(self._live_orphan_invoices(), [first.sales_invoice])

    def test_control_two_payments_same_amount_do_not_share_an_invoice(self):
        """Another payment of the same amount, with its own stranded invoice, must not be reused."""
        other_pid = f"{self.pid}x"  # prefix-collision shape: the other id STARTS WITH this id
        other = self._flow_with_failing_pe(other_pid)
        mine = self._flow_with_failing_pe()
        self.assertNotEqual(mine.sales_invoice, other.sales_invoice)
        done = self._flow()
        self.assertEqual(done.sales_invoice, mine.sales_invoice)
        self.assertEqual(len(self._live_orphan_invoices(other_pid)), 1)

    def test_control_cancelled_invoice_is_not_reused(self):
        first = self._flow_with_failing_pe()
        frappe.get_doc("Sales Invoice", first.sales_invoice).cancel()

        second = self._flow()

        self.assertEqual(second.status, "success", second.error)
        self.assertNotEqual(second.sales_invoice, first.sales_invoice)
        self.assertEqual(self._live_orphan_invoices(), [second.sales_invoice])
