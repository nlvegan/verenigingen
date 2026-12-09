"""#3915: ``get_system_metrics`` must not raise, and ``frappe.expenses.pending`` counts ERPNext Expense Claims.

It used to count the archived ``Volunteer Expense`` doctype (gone), so ``get_system_metrics``
raised ``DoesNotExistError`` and ``get_metrics_for_zabbix`` was left to its error fallback.
Maintainer ruling 2026-12-05: count Expense Claims awaiting approval. "Awaiting approval" is
what ``expense_notifications.send_overdue_reminders`` uses: ``approval_status = 'Draft'`` and
not cancelled. Assertions are deltas (the site carries ambient rows).

Probe shortcut: the cancelled claim's ``docstatus`` is set with ``db.set_value`` (cancelling a
claim needs GL machinery that is not the subject here).
"""

import sys
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

APP_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS_MONITORING = str(APP_ROOT / "scripts" / "monitoring")
if _SCRIPTS_MONITORING not in sys.path:
    sys.path.insert(0, _SCRIPTS_MONITORING)

import zabbix_integration  # noqa: E402

KEY = "frappe.expenses.pending"


class TestZabbixSystemMetrics3915(EnhancedTestCase):
    def _make_zbx3915_claim(self, approval_status):
        company = self._get_test_company()
        expense_acct = frappe.db.get_value(
            "Account", {"root_type": "Expense", "company": company, "is_group": 0}, "name"
        )
        payable = frappe.db.get_value(
            "Account", {"account_type": "Payable", "company": company, "is_group": 0}, "name"
        )
        if not expense_acct or not payable:
            self.skipTest("No expense/payable accounts available on test company")
        emp = frappe.get_doc(
            {
                "doctype": "Employee",
                "first_name": "Zbx3915",
                "last_name": "Emp",
                "employee_name": "Zbx3915 Emp",
                "company": company,
                "date_of_birth": "1990-01-01",
                "date_of_joining": today(),
                "gender": "Other",
                "status": "Active",
            }
        ).insert(ignore_permissions=True)
        self._track_test_document("Employee", emp.name, priority=2)
        claim = frappe.get_doc(
            {
                "doctype": "Expense Claim",
                "employee": emp.name,
                "company": company,
                "custom_organization_type": "National",
                "approval_status": approval_status,
                "posting_date": today(),
                "currency": "EUR",
                "exchange_rate": 1,
                "payable_account": payable,
                "expenses": [
                    {
                        "expense_type": "Food",
                        "amount": 12.5,
                        "sanctioned_amount": 12.5,
                        "expense_date": today(),
                        "default_account": expense_acct,
                    }
                ],
            }
        ).insert(ignore_permissions=True)
        self._track_test_document("Expense Claim", claim.name, priority=6)
        return claim

    def _make_zbx3915_activity_logs(self, count):
        for _ in range(count):
            frappe.get_doc(
                {"doctype": "Activity Log", "subject": "zbx3915", "operation": "Login", "status": "Success"}
            ).insert(ignore_permissions=True)

    def test_pending_expense_claims_are_counted(self):
        before = zabbix_integration.get_system_metrics()[KEY]
        self._make_zbx3915_claim("Draft")
        self._make_zbx3915_claim("Draft")
        after = zabbix_integration.get_system_metrics()[KEY]
        self.assertEqual(after - before, 2)

    def test_decided_and_cancelled_claims_are_not_counted(self):
        """Control: Approved, Rejected and cancelled claims are real rows the count must skip."""
        before = zabbix_integration.get_system_metrics()[KEY]
        self._make_zbx3915_claim("Approved")
        self._make_zbx3915_claim("Rejected")
        cancelled = self._make_zbx3915_claim("Draft")
        frappe.db.set_value("Expense Claim", cancelled.name, "docstatus", 2)
        after = zabbix_integration.get_system_metrics()[KEY]
        self.assertEqual(after - before, 0)

    def test_error_rate_counts_real_activity_log_rows(self):
        """#3915 item 2: the swallowed ``COUNT(*)`` string made the rate silently 0."""
        self._make_zbx3915_activity_logs(3)
        with self.assertErrorLog("zbx3915 probe"):
            frappe.log_error(title="zbx3915 probe", message="probe")
        self.assertGreater(zabbix_integration.get_system_metrics()["frappe.error.rate"], 0)

    def test_metrics_endpoint_returns_real_metrics(self):
        """End to end: the endpoint (run as Administrator) raises today, because
        ``get_system_metrics`` raises on the missing ``Volunteer Expense`` doctype."""
        self._make_zbx3915_claim("Draft")
        # The Mollie collector calls the live gateway (this bench has credentials, CI does not);
        # it is not what is under test, so stub only it.
        with patch.object(zabbix_integration, "get_mollie_payment_metrics", return_value={}):
            metrics = zabbix_integration.get_metrics_for_zabbix()["metrics"]
        self.assertGreaterEqual(metrics[KEY], 1)
        self.assertIn("frappe.error_logs.count", metrics)
