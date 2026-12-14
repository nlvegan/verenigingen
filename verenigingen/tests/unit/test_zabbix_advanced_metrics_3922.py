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


class TestZabbixAdvancedMetrics3922(EnhancedTestCase):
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
        with self.assertErrorLog("zbx3922 probe"):
            frappe.log_error(title="zbx3922 probe", message="ValidationError zbx3922")
        metrics = self._endpoint_metrics_3922(True)
        self.assertGreaterEqual(metrics.get("frappe.errors.validation", 0), 1)

    def test_endpoint_with_advanced_metrics_off_has_no_error_breakdown(self):
        """Control: the flag still gates the advanced collectors."""
        with self.assertErrorLog("zbx3922 probe"):
            frappe.log_error(title="zbx3922 probe", message="ValidationError zbx3922")
        metrics = self._endpoint_metrics_3922(False)
        self.assertEqual([k for k in metrics if k.startswith("frappe.errors.")], [])
