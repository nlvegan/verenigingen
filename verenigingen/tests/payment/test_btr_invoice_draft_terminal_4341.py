"""#4341: an invoice-match reconciliation by a user who cannot submit Payment Entries must end in
the terminal "Reconciliation Failed" and alert staff, not leave the row in the pool.

Real flow, as #3727's batch test: a non-admin Accounts User drives ``create_reconciliation`` with
an ``invoice`` match; submit is removed by a test-owned Custom DocPerm set (see
``_grant_pe_without_submit_3727``). No fault is injected. Before the fix every run stacked
another DRAFT Payment Entry and the row stayed in ``pool_filters()``.

Mock justification: ``get_email_service`` is the outgoing-mail boundary only; recipient
resolution runs against a real Verenigingen Email Configuration row and a real User.
"""

from unittest.mock import MagicMock, patch

import frappe

from verenigingen.tests.payment import test_btr_batch_draft_payment_entries_3727 as batch_module_3727
from verenigingen.tests.payment.test_bank_transaction_reconciliation import BTRBase
from verenigingen.tests.payment.test_sepa_literal_recipients import (
    _put_key_row,
    _restore_rows,
    _snapshot_rows,
)
from verenigingen.utils.constants import Roles
from verenigingen.verenigingen_payments.utils import bank_transaction_status

ALERT_KEY_4341 = "payment_alert_reconciliation"


class TestInvoiceDraftTerminal4341(BTRBase):
    # Reuse #3727's real-flow helpers (permission grant, user factory, driver) unchanged.
    _make_accounts_user_3727 = batch_module_3727.TestBatchDraftPaymentEntries3727._make_accounts_user_3727
    _grant_pe_without_submit_3727 = batch_module_3727.TestBatchDraftPaymentEntries3727._grant_pe_without_submit_3727
    _reconcile_as_user_3727 = batch_module_3727.TestBatchDraftPaymentEntries3727._reconcile_as_user_3727
    _pes_3727 = batch_module_3727.TestBatchDraftPaymentEntries3727._pes_3727

    def setUp(self):
        super().setUp()
        rows = _snapshot_rows()
        self.addCleanup(_restore_rows, rows)
        self.finance_4341 = f"fm-4341-{frappe.generate_hash(length=6)}@example.org"
        self.create_test_user(self.finance_4341, roles=[Roles.FINANCIAL_MANAGER])
        _put_key_row(ALERT_KEY_4341, "Role-Based", recipient_roles=Roles.FINANCIAL_MANAGER)

    def tearDown(self):
        frappe.set_user("Administrator")
        super().tearDown()

    def _fixture_4341(self):
        it = self._make_member_with_invoice(first_name="T4341", grand_total=40.0)
        bt = self._make_bank_transaction(deposit=40.0, reference_number=it["invoice"].name)
        match = {
            "type": "invoice",
            "reference": it["invoice"].name,
            "confidence": 1.0,
            "match_reason": "t4341",
        }
        return bt, match, self._make_accounts_user_3727()

    def _in_pool_4341(self, bt):
        return bool(
            frappe.get_all("Bank Transaction", filters={**bank_transaction_status.pool_filters(), "name": bt.name})
        )

    def _run_4341(self, user, bt, match):
        """One reconciliation run as ``user``; returns (result, send calls)."""
        # Mock justified: EmailService is the outgoing-mail boundary; recipients resolve for real.
        with patch("verenigingen.services.communication.email_service.get_email_service") as get_service:
            get_service.return_value = MagicMock()
            get_service.return_value.send_simple_email.return_value = MagicMock(success=True, skip_reason=None)
            result = self._reconcile_as_user_3727(user, bt, match)
        return result, get_service.return_value.send_simple_email.call_args_list

    def test_non_submitting_user_ends_terminal_once_and_alerts_staff(self):
        bt, match, user = self._fixture_4341()
        with self._grant_pe_without_submit_3727():
            first, first_mails = self._run_4341(user, bt, match)
            self.assertEqual([p.docstatus for p in self._pes_3727(bt)], [0], "control: one DRAFT")
            self.assertFalse(self._in_pool_4341(bt), "terminal row is out of the pool")
            bt.reload()
            self.assertEqual(bt.custom_processing_status, "Reconciliation Failed")
            self.assertFalse(first)
            self.assertEqual(len(first_mails), 1, "one staff alert")
            self.assertIn(self.finance_4341, first_mails[0].kwargs["recipients"])
            self.assertEqual(first_mails[0].kwargs["notification_key"], ALERT_KEY_4341)
            self.assertIn(bt.name, first_mails[0].kwargs["subject"] + first_mails[0].kwargs["message"])
            self.assertIn("reconcile this Bank Transaction to it manually", first_mails[0].kwargs["message"])
            self.assertIn("Do NOT re-queue", first_mails[0].kwargs["message"])
            self.assertNotIn("could NOT be marked", first_mails[0].kwargs["message"])
            comments = frappe.get_all(
                "Comment",
                filters={"reference_doctype": "Bank Transaction", "reference_name": bt.name},
                pluck="content",
            )
            self.assertTrue(any("Do NOT re-queue" in c for c in comments), comments)

    def test_alert_does_not_claim_terminal_when_the_marker_was_not_written(self):
        bt, match, user = self._fixture_4341()
        # Mock justified: stands in for _mark_transaction_unreconciled's swallowed failure (it logs
        # and returns), which cannot be provoked by a real fixture.
        with self._grant_pe_without_submit_3727(), patch.object(
            self.mgr, "_mark_transaction_unreconciled"
        ):
            _, mails = self._run_4341(user, bt, match)
        self.assertEqual(len(mails), 1)
        self.assertIn("could NOT be marked", mails[0].kwargs["message"])

    def test_the_pool_does_not_take_the_row_again_so_nothing_stacks(self):
        """The daily job: the second run's pool no longer contains the row, so no second draft."""
        bt, match, user = self._fixture_4341()
        with self._grant_pe_without_submit_3727():
            self._run_4341(user, bt, match)
            self.assertFalse(self._in_pool_4341(bt))
        self.assertEqual(len(self._pes_3727(bt)), 1)

    def test_control_submitting_user_still_reconciles(self):
        bt, match, _user = self._fixture_4341()
        result, mails = self._run_4341("Administrator", bt, match)
        self.assertTrue(result)
        self.assertEqual([p.docstatus for p in self._pes_3727(bt)], [1])
        bt.reload()
        self.assertEqual(bt.custom_processing_status, "Fully Reconciled")
        self.assertEqual(mails, [], "no alert on success")
