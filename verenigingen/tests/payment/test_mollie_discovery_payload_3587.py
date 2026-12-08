"""
#3587: the whitelisted ``run_discovery`` hands the Mollie bulk discovery page
member names and Mollie error text RAW. The page renders them with ``.html()``,
so the JS must escape them (see tests/unit/mollie-bulk-discovery-escaping.test.js).

This test pins the server side of that contract: a Member whose name holds markup
survives storage, and reaches the page in ``error_details[].member_full_name``
unchanged. If a future server-side sanitiser changed that, the JS escape would
still be needed for ``error`` (Mollie text) but this test is the place to learn
that the name source moved.

Fault injection: the Mollie SDK boundary raises for the member's customer id
(the same fake the sibling checker tests use). Everything below it - the Member
row, the checker, the whitelisted endpoint - is real.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_bulk_payment_checker import (
    _build_checker,
    _FakeSDKClient,
    _patch_bt_creator,
)
from verenigingen.verenigingen_payments.mollie.services.bulk_payment_checker import BulkPaymentChecker
from verenigingen.verenigingen_payments.page.mollie_bulk_payment_discovery import (
    mollie_bulk_payment_discovery as page,
)

NAME_PAYLOAD = "<img src=x onerror=alert(1)>"
ERROR_PAYLOAD = "<svg onload=alert(2)>"


class TestDiscoveryErrorDetailsCarryRawText(EnhancedTestCase):
    def _member_with_customer_3587(self, token):
        member = self.create_test_member(
            first_name="Xss",
            last_name=f"Plain{token}",
            email=f"xss-{token}@example.com",
            birth_date="1990-01-01",
        )
        cid = f"cst_{token}"
        frappe.db.set_value("Member", member.name, "mollie_customer_id", cid, update_modified=False)
        return member, cid

    def test_member_save_rejects_markup_name(self):
        # Premise check (the issue left it open): the normal write path does NOT let
        # markup into a name (#3300 validation), so the sink is reachable only via a row
        # that bypassed validation (import, patch, db write, legacy data) - the JS escape
        # is defence in depth for those rows and for Mollie error text.
        member, _cid = self._member_with_customer_3587(frappe.generate_hash(length=8))
        doc = frappe.get_doc("Member", member.name)
        doc.last_name = NAME_PAYLOAD
        with self.assertRaises(frappe.ValidationError):
            doc.save()

    def test_run_discovery_returns_markup_name_and_error_unescaped(self):
        token = frappe.generate_hash(length=8)
        member, cid = self._member_with_customer_3587(token)
        # Fault injection: write full_name straight to the table, as a row that never
        # went through Member.validate would carry it.
        frappe.db.set_value("Member", member.name, "full_name", NAME_PAYLOAD, update_modified=False)

        self.expectErrorLog("Bulk Payment Checker Error")
        checker = _build_checker(_FakeSDKClient(raise_for={cid: RuntimeError(ERROR_PAYLOAD)}))

        def fake_init(self_):
            self_.mollie_client = checker.mollie_client
            self_.dues_processor = checker.dues_processor

        with (
            _patch_bt_creator(),
            patch.object(BulkPaymentChecker, "__init__", fake_init),
            patch("verenigingen.verenigingen_payments.mollie.services.bulk_payment_checker.time.sleep"),
        ):
            response = page.run_discovery(retrieval_mode="customer", days_back=7, max_members=5)

        self.assertTrue(response["success"], response)
        rows = [r for r in response["data"]["error_details"] if r["member"] == member.name]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["member_full_name"], NAME_PAYLOAD)
        self.assertIn(ERROR_PAYLOAD, rows[0]["error"])
