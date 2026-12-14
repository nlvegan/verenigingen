"""#3513: readers of a memory snapshot must not report the valid=False placeholder as 0.

#3489 made ``SEPAMemoryMonitor.take_snapshot`` return an all-zero snapshot with
``valid=False`` when the reading fails. These tests drive the REAL failure (psutil raises
inside ``take_snapshot``; nothing replaces the snapshot) through each reader, plus a control
per reader where a real, valid reading must still come through.
"""

from collections import namedtuple
from contextlib import contextmanager
from unittest.mock import patch

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.utils import sepa_memory_optimizer as optimizer
from verenigingen.verenigingen_payments.utils.sepa_memory_optimizer import (
    PaginationConfig,
    SEPABatchPaginator,
    SEPAStreamProcessor,
)
from verenigingen.verenigingen_payments.utils.sepa_monitoring_dashboard import SEPAMonitoringDashboard
from verenigingen.verenigingen_payments.utils.sepa_zabbix_enhanced import SEPAZabbixIntegration

OPT = "verenigingen.verenigingen_payments.utils.sepa_memory_optimizer"
_RssInfo = namedtuple("_RssInfo", "rss")
SNAPSHOT_FAILED = "SEPA Memory Snapshot Failed"


@contextmanager
def snapshot_reading_fails(test_case):
    """Make the real ``take_snapshot`` fail the way #3489 describes (psutil raises)."""
    test_case.expectErrorLog(SNAPSHOT_FAILED)
    with patch(f"{OPT}.psutil.virtual_memory", side_effect=RuntimeError("psutil boom")):
        yield


@contextmanager
def process_rss_is(monitor, megabytes):
    """A valid reading with a chosen process size (rss), everything else real."""
    with patch.object(monitor.process, "memory_info", return_value=_RssInfo(megabytes * 1024 * 1024)):
        yield


