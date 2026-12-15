"""#3574: BulkPaymentChecker's balance-transaction discovery fails CLOSED on an unresolvable
Mollie bank account (same class as #2698).

``find_mollie_bank_transactions`` answers ``{}`` on a config error, so every payment looked
UNPROCESSED and fed the orphan list and the ``bt_only_*`` processing modes. "Unknown" must
never read as "not processed".

Driven through the real ``_check_via_balance_transactions`` flow. Only the Mollie SDK and the
Balances client (network) are stubbed, and the Mollie account config seam is patched; Bank
Transactions are seeded with raw SQL (no Link validation).

Run:
    scripts/testing/run_without_credentials.sh test_site_1 \\
        verenigingen.tests.payment.test_bulk_checker_unresolvable_config_3574
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.mollie.services.bulk_payment_checker import BulkPaymentChecker
from verenigingen.verenigingen_payments.services.bank_transaction_creator import BankTransactionCreator

MOLLIE_ACCOUNT = "TEST-3574-Mollie Account"
COMPANY = "TEST-3574-Company"
BALANCES_CLIENT = "verenigingen.verenigingen_payments.clients.balances_client.BalancesClient"


class TestBulkCheckerUnresolvableConfig3574(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.ref = f"tr_3574{frappe.generate_hash(length=8)}"

    def _config(self, config):
        patcher = patch.object(BankTransactionCreator, "get_mollie_bank_account_config", return_value=config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _seed_own_bt(self):
        name = f"TEST-3574-{self.ref}"
        frappe.db.sql(
            """INSERT INTO `tabBank Transaction`
               (name, creation, modified, owner, modified_by, docstatus,
                bank_account, company, reference_number, date)
               VALUES (%s, NOW(), NOW(), 'Administrator', 'Administrator', 1, %s, %s, %s, '2026-01-15')""",
            (name, MOLLIE_ACCOUNT, COMPANY, self.ref),
        )
        self.addCleanup(frappe.db.sql, "DELETE FROM `tabBank Transaction` WHERE name = %s", name)

    def _run_balance_check(self):
        """A paid EUR payment with a Mollie customer and no member match: an orphan candidate."""
        transaction = SimpleNamespace(
            id=f"baltr_{self.ref}", type="payment", context={"paymentId": self.ref},
            created_at=datetime.now(timezone.utc), amount={"value": "10.00"},
        )
        balances = MagicMock()
        balances.get_primary_balance.return_value = SimpleNamespace(id="bal_3574")
        balances.list_balance_transactions.return_value = [transaction]
        payment = SimpleNamespace(
            id=self.ref, status="paid", amount={"currency": "EUR", "value": "10.00"},
            customer_id="cst_3574", subscription_id=None, description="3574",
        )
        checker = BulkPaymentChecker.__new__(BulkPaymentChecker)
        checker.mollie_client = MagicMock()
        checker.mollie_client.sdk_client.payments.get.return_value = payment
        checker.dues_processor = MagicMock()
        checker.dues_processor.identify_payment_type.return_value = "dues"
        checker.dues_processor.find_member_for_payment.return_value = None
        with patch(BALANCES_CLIENT, return_value=balances):
            return checker._check_via_balance_transactions(days_back=1)

    def test_unresolvable_account_offers_no_processing_mode(self):
        self._seed_own_bt()  # own-account row: with a resolvable account it would be "processed"
        self._config({"error": "no Mollie bank account configured"})
        result = self._run_balance_check()
        self.assertEqual(result["orphaned_transactions"], [], "unknown must not be offered for bt_only_*")
        self.assertEqual(result["total_new_payments"], 0)
        self.assertEqual(result["total_payments_found"], 1)
        self.assertIn("no Mollie bank account configured", result.get("error", ""))

    def test_batch_check_refuses_instead_of_calling_everything_unprocessed(self):
        self._config({"error": "no Mollie bank account configured"})
        with self.assertRaises(frappe.ValidationError):
            BulkPaymentChecker._batch_check_already_processed([self.ref])

    def test_resolvable_account_still_offers_an_unbooked_payment(self):
        """Control: the fix must not refuse a healthy site."""
        self._config({"bank_account": MOLLIE_ACCOUNT, "company": COMPANY})
        result = self._run_balance_check()
        self.assertNotIn("error", result)
        self.assertEqual([o["payment_id"] for o in result["orphaned_transactions"]], [self.ref])
        self.assertEqual(result["orphaned_transactions"][0]["processing_mode"], "bt_only_orphaned")

    def test_resolvable_account_skips_a_booked_payment(self):
        """Control with a real row: the own-account booking is what makes it processed."""
        self._seed_own_bt()
        self._config({"bank_account": MOLLIE_ACCOUNT, "company": COMPANY})
        result = self._run_balance_check()
        self.assertNotIn("error", result)
        self.assertEqual(result["orphaned_transactions"], [])
