"""#3922: with ``enable_advanced_metrics`` on, the Zabbix endpoint must not raise.

``get_performance_percentiles`` selected ``Activity Log.response_time``, a column that does
not exist, so the whole metrics endpoint raised whenever the site config flag was set.
Activity Log carries no request latency, so (as #3915 did for ``frappe.response.time``) the
percentile metrics are dropped rather than reported as a made-up 0.

Config injection: ``frappe.conf.enable_advanced_metrics`` is set with ``patch.dict`` (the
flag lives in site_config.json); the Mollie collector is stubbed because it calls the live
gateway and is not what is under test.
"""

import sys
from pathlib import Path
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

APP_ROOT = Path(__file__).resolve().parents[3]
_SCRIPTS_MONITORING = str(APP_ROOT / "scripts" / "monitoring")
if _SCRIPTS_MONITORING not in sys.path:
    sys.path.insert(0, _SCRIPTS_MONITORING)

import zabbix_integration  # noqa: E402


PROBE_TITLE_3922 = "zbx3922 probe"


def _delete_probe_rows_3922():
    # tabError Log is MyISAM: a rollback keeps the rows, so delete them by marker.
    frappe.db.delete("Error Log", {"method": PROBE_TITLE_3922})


class TestZabbixAdvancedMetrics3922(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        _delete_probe_rows_3922()
        self.addCleanup(_delete_probe_rows_3922)

    def _log_probe_3922(self):
        with self.assertErrorLog(PROBE_TITLE_3922):
            frappe.log_error(title=PROBE_TITLE_3922, message="ValidationError zbx3922")

    def _endpoint_metrics_3922(self, advanced):
        # Mock justified: execution-context config (the flag is site_config), not business logic.
        with patch.dict(frappe.conf, {"enable_advanced_metrics": advanced}):
            with patch.object(zabbix_integration, "get_mollie_payment_metrics", return_value={}):
                return zabbix_integration.get_metrics_for_zabbix()["metrics"]

    def test_endpoint_with_advanced_metrics_on_does_not_raise_and_drops_percentiles(self):
        metrics = self._endpoint_metrics_3922(True)
        self.assertIn("frappe.error_logs.count", metrics)
        self.assertEqual([k for k in metrics if k.startswith("frappe.performance.response_time")], [])

    def test_advanced_metrics_still_report_error_breakdown(self):
        """Control: the other advanced collector keeps working, from a real Error Log row."""
        before = self._endpoint_metrics_3922(True).get("frappe.errors.validation", 0)
        self._log_probe_3922()
        self._log_probe_3922()
        after = self._endpoint_metrics_3922(True).get("frappe.errors.validation", 0)
        self.assertEqual(after - before, 2)

    def test_endpoint_with_advanced_metrics_off_has_no_error_breakdown(self):
        """Control: the flag still gates the advanced collectors."""
        self._log_probe_3922()
        metrics = self._endpoint_metrics_3922(False)
        self.assertEqual([k for k in metrics if k.startswith("frappe.errors.")], [])