class TestInvalidSnapshotDashboard3513(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.dashboard = SEPAMonitoringDashboard()

    def test_failed_reading_is_recorded_as_unknown_not_zero(self):
        with snapshot_reading_fails(self):
            self.dashboard.record_sepa_operation("batch_creation", 10.0, True, 1)
        self.assertIsNone(self.dashboard.sepa_metrics[-1].memory_usage_mb)

    def test_valid_reading_is_still_recorded(self):
        self.dashboard.record_sepa_operation("batch_creation", 10.0, True, 1)
        self.assertGreater(self.dashboard.sepa_metrics[-1].memory_usage_mb, 0)

    def test_report_says_no_valid_reading_instead_of_zero_mb(self):
        with snapshot_reading_fails(self):
            usage = self.dashboard.get_comprehensive_report(days=1)["memory_usage"]
        self.assertIsNone(usage["current_usage_mb"])
        self.assertFalse(usage["reading_valid"])

    def test_report_keeps_a_valid_reading(self):
        usage = self.dashboard.get_comprehensive_report(days=1)["memory_usage"]
        self.assertGreater(usage["current_usage_mb"], 0)
        self.assertTrue(usage["reading_valid"])

    def test_high_memory_alert_and_recommendation_fire_on_a_valid_high_reading_only(self):
        # Recommendations return early when there is no recent activity at all.
        self.dashboard.record_sepa_operation("batch_creation", 10.0, True, 1)
        self.expectErrorLog("SEPA Memory Alert")  # a real 2 GB reading trips take_snapshot's own alert
        with process_rss_is(self.dashboard.memory_monitor, 2048):
            alerts = self.dashboard.get_system_alerts()
            recommendations = self.dashboard._generate_sepa_recommendations()
        self.assertIn("high_memory_usage", [a["type"] for a in alerts])
        self.assertTrue(any("Memory usage is elevated" in r for r in recommendations))

        with snapshot_reading_fails(self):
            alerts = self.dashboard.get_system_alerts()
            recommendations = self.dashboard._generate_sepa_recommendations()
        self.assertNotIn("high_memory_usage", [a["type"] for a in alerts])
        self.assertFalse(any("Memory usage is elevated" in r for r in recommendations))


class TestInvalidSnapshotZabbix3513(VereningingenTestCase):
    MEMORY_KEY = "sepa.performance.memory_usage"
    QUERY_KEY = "sepa.performance.query_count"

    def test_failed_reading_exports_no_memory_or_query_item(self):
        with snapshot_reading_fails(self):
            metrics = SEPAZabbixIntegration().get_zabbix_metrics()["metrics"]
        self.assertNotIn(self.MEMORY_KEY, metrics)
        self.assertNotIn(self.QUERY_KEY, metrics)

    def test_valid_reading_still_exports_both_items_including_a_real_zero(self):
        """query_cache_size is genuinely 0 on a valid reading: a truthiness filter drops it."""
        expected_queries = len(getattr(frappe.db, "_query_cache", {}))
        metrics = SEPAZabbixIntegration().get_zabbix_metrics()["metrics"]
        self.assertGreater(metrics[self.MEMORY_KEY]["value"], 0)
        self.assertEqual(metrics[self.QUERY_KEY]["value"], expected_queries)


class TestInvalidSnapshotOptimizerReaders3513(VereningingenTestCase):
    def _paginator(self, page_size=1000):
        # A huge threshold makes any real reading "low memory" (grow branch).
        return SEPABatchPaginator(PaginationConfig(page_size=page_size, memory_threshold_mb=1e9))

    def test_failed_reading_does_not_grow_the_page_size(self):
        paginator = self._paginator(page_size=1000)
        with snapshot_reading_fails(self):
            paginator._adjust_page_size()
        self.assertEqual(paginator.current_page_size, 1000)

    def test_valid_low_reading_still_grows_the_page_size(self):
        paginator = self._paginator(page_size=1000)
        paginator._adjust_page_size()
        self.assertEqual(paginator.current_page_size, 1300)

    def test_memory_stats_api_reports_none_for_a_failed_reading(self):
        with snapshot_reading_fails(self):
            stats = optimizer.get_memory_usage_stats()
        self.assertFalse(stats["reading_valid"])
        for key in (
            "current_memory_mb",
            "system_memory_percent",
            "available_memory_mb",
            "allocated_objects",
            "query_cache_size",
            "frappe_cache_size",
        ):
            self.assertIsNone(stats[key], key)

    def test_memory_stats_api_keeps_a_valid_reading(self):
        stats = optimizer.get_memory_usage_stats()
        self.assertTrue(stats["reading_valid"])
        self.assertGreater(stats["current_memory_mb"], 0)
        self.assertGreater(stats["allocated_objects"], 0)

    def test_force_cleanup_api_does_not_report_a_freed_amount_from_failed_readings(self):
        with snapshot_reading_fails(self):
            result = optimizer.force_memory_cleanup()
        for key in ("memory_before_mb", "memory_after_mb", "memory_freed_mb", "objects_freed"):
            self.assertIsNone(result[key], key)

    def test_force_cleanup_api_keeps_valid_readings(self):
        result = optimizer.force_memory_cleanup()
        self.assertGreater(result["memory_before_mb"], 0)
        self.assertIsNotNone(result["memory_freed_mb"])

    def _stream_nothing(self):
        # No invoice matches, so no batch runs; the final snapshot is still taken.
        filters = {"name": "no-such-invoice-3513"}
        return SEPAStreamProcessor().stream_process_invoices(filters, lambda batch: None)

    def test_stream_final_memory_is_none_for_a_failed_reading(self):
        with snapshot_reading_fails(self):
            results = self._stream_nothing()
        self.assertIsNone(results["final_memory_mb"])

    def test_stream_final_memory_keeps_a_valid_reading(self):
        self.assertGreater(self._stream_nothing()["final_memory_mb"], 0)
