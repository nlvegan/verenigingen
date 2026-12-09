"""run_discovery reported success for a checker that failed (#3579).

``BulkPaymentChecker`` never raises out of discovery: it records the failure in ``result["error"]`` and
returns the half-built result. ``run_discovery`` wrapped that as ``{"success": True, "data": result}``, and
the page only shows ``error`` when ``success`` is falsy, so the operator saw a clean empty run
(Errors 0, New 0, Orphaned 0) for a run that did not happen.

Every case dispatches through frappe.handler.execute_cmd with a real POST as a user holding the
Verenigingen Administrator profile (the endpoint is critical_api(FINANCIAL)).

Fault injection, stated: the customer-mode failure is NOT injected (days_back above the checker's own
MAX_DAYS_BACK makes the real checker record an error). The balance-transaction failure is injected at the
Mollie boundary only: ``BalancesClient.get_primary_balance`` returns None, which drives the checker's real
"No primary balance found" branch.
"""

from contextlib import ExitStack
from unittest.mock import patch

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.clients.balances_client import BalancesClient
from verenigingen.verenigingen_payments.mollie.services.bulk_payment_checker import BulkPaymentCheckerConfig

CHECKER = "verenigingen.verenigingen_payments.mollie.services.bulk_payment_checker"
CMD = (
    "verenigingen.verenigingen_payments.page.mollie_bulk_payment_discovery."
    "mollie_bulk_payment_discovery.run_discovery"
)


class TestRunDiscoverySurfacesCheckerError3579(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        email = f"adm-3579-{frappe.generate_hash(length=6)}@example.org"
        user = self.create_test_user(email, roles=["System Manager"])
        user.append("role_profiles", {"role_profile": "Verenigingen Administrator"})
        user.save(ignore_permissions=True)
        self.admin = email

    def _dispatch(self, args):
        """Real dispatch; returns the endpoint's message."""
        # Mock justified: the checker's constructor builds a MollieClient, which needs a gateway key CI
        # does not have. Both collaborators sit at the external boundary; the checker logic is real.
        with patch(f"{CHECKER}.MollieClient"), patch(f"{CHECKER}.DuesPaymentProcessor"):
            return self._dispatch_real(args)

    def _dispatch_real(self, args):
        env = EnvironBuilder(path=f"/api/method/{CMD}", data=args, method="POST").get_environ()
        original, in_test = frappe.session.user, frappe.flags.in_test
        frappe.set_user(self.admin)
        frappe.flags.in_test = False
        # Mock justified: Infrastructure - the request context the web server sets before execute_cmd
        frappe.local.request = Request(env)
        frappe.local.form_dict = frappe._dict(args)
        frappe.local.response = frappe._dict()
        try:
            return frappe.handler.execute_cmd(CMD)
        finally:
            frappe.flags.in_test = in_test
            frappe.set_user(original)

    def _balance_mode(self, primary_balance, transactions=()):
        # Mock justified: Mollie API is the external boundary; everything above it runs for real
        # (the constructor insists on the Backend API setting and a key, which CI does not have)
        return (
            patch.object(BalancesClient, "__init__", return_value=None),
            patch.object(BalancesClient, "get_primary_balance", return_value=primary_balance),
            patch.object(BalancesClient, "list_balance_transactions", return_value=list(transactions)),
        )

    def test_balance_mode_without_primary_balance_is_a_failure_carrying_the_message(self):
        with ExitStack() as stack:
            [stack.enter_context(p) for p in self._balance_mode(None)]
            response = self._dispatch({"retrieval_mode": "balance_transactions", "days_back": 7})
        self.assertFalse(response["success"], response)
        self.assertIn("No primary balance found", response["error"])
        # the half-built result stays available for debugging
        self.assertEqual(response["data"]["error"], "No primary balance found")

    def test_customer_mode_checker_error_is_a_failure_carrying_the_message(self):
        too_far = BulkPaymentCheckerConfig.MAX_DAYS_BACK + 1
        response = self._dispatch({"retrieval_mode": "customer", "days_back": too_far})
        self.assertFalse(response["success"], response)
        self.assertIn(str(BulkPaymentCheckerConfig.MAX_DAYS_BACK), response["error"])
        self.assertIn("error", response["data"])

    def test_clean_empty_run_still_succeeds_and_carries_no_error(self):
        """Control: a run that really found nothing is not a failure (an always-fail fix reddens this)."""
        balance = type("Balance", (), {"id": "bal_3579"})()
        with ExitStack() as stack:
            [stack.enter_context(p) for p in self._balance_mode(balance, transactions=[])]
            response = self._dispatch({"retrieval_mode": "balance_transactions", "days_back": 7})
        self.assertTrue(response["success"], response)
        self.assertNotIn("error", response)
        self.assertFalse(response["data"].get("error"))
        self.assertEqual(response["data"]["total_payments_found"], 0)
