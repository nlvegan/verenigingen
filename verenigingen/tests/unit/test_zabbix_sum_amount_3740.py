"""#3740: the Zabbix donation metric must not use a raw SQL aggregate string.

``frappe.db.get_value(doctype, filters, "SUM(amount)")`` raises ``ValidationError: SQL
functions are not allowed as strings in SELECT`` on this Frappe (measured on test_site_20),
which ``get_metrics_for_zabbix`` swallows into a ``frappe.status: error`` fallback.
Assertions are deltas: the site carries ambient rows.
"""

import sys
from pathlib import Path

import frappe
from frappe.utils import add_days, now_datetime

from verenigingen.tests.utils.base import VereningingenTestCase

APP_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS_MONITORING = str(APP_ROOT / "scripts" / "monitoring")
if _SCRIPTS_MONITORING not in sys.path:
    sys.path.insert(0, _SCRIPTS_MONITORING)

import zabbix_integration  # noqa: E402


class TestZabbixSumAmount3740(VereningingenTestCase):
    def test_donations_today_sums_real_rows(self):
        before = zabbix_integration.get_business_metrics()["frappe.donations.today"]

        self.create_test_donation(amount=12.5)
        self.create_test_donation(amount=7.25)

        after = zabbix_integration.get_business_metrics()["frappe.donations.today"]
        self.assertAlmostEqual(after - before, 19.75, places=2)

    def test_donations_from_other_days_are_not_summed(self):
        """Control: only rows created today count (the filter is on ``creation``)."""
        before = zabbix_integration.get_business_metrics()["frappe.donations.today"]

        old = self.create_test_donation(amount=500.0)
        frappe.db.set_value("Donation", old.name, "creation", add_days(now_datetime(), -3))

        after = zabbix_integration.get_business_metrics()["frappe.donations.today"]
        self.assertAlmostEqual(after - before, 0.0, places=2)
