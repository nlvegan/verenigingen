"""#3577: the admin global retrieval fails CLOSED on an unresolvable Mollie bank account
(same class as #2698 / #3574).

``find_mollie_bank_transactions`` answers ``{}`` on a config error, so every paid EUR payment
read ``already_processed=False`` and was offered ``bt_pe_reconcile`` (member match) or
``bt_only_*`` (orphan). "Unknown" must never read as "not processed".

Driven through the real ``_retrieve_global_payments_with_orphans`` flow. Only the Mollie SDK
client and the member matcher are stubbed, and the Mollie account config seam is patched
(``get_mollie_bank_account_config``); Bank Transactions are seeded with raw SQL. The
resolvable-config controls use the same payments and a real own-account row, so a fix that
refuses unconditionally (or an always-processed mutant) cannot pass them.

Run:
    scripts/testing/run_without_credentials.sh test_site_6 \\
        verenigingen.tests.payment.test_bulk_admin_unresolvable_config_3577
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.mollie.services import bulk_payment_admin_service as svc
from verenigingen.verenigingen_payments.services.bank_transaction_creator import BankTransactionCreator

MOLLIE_ACCOUNT = "TEST-3577-Mollie Account"
COMPANY = "TEST-3577-Company"
RESOLVABLE = {"bank_account": MOLLIE_ACCOUNT, "company": COMPANY}
CLIENT = "verenigingen.verenigingen_payments.mollie.core.client.MollieClient"
MATCHER = "verenigingen.verenigingen_payments.mollie.utils.member_payment_matcher.get_member_payment_matcher"


class TestBulkAdminUnresolvableConfig3577(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        token = frappe.generate_hash(length=8)
        self.member_ref, self.orphan_ref, self.own_ref = (f"tr_3577{token}{s}" for s in "mor")

    def _pin_config_3577(self, config):
        patcher = patch.object(BankTransactionCreator, "get_mollie_bank_account_config", return_value=config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _seed_own_bt_3577(self, reference):
        name = f"TEST-3577-{reference}"
        frappe.db.sql(
            """INSERT INTO `tabBank Transaction`
               (name, creation, modified, owner, modified_by, docstatus,
                bank_account, company, reference_number, date)
               VALUES (%s, NOW(), NOW(), 'Administrator', 'Administrator', 1, %s, %s, %s, '2026-01-15')""",
            (name, MOLLIE_ACCOUNT, COMPANY, reference),
        )
        self.addCleanup(frappe.db.sql, "DELETE FROM `tabBank Transaction` WHERE name = %s", name)
        return name

    def _retrieve_global_3577(self):
        def payment(pid):
            return SimpleNamespace(
                id=pid, status="paid", amount={"currency": "EUR", "value": "10.00"}, created_at=None,
                paid_at=None, description="3577", customer_id=None, subscription_id=None,
            )

        refs = (self.member_ref, self.orphan_ref, self.own_ref)
        page = MagicMock()
        page.__iter__.return_value = iter([payment(r) for r in refs])
        page.has_next.return_value = False
        client = MagicMock()
        client.list_resource_page.return_value = page
        matcher = MagicMock()
        matcher.find_member_for_payment.side_effect = lambda p: (
            {"name": "MEM-3577", "full_name": "M", "status": "Active"} if p.id == self.member_ref else None
        )
        with patch(CLIENT, return_value=client), patch(MATCHER, return_value=matcher), patch(
            "verenigingen.verenigingen_payments.mollie.services.dues_payment_processor.DuesPaymentProcessor"
        ) as processor:
            processor.return_value.identify_payment_type.return_value = "dues"
            return svc._retrieve_global_payments_with_orphans(days_back=3650, max_payments=10, payment_status_filter="all")

    @staticmethod
    def _rows_by_payment_3577(result):
        rows = {r["payment_id"]: r for r in result["orphaned_transactions"]}
        for customer in result["customers"]:
            rows.update({r["payment_id"]: r for r in customer["payments"]})
        return rows

    def test_control_resolvable_account_offers_unprocessed_and_skips_own_row(self):
        self._pin_config_3577(RESOLVABLE)
        own_bt = self._seed_own_bt_3577(self.own_ref)
        result = self._retrieve_global_3577()
        self.assertNotIn("error", result)
        rows = self._rows_by_payment_3577(result)
        self.assertEqual(rows[self.member_ref]["processing_mode"], "bt_pe_reconcile")
        self.assertEqual(rows[self.orphan_ref]["processing_mode"], "bt_only_anonymous")
        self.assertTrue(rows[self.own_ref]["already_processed"])
        self.assertEqual(rows[self.own_ref]["bank_transaction"], own_bt)
        self.assertEqual(result["total_new_payments"], 2)

    def test_unresolvable_account_offers_no_processing_mode(self):
        self._seed_own_bt_3577(self.own_ref)  # with a resolvable account this one is "processed"
        self._pin_config_3577({"error": "no Mollie bank account configured"})
        result = self._retrieve_global_3577()
        self.assertIn("no Mollie bank account configured", result.get("error", ""))
        for ref, row in self._rows_by_payment_3577(result).items():
            self.assertFalse(row.get("processable"), ref)
            self.assertIsNone(row.get("processing_mode"), ref)
        self.assertEqual(result["total_new_payments"], 0)
        self.assertEqual(result["processable_orphaned_count"], 0)
