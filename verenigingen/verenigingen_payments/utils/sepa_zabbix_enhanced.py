"""
Enhanced Zabbix Integration for SEPA Operations

Week 4 Implementation: Advanced Zabbix integration providing SEPA-specific
metrics, automated discovery, and intelligent alerting for comprehensive
monitoring of SEPA batch operations and dues invoicing.

This module extends the existing Zabbix integration with detailed SEPA
business metrics and operational intelligence.
"""

import json
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Union

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, now_datetime

from verenigingen.monitoring.zabbix_integration import _require_zabbix_auth
from verenigingen.utils.constants import Roles
from verenigingen.utils.error_handling import log_error
from verenigingen.utils.performance_dashboard import _performance_dashboard
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api, public_api
from verenigingen.utils.security.security_monitoring import get_security_monitor
from verenigingen.verenigingen_payments.utils.sepa_constants import batch_submitted_sql_condition
from verenigingen.verenigingen_payments.utils.sepa_memory_optimizer import SEPAMemoryMonitor
from verenigingen.verenigingen_payments.utils.sepa_monitoring_dashboard import get_dashboard_instance


class SEPAZabbixIntegration:
    """
    Enhanced Zabbix integration for SEPA operations

    Provides comprehensive monitoring metrics for Zabbix including:
    - SEPA batch processing metrics
    - Mandate lifecycle monitoring
    - Financial transaction analytics
    - Performance and health indicators
    """

    def __init__(self):
        self.memory_monitor = SEPAMemoryMonitor()
        self.sepa_dashboard = get_dashboard_instance()
        self.performance_dashboard = _performance_dashboard
        self.security_monitor = get_security_monitor()

        # Zabbix item configuration
        self.zabbix_items = self._initialize_zabbix_items()

    def _initialize_zabbix_items(self) -> Dict[str, Dict[str, Any]]:
        """Initialize Zabbix item definitions for SEPA monitoring"""
        return {
            # SEPA Batch Processing Metrics
            "sepa.batch.count.total": {
                "name": "SEPA Total Batches",
                "type": "integer",
                "description": "Total number of SEPA batches processed",
                "units": "batches",
                "update_interval": "1m",
            },
            "sepa.batch.count.daily": {
                "name": "SEPA Daily Batches",
                "type": "integer",
                "description": "Number of SEPA batches processed today",
                "units": "batches",
                "update_interval": "5m",
            },
            "sepa.batch.amount.total": {
                "name": "SEPA Total Amount",
                "type": "float",
                "description": "Total amount processed in SEPA batches",
                "units": "EUR",
                "update_interval": "1m",
            },
            "sepa.batch.amount.daily": {
                "name": "SEPA Daily Amount",
                "type": "float",
                "description": "Amount processed in SEPA batches today",
                "units": "EUR",
                "update_interval": "5m",
            },
            "sepa.batch.success_rate": {
                "name": "SEPA Batch Success Rate",
                "type": "float",
                "description": "Percentage of successful SEPA batch operations",
                "units": "%",
                "update_interval": "5m",
            },
            "sepa.batch.avg_processing_time": {
                "name": "SEPA Batch Average Processing Time",
                "type": "float",
                "description": "Average time to process SEPA batches",
                "units": "ms",
                "update_interval": "5m",
            },
            "sepa.batch.stuck_count": {
                "name": "SEPA Stuck Batches",
                "type": "integer",
                "description": "Number of batches stuck in processing",
                "units": "batches",
                "update_interval": "1m",
            },
            "sepa.batch.collection_errors": {
                "name": "SEPA Batch Metric Collection Errors",
                "type": "integer",
                "description": (
                    "Number of batch metrics that failed to compute this run. Non-zero means "
                    "some sepa.batch.* item is ABSENT rather than merely unchanged - last() "
                    "would otherwise keep returning a frozen value with no indication."
                ),
                "units": "metrics",
                "update_interval": "1m",
            },
            # Mandate Management Metrics
            "sepa.mandate.count.active": {
                "name": "SEPA Active Mandates",
                "type": "integer",
                "description": "Number of active SEPA mandates",
                "units": "mandates",
                "update_interval": "10m",
            },
            "sepa.mandate.count.total": {
                "name": "SEPA Total Mandates",
                "type": "integer",
                "description": "Total number of SEPA mandates",
                "units": "mandates",
                "update_interval": "10m",
            },
            "sepa.mandate.validation_success_rate": {
                "name": "SEPA Mandate Validation Success Rate",
                "type": "float",
                "description": "Percentage of successful mandate validations",
                "units": "%",
                "update_interval": "5m",
            },
            "sepa.mandate.expiring_count": {
                "name": "SEPA Expiring Mandates",
                "type": "integer",
                "description": "Number of mandates expiring within 30 days",
                "units": "mandates",
                "update_interval": "1h",
            },
            # Financial Metrics
            "sepa.financial.outstanding_amount": {
                "name": "SEPA Outstanding Amount",
                "type": "float",
                "description": "Total outstanding amount in SEPA operations",
                "units": "EUR",
                "update_interval": "10m",
            },
            "sepa.financial.collection_rate": {
                "name": "SEPA Collection Rate",
                "type": "float",
                "description": "Percentage of successful collections",
                "units": "%",
                "update_interval": "1h",
            },
            "sepa.financial.failed_collections": {
                "name": "SEPA Failed Collections",
                "type": "integer",
                "description": "Number of failed collection attempts",
                "units": "failures",
                "update_interval": "5m",
            },
            # Performance Metrics
            "sepa.performance.memory_usage": {
                "name": "SEPA Memory Usage",
                "type": "float",
                "description": "Memory usage by SEPA operations",
                "units": "MB",
                "update_interval": "1m",
            },
            "sepa.performance.query_count": {
                "name": "SEPA Database Queries",
                "type": "integer",
                "description": "Number of database queries in SEPA operations",
                "units": "queries",
                "update_interval": "1m",
            },
            "sepa.performance.api_response_time": {
                "name": "SEPA API Response Time",
                "type": "float",
                "description": "Average response time for SEPA API calls",
                "units": "ms",
                "update_interval": "1m",
            },
            # Business Intelligence Metrics
            "sepa.business.dues_invoices_today": {
                "name": "Dues Invoices Generated Today",
                "type": "integer",
                "description": "Number of membership dues invoices generated today",
                "units": "invoices",
                "update_interval": "10m",
            },
            "sepa.business.active_schedules": {
                "name": "Active Dues Schedules",
                "type": "integer",
                "description": "Number of active membership dues schedules",
                "units": "schedules",
                "update_interval": "1h",
            },
            "sepa.business.payment_failures_rate": {
                "name": "Payment Failure Rate",
                "type": "float",
                "description": "Rate of payment failures in SEPA operations",
                "units": "%",
                "update_interval": "10m",
            },
            # System Health Indicators
            "sepa.health.overall_status": {
                "name": "SEPA System Health",
                "type": "integer",
                "description": "Overall SEPA system health (0=critical, 1=warning, 2=healthy)",
                "units": "status",
                "update_interval": "1m",
            },
            "sepa.health.scheduler_status": {
                "name": "SEPA Scheduler Health",
                "type": "integer",
                "description": "SEPA scheduler health status",
                "units": "status",
                "update_interval": "5m",
            },
            "sepa.health.error_rate": {
                "name": "SEPA Error Rate",
                "type": "float",
                "description": "Rate of errors in SEPA operations",
                "units": "%",
                "update_interval": "1m",
            },
            # API Security Metrics
            "api.security.score": {
                "name": "API Security Score",
                "type": "float",
                "description": "Overall API security score (0-100)",
                "units": "score",
                "update_interval": "1m",
            },
            "api.security.active_incidents": {
                "name": "API Security Active Incidents",
                "type": "integer",
                "description": "Number of active security incidents",
                "units": "incidents",
                "update_interval": "1m",
            },
            "api.security.auth_failures": {
                "name": "API Authentication Failures",
                "type": "integer",
                "description": "Number of authentication failures in last hour",
                "units": "failures",
                "update_interval": "1m",
            },
            "api.security.rate_limit_violations": {
                "name": "API Rate Limit Violations",
                "type": "integer",
                "description": "Number of rate limit violations in last hour",
                "units": "violations",
                "update_interval": "1m",
            },
            "api.security.csrf_failures": {
                "name": "API CSRF Failures",
                "type": "integer",
                "description": "Number of CSRF validation failures in last hour",
                "units": "failures",
                "update_interval": "1m",
            },
            "api.security.validation_errors": {
                "name": "API Input Validation Errors",
                "type": "integer",
                "description": "Number of input validation errors in last hour",
                "units": "errors",
                "update_interval": "1m",
            },
            "api.security.framework_health": {
                "name": "API Security Framework Health",
                "type": "integer",
                "description": "Security framework health status (0=critical, 1=degraded, 2=healthy)",
                "units": "status",
                "update_interval": "5m",
            },
        }

    def get_zabbix_metrics(self) -> Dict[str, Any]:
        """
        Get all SEPA metrics formatted for Zabbix

        Returns:
            Dictionary of metrics with timestamps
        """
        try:
            metrics = {}
            timestamp = int(time.time())

            # Collect all metric values
            batch_metrics = self._get_batch_metrics()
            mandate_metrics = self._get_mandate_metrics()
            financial_metrics = self._get_financial_metrics()
            performance_metrics = self._get_performance_metrics()
            business_metrics = self._get_business_metrics()
            health_metrics = self._get_health_metrics()
            security_metrics = self._get_security_metrics()

            # Combine all metrics
            all_metrics = {
                **batch_metrics,
                **mandate_metrics,
                **financial_metrics,
                **performance_metrics,
                **business_metrics,
                **health_metrics,
                **security_metrics,
            }

            # Format for Zabbix
            for key, value in all_metrics.items():
                if key in self.zabbix_items:
                    metrics[key] = {
                        "value": value,
                        "timestamp": timestamp,
                        "type": self.zabbix_items[key]["type"],
                        "name": self.zabbix_items[key]["name"],
                    }

            return {
                "timestamp": timestamp,
                "metrics": metrics,
                "host": frappe.local.site or "verenigingen",
                "status": "success",
            }

        except Exception as e:
            log_error(e, context={"operation": "get_zabbix_metrics"}, module="sepa_zabbix_enhanced")

            return {
                "timestamp": int(time.time()),
                "metrics": {},
                "host": frappe.local.site or "verenigingen",
                "status": "error",
                "error": str(e),
            }

    def _batch_success_rate(self, since) -> float:
        """Percentage of batches submitted successfully since ``since``."""
        total_recent = frappe.db.count("Direct Debit Batch", {"creation": [">=", since]})
        successful_recent = frappe.db.count("Direct Debit Batch", {"creation": [">=", since], "docstatus": 1})
        return float((successful_recent / total_recent * 100) if total_recent > 0 else 100)

    def _get_batch_metrics(self) -> Dict[str, Union[int, float]]:
        """Get SEPA batch processing metrics, collected INDEPENDENTLY per metric.

        All seven used to be computed inside one try/except that returned ``{}``, so a
        single failing calculation removed every key -- including
        ``sepa.batch.success_rate``, ``.stuck_count`` and ``.count.daily``, which are
        the three carrying Zabbix triggers (see get_zabbix_trigger_prototypes; the two
        ``amount`` metrics have none). No ``nodata()`` trigger is defined anywhere in
        this file, and Zabbix's ``last()`` keeps returning the previously stored value
        indefinitely, so a blanked metric does not alert -- it silently freezes. Losing
        one number must not blind the alerts that are still computable.

        ``sepa.batch.collection_errors`` counts the collectors that failed, so a missing
        metric is observable rather than merely stale. It is 0 on a healthy run.
        """
        metrics: Dict[str, Union[int, float]] = {}
        failed: List[str] = []

        def collect(key, compute):
            try:
                metrics[key] = compute()
            except Exception as e:
                failed.append(key)
                frappe.logger().error(f"SEPA batch metric {key} failed: {str(e)}")

        today_start = get_datetime().replace(hour=0, minute=0, second=0, microsecond=0)
        last_24h = get_datetime() - timedelta(hours=24)
        stuck_threshold = get_datetime() - timedelta(hours=2)

        collect("sepa.batch.count.total", lambda: frappe.db.count("Direct Debit Batch"))
        collect(
            "sepa.batch.count.daily",
            lambda: frappe.db.count("Direct Debit Batch", {"creation": [">=", today_start]}),
        )
        collect("sepa.batch.amount.total", lambda: float(self._calculate_total_batch_amount_optimized()))
        collect(
            "sepa.batch.amount.daily",
            lambda: float(self._calculate_daily_batch_amount_optimized(today_start)),
        )
        collect("sepa.batch.success_rate", lambda: self._batch_success_rate(last_24h))
        collect(
            "sepa.batch.stuck_count",
            # #774: 'Partially Collected' (collected fewer invoices than
            # requested, still unsubmitted) must count here the same as 'Draft'
            # -- otherwise a shortfall batch silently drops out of the
            # "SEPA Stuck Batches Detected" Zabbix trigger this metric feeds.
            # #3797: only while not yet submitted to the bank (submitted_on unset).
            lambda: self._stuck_batch_count(stuck_threshold),
        )

        # Placeholder - implement actual timing. Cannot fail, so it is not collected.
        metrics["sepa.batch.avg_processing_time"] = 5000.0
        metrics["sepa.batch.collection_errors"] = len(failed)

        return metrics

    def _calculate_total_batch_amount_optimized(self) -> float:
        """
        Calculate total batch amount with SQL optimization and Python fallback

        Follows the functional equivalence pattern from direct_debit_batch.py
        for consistent NULL/None handling and defensive programming.
        """
        try:
            # Primary SQL approach with COALESCE for NULL handling
            result = frappe.db.sql(
                """
                SELECT COALESCE(SUM(total_amount), 0)
                FROM `tabDirect Debit Batch`
                WHERE docstatus = 1
            """
            )

            if result and result[0] and result[0][0] is not None:
                return float(result[0][0])
            else:
                return 0.0

        except Exception as e:
            # Fallback to Python iteration if SQL fails (graceful degradation)
            frappe.logger().warning(
                f"SQL aggregation failed for total batch amount, using Python fallback: {str(e)}"
            )
            return self._calculate_total_batch_amount_python()

    def _calculate_total_batch_amount_python(self) -> float:
        """
        Python fallback calculation functionally equivalent to SQL aggregation

        Implements the same defensive programming patterns as direct_debit_batch.py:
        - NULL/None handling equivalent to SQL COALESCE(total_amount, 0)
        - Type safety with try/except blocks for conversion errors
        - Currency precision with round(total, 2) for financial calculations
        - Handles edge cases (strings, invalid data) gracefully
        """
        try:
            # Get batch data using standardized query builder
            from verenigingen.utils.validation_utilities import get_all_active_records

            batches = get_all_active_records("Direct Debit Batch", fields=["total_amount"])

            if not batches:
                return 0.0

            # Handle None/NULL values same way as SQL COALESCE(total_amount, 0)
            # Also handle potential string values and invalid data types gracefully
            total = 0.0
            for batch in batches:
                try:
                    amount = batch.get("total_amount")
                    if amount is None:
                        # Same as SQL COALESCE(total_amount, 0)
                        amount = 0.0
                    elif isinstance(amount, str):
                        # Handle string amounts (shouldn't happen but defensive programming)
                        amount = float(amount) if amount.strip() else 0.0
                    else:
                        # Ensure it's a float for precision consistency with SQL
                        amount = float(amount)

                    total += amount

                except (ValueError, TypeError, AttributeError):
                    # Handle any conversion errors by treating as 0 (same as SQL COALESCE behavior)
                    # This matches SQL behavior where invalid/NULL data becomes 0
                    continue

            # Ensure precision consistency with database currency handling
            return round(total, 2)

        except Exception as e:
            # Final fallback - log error and return 0
            frappe.logger().error(f"Python fallback calculation failed for total batch amount: {str(e)}")
            return 0.0

    def _stuck_batch_count(self, stuck_threshold) -> int:
        """Draft, or shortfall-and-not-yet-submitted, batches created before the threshold."""
        return frappe.db.sql(
            f"""
            SELECT COUNT(*) FROM `tabDirect Debit Batch`
            WHERE (status = 'Draft'
                   OR (status = 'Partially Collected' AND NOT {batch_submitted_sql_condition("")}))
            AND creation < %s
            """,
            (stuck_threshold,),
        )[0][0]

    def _calculate_daily_batch_amount_optimized(self, cutoff_date) -> float:
        """
        Calculate daily batch amount with SQL optimization and Python fallback

        Follows the functional equivalence pattern from direct_debit_batch.py
        for consistent NULL/None handling and defensive programming.
        """
        try:
            # Primary SQL approach with COALESCE for NULL handling
            result = frappe.db.sql(
                """
                SELECT COALESCE(SUM(total_amount), 0)
                FROM `tabDirect Debit Batch`
                WHERE creation >= %s AND docstatus = 1
            """,
                (cutoff_date,),
            )

            if result and result[0] and result[0][0] is not None:
                return float(result[0][0])
            else:
                return 0.0

        except Exception as e:
            # Fallback to Python iteration if SQL fails (graceful degradation)
            frappe.logger().warning(
                f"SQL aggregation failed for daily batch amount, using Python fallback: {str(e)}"
            )
            return self._calculate_daily_batch_amount_python(cutoff_date)

    def _calculate_daily_batch_amount_python(self, cutoff_date) -> float:
        """
        Python fallback calculation functionally equivalent to SQL aggregation for daily amounts

        Implements the same defensive programming patterns as direct_debit_batch.py:
        - NULL/None handling equivalent to SQL COALESCE(total_amount, 0)
        - Type safety with try/except blocks for conversion errors
        - Currency precision with round(total, 2) for financial calculations
        - Handles edge cases (strings, invalid data) gracefully
        """
        try:
            # Get batch data using Frappe ORM
            batches = frappe.get_all(
                "Direct Debit Batch",
                filters={"creation": [">=", cutoff_date], "docstatus": 1},
                fields=["total_amount"],
            )

            if not batches:
                return 0.0

            # Handle None/NULL values same way as SQL COALESCE(total_amount, 0)
            # Also handle potential string values and invalid data types gracefully
            total = 0.0
            for batch in batches:
                try:
                    amount = batch.get("total_amount")
                    if amount is None:
                        # Same as SQL COALESCE(total_amount, 0)
                        amount = 0.0
                    elif isinstance(amount, str):
                        # Handle string amounts (shouldn't happen but defensive programming)
                        amount = float(amount) if amount.strip() else 0.0
                    else:
                        # Ensure it's a float for precision consistency with SQL
                        amount = float(amount)

                    total += amount

                except (ValueError, TypeError, AttributeError):
                    # Handle any conversion errors by treating as 0 (same as SQL COALESCE behavior)
                    # This matches SQL behavior where invalid/NULL data becomes 0
                    continue

            # Ensure precision consistency with database currency handling
            return round(total, 2)

        except Exception as e:
            # Final fallback - log error and return 0
            frappe.logger().error(f"Python fallback calculation failed for daily batch amount: {str(e)}")
            return 0.0

    def _get_mandate_metrics(self) -> Dict[str, Union[int, float]]:
        """Get SEPA mandate management metrics"""
        try:
            # Active mandates
            active_mandates = frappe.db.count("SEPA Mandate", {"status": "Active"})

            # Total mandates
            total_mandates = frappe.db.count("SEPA Mandate")

            # This would need actual validation tracking - placeholder calculation
            validation_success_rate = 95.0  # Placeholder

            # Expiring mandates (signed more than 3 years ago)
            expiring_threshold = get_datetime() - timedelta(days=3 * 365)
            expiring_mandates = (
                frappe.db.sql(
                    """
                SELECT COUNT(*) FROM `tabSEPA Mandate`
                WHERE status = 'Active'
                AND sign_date < %s
            """,
                    (expiring_threshold,),
                )[0][0]
                or 0
            )

            return {
                "sepa.mandate.count.active": active_mandates,
                "sepa.mandate.count.total": total_mandates,
                "sepa.mandate.validation_success_rate": float(validation_success_rate),
                "sepa.mandate.expiring_count": expiring_mandates,
            }

        except Exception as e:
            frappe.logger().error(f"Error getting mandate metrics: {str(e)}")
            return {}

    def _get_financial_metrics(self) -> Dict[str, Union[int, float]]:
        """Get SEPA financial metrics"""
        try:
            # Outstanding amount
            outstanding_amount = (
                frappe.db.sql(
                    """
                SELECT COALESCE(SUM(si.outstanding_amount), 0)
                FROM `tabSales Invoice` si
                JOIN `tabDirect Debit Batch Invoice` ddbi ON ddbi.invoice = si.name
                WHERE si.docstatus = 1 AND si.outstanding_amount > 0
            """
                )[0][0]
                or 0
            )

            # Collection rate (last 30 days)
            last_30d = get_datetime() - timedelta(days=30)

            total_invoiced = (
                frappe.db.sql(
                    """
                SELECT COALESCE(SUM(si.grand_total), 0)
                FROM `tabSales Invoice` si
                JOIN `tabDirect Debit Batch Invoice` ddbi ON ddbi.invoice = si.name
                JOIN `tabDirect Debit Batch` ddb ON ddb.name = ddbi.parent
                WHERE ddb.creation >= %s AND si.docstatus = 1
            """,
                    (last_30d,),
                )[0][0]
                or 0
            )

            total_collected = (
                frappe.db.sql(
                    """
                SELECT COALESCE(SUM(si.grand_total - si.outstanding_amount), 0)
                FROM `tabSales Invoice` si
                JOIN `tabDirect Debit Batch Invoice` ddbi ON ddbi.invoice = si.name
                JOIN `tabDirect Debit Batch` ddb ON ddb.name = ddbi.parent
                WHERE ddb.creation >= %s AND si.docstatus = 1
            """,
                    (last_30d,),
                )[0][0]
                or 0
            )

            collection_rate = (total_collected / total_invoiced * 100) if total_invoiced > 0 else 100

            # Failed collections (invoices with status indicating failure)
            failed_collections = (
                frappe.db.sql(
                    """
                SELECT COUNT(*)
                FROM `tabSales Invoice` si
                JOIN `tabDirect Debit Batch Invoice` ddbi ON ddbi.invoice = si.name
                WHERE si.status IN ('Unpaid', 'Overdue')
                AND si.creation >= %s
            """,
                    (last_30d,),
                )[0][0]
                or 0
            )

            return {
                "sepa.financial.outstanding_amount": float(outstanding_amount),
                "sepa.financial.collection_rate": float(collection_rate),
                "sepa.financial.failed_collections": failed_collections,
            }

        except Exception as e:
            frappe.logger().error(f"Error getting financial metrics: {str(e)}")
            return {}

    def _get_performance_metrics(self) -> Dict[str, Union[int, float]]:
        """Get SEPA performance metrics"""
        try:
            # Memory usage
            memory_snapshot = self.memory_monitor.take_snapshot()

            # A failed reading (valid=False, #3513) is not 0 MB / 0 queries: leave both
            # items out so Zabbix sees "no data" instead of a healthy-looking zero.
            memory_metrics = {}
            if memory_snapshot.valid:
                memory_metrics = {
                    "sepa.performance.memory_usage": float(memory_snapshot.process_memory_mb),
                    # Query count (simplified - would need actual tracking)
                    "sepa.performance.query_count": memory_snapshot.query_cache_size,
                }

            # API response time (get from performance dashboard)
            try:
                api_summary = self.performance_dashboard.get_performance_report(hours=1)
                api_performance = api_summary.get("api_performance", {})

                if api_performance.get("endpoints"):
                    avg_response_times = [
                        endpoint["avg_time_ms"]
                        for endpoint in api_performance["endpoints"].values()
                        if "sepa" in endpoint.get("name", "").lower()
                    ]
                    api_response_time = (
                        sum(avg_response_times) / len(avg_response_times) if avg_response_times else 500.0
                    )
                else:
                    api_response_time = 500.0  # Default value
            except Exception:
                api_response_time = 500.0

            return {
                **memory_metrics,
                "sepa.performance.api_response_time": float(api_response_time),
            }

        except Exception as e:
            frappe.logger().error(f"Error getting performance metrics: {str(e)}")
            return {}

    def _get_business_metrics(self) -> Dict[str, Union[int, float]]:
        """Get SEPA business intelligence metrics"""
        try:
            today_start = get_datetime().replace(hour=0, minute=0, second=0, microsecond=0)

            # Dues invoices generated today
            dues_invoices_today = (
                frappe.db.sql(
                    """
                SELECT COUNT(DISTINCT si.name)
                FROM `tabSales Invoice` si
                INNER JOIN `tabMembership Dues Schedule` mds ON mds.member = si.member
                WHERE si.creation >= %s
                AND si.docstatus = 1
                AND mds.status = 'Active'
                AND si.member IS NOT NULL
            """,
                    (today_start,),
                )[0][0]
                or 0
            )

            # Active dues schedules
            active_schedules = frappe.db.count("Membership Dues Schedule", {"status": "Active"})

            # Payment failure rate (last 7 days)
            last_7d = get_datetime() - timedelta(days=7)

            total_payment_attempts = (
                frappe.db.sql(
                    """
                SELECT COUNT(*)
                FROM `tabSales Invoice` si
                JOIN `tabDirect Debit Batch Invoice` ddbi ON ddbi.invoice = si.name
                JOIN `tabDirect Debit Batch` ddb ON ddb.name = ddbi.parent
                WHERE ddb.creation >= %s AND si.docstatus = 1
            """,
                    (last_7d,),
                )[0][0]
                or 0
            )

            failed_payments = (
                frappe.db.sql(
                    """
                SELECT COUNT(*)
                FROM `tabSales Invoice` si
                JOIN `tabDirect Debit Batch Invoice` ddbi ON ddbi.invoice = si.name
                JOIN `tabDirect Debit Batch` ddb ON ddb.name = ddbi.parent
                WHERE ddb.creation >= %s
                AND si.docstatus = 1
                AND si.status IN ('Unpaid', 'Overdue')
            """,
                    (last_7d,),
                )[0][0]
                or 0
            )

            payment_failure_rate = (
                (failed_payments / total_payment_attempts * 100) if total_payment_attempts > 0 else 0
            )

            return {
                "sepa.business.dues_invoices_today": dues_invoices_today,
                "sepa.business.active_schedules": active_schedules,
                "sepa.business.payment_failures_rate": float(payment_failure_rate),
            }

        except Exception as e:
            frappe.logger().error(f"Error getting business metrics: {str(e)}")
            return {}

    def _get_health_metrics(self) -> Dict[str, Union[int, float]]:
        """Get SEPA system health metrics"""
        try:
            # Overall health status
            try:
                system_health = self.performance_dashboard.get_system_health()
                health_status = system_health.get("status", "unknown")

                # Convert to numeric for Zabbix
                if health_status == "healthy":
                    overall_status = 2
                elif health_status == "degraded":
                    overall_status = 1
                else:
                    overall_status = 0
            except Exception:
                overall_status = 1  # Default to warning

            # Scheduler status
            try:
                scheduler_check = self.performance_dashboard._check_scheduler_health()
                scheduler_status_str = scheduler_check.get("status", "unknown")

                if scheduler_status_str == "ok":
                    scheduler_status = 2
                elif scheduler_status_str == "warning":
                    scheduler_status = 1
                else:
                    scheduler_status = 0
            except Exception:
                scheduler_status = 1

            # Error rate (last hour)
            last_1h = get_datetime() - timedelta(hours=1)

            # Count recent errors from error log
            error_count = frappe.db.count("Error Log", {"creation": [">=", last_1h]})

            # Approximate error rate (errors per hour as percentage)
            error_rate = min(error_count, 100)  # Cap at 100%

            return {
                "sepa.health.overall_status": overall_status,
                "sepa.health.scheduler_status": scheduler_status,
                "sepa.health.error_rate": float(error_rate),
            }

        except Exception as e:
            frappe.logger().error(f"Error getting health metrics: {str(e)}")
            return {}

    def _get_security_metrics(self) -> Dict[str, Union[int, float]]:
        """Get API security metrics from security monitoring system"""
        try:
            # Get security dashboard data
            security_dashboard = self.security_monitor.get_security_dashboard()

            # Extract current metrics
            current_metrics = security_dashboard.get("current_metrics")
            if not current_metrics:
                # Return default safe values if no metrics available
                return {
                    "api.security.score": 85.0,
                    "api.security.active_incidents": 0,
                    "api.security.auth_failures": 0,
                    "api.security.rate_limit_violations": 0,
                    "api.security.csrf_failures": 0,
                    "api.security.validation_errors": 0,
                    "api.security.framework_health": 2,  # healthy
                }

            # Count active incidents by severity
            active_incidents = security_dashboard.get("active_incidents", [])
            total_active_incidents = len(active_incidents)

            # Determine framework health status
            framework_health = 2  # healthy by default

            # Check for critical or high severity incidents
            critical_incidents = len([i for i in active_incidents if i.get("threat_level") == "critical"])
            high_incidents = len([i for i in active_incidents if i.get("threat_level") == "high"])

            if critical_incidents > 0:
                framework_health = 0  # critical
            elif high_incidents > 2 or total_active_incidents > 5:
                framework_health = 1  # degraded

            return {
                "api.security.score": float(current_metrics.get("security_score", 85.0)),
                "api.security.active_incidents": total_active_incidents,
                "api.security.auth_failures": current_metrics.get("auth_failures", 0),
                "api.security.rate_limit_violations": current_metrics.get("rate_limit_violations", 0),
                "api.security.csrf_failures": current_metrics.get("csrf_failures", 0),
                "api.security.validation_errors": current_metrics.get("validation_errors", 0),
                "api.security.framework_health": framework_health,
            }

        except Exception as e:
            frappe.logger().error(f"Error getting security metrics: {str(e)}")
            # Return safe default values on error
            return {
                "api.security.score": 85.0,
                "api.security.active_incidents": 0,
                "api.security.auth_failures": 0,
                "api.security.rate_limit_violations": 0,
                "api.security.csrf_failures": 0,
                "api.security.validation_errors": 0,
                "api.security.framework_health": 1,  # degraded (since we had an error)
            }

    def get_zabbix_discovery_data(self) -> Dict[str, Any]:
        """
        Get Zabbix low-level discovery data for SEPA items

        Returns:
            Discovery data for dynamic item creation
        """
        try:
            discovery_data = {"data": []}

            # Discover SEPA batches for individual monitoring
            recent_batches = frappe.db.sql(
                """
                SELECT name, status, total_amount, creation
                FROM `tabDirect Debit Batch`
                WHERE creation >= DATE_SUB(NOW(), INTERVAL 7 DAY)
                ORDER BY creation DESC
                LIMIT 20
            """,
                as_dict=True,
            )

            for batch in recent_batches:
                discovery_data["data"].append(
                    {
                        "{#BATCH_NAME}": batch.name,
                        "{#BATCH_STATUS}": batch.status,
                        "{#BATCH_AMOUNT}": str(batch.total_amount),
                        "{#BATCH_DATE}": batch.creation.strftime("%Y-%m-%d"),
                    }
                )

            # Note: Bank account discovery removed as Direct Debit Batch doesn't have bank_account field
            # This could be implemented by linking to SEPA Mandate bank details if needed

            return discovery_data

        except Exception as e:
            log_error(e, context={"operation": "get_zabbix_discovery_data"}, module="sepa_zabbix_enhanced")
            return {"data": []}

    def get_zabbix_item_prototype(self, item_key: str) -> Optional[Dict[str, Any]]:
        """
        Get Zabbix item prototype configuration

        Args:
            item_key: Zabbix item key

        Returns:
            Item prototype configuration
        """
        if item_key in self.zabbix_items:
            config = self.zabbix_items[item_key]
            return {
                "key": item_key,
                "name": config["name"],
                "type": "zabbix_agent",
                "value_type": config["type"],
                "description": config["description"],
                "units": config.get("units", ""),
                "delay": config.get("update_interval", "1m"),
                "history": "7d",
                "trends": "365d",
            }
        return None

    def get_zabbix_trigger_prototypes(self) -> List[Dict[str, Any]]:
        """
        Get Zabbix trigger prototype configurations for SEPA monitoring

        Returns:
            List of trigger configurations
        """
        triggers = [
            {
                "name": "SEPA Batch Processing Failure",
                "expression": "{verenigingen:sepa.batch.success_rate.last()}<90",
                "priority": "high",
                "description": "SEPA batch success rate below 90%",
            },
            {
                "name": "SEPA Stuck Batches Detected",
                "expression": "{verenigingen:sepa.batch.stuck_count.last()}>5",
                "priority": "average",
                "description": "More than 5 SEPA batches are stuck in processing",
            },
            {
                "name": "SEPA High Memory Usage",
                "expression": "{verenigingen:sepa.performance.memory_usage.last()}>1024",
                "priority": "warning",
                "description": "SEPA operations using more than 1GB memory",
            },
            {
                "name": "SEPA No Daily Batches",
                "expression": "{verenigingen:sepa.batch.count.daily.last()}=0 and {verenigingen:sepa.business.active_schedules.last()}>0",
                "priority": "warning",
                "description": "No SEPA batches created today despite active schedules",
            },
            {
                "name": "SEPA High Payment Failure Rate",
                "expression": "{verenigingen:sepa.business.payment_failures_rate.last()}>15",
                "priority": "high",
                "description": "SEPA payment failure rate exceeds 15%",
            },
            {
                "name": "SEPA System Critical Health",
                "expression": "{verenigingen:sepa.health.overall_status.last()}=0",
                "priority": "disaster",
                "description": "SEPA system health is critical",
            },
            {
                "name": "SEPA Mandates Expiring",
                "expression": "{verenigingen:sepa.mandate.expiring_count.last()}>50",
                "priority": "warning",
                "description": "More than 50 SEPA mandates are expiring soon",
            },
            # API Security Triggers
            {
                "name": "API Security Score Critical",
                "expression": "{verenigingen:api.security.score.last()}<50",
                "priority": "disaster",
                "description": "API security score has dropped below 50",
            },
            {
                "name": "API Security Score Low",
                "expression": "{verenigingen:api.security.score.last()}<70",
                "priority": "high",
                "description": "API security score has dropped below 70",
            },
            {
                "name": "API Security Active Incidents",
                "expression": "{verenigingen:api.security.active_incidents.last()}>0",
                "priority": "high",
                "description": "Active API security incidents detected",
            },
            {
                "name": "API Authentication Failures High",
                "expression": "{verenigingen:api.security.auth_failures.last()}>20",
                "priority": "high",
                "description": "High number of API authentication failures",
            },
            {
                "name": "API Rate Limit Violations",
                "expression": "{verenigingen:api.security.rate_limit_violations.last()}>50",
                "priority": "average",
                "description": "Excessive API rate limit violations detected",
            },
            {
                "name": "API CSRF Attack Detected",
                "expression": "{verenigingen:api.security.csrf_failures.last()}>10",
                "priority": "high",
                "description": "Potential CSRF attack detected - multiple validation failures",
            },
            {
                "name": "API Security Framework Degraded",
                "expression": "{verenigingen:api.security.framework_health.last()}=1",
                "priority": "average",
                "description": "API security framework is in degraded state",
            },
            {
                "name": "API Security Framework Critical",
                "expression": "{verenigingen:api.security.framework_health.last()}=0",
                "priority": "disaster",
                "description": "API security framework is in critical state",
            },
        ]

        return triggers

    def test_zabbix_connectivity(self) -> Dict[str, Any]:
        """
        Test Zabbix connectivity and data collection

        Returns:
            Test results
        """
        try:
            # Test metric collection
            start_time = time.time()
            metrics = self.get_zabbix_metrics()
            collection_time = time.time() - start_time

            # Test discovery data
            discovery_data = self.get_zabbix_discovery_data()

            # Validate metrics
            validation_results = []
            for key, metric in metrics.get("metrics", {}).items():
                if isinstance(metric.get("value"), (int, float)):
                    validation_results.append(f"✓ {key}: {metric['value']}")
                else:
                    validation_results.append(f"✗ {key}: invalid value type")

            return {
                "success": True,
                "collection_time_ms": collection_time * 1000,
                "metrics_collected": len(metrics.get("metrics", {})),
                "discovery_items": len(discovery_data.get("data", [])),
                "validation_results": validation_results,
                "sample_metrics": {k: v["value"] for k, v in list(metrics.get("metrics", {}).items())[:5]},
                "timestamp": metrics.get("timestamp"),
                "host": metrics.get("host"),
            }

        except Exception as e:
            return {"success": False, "error": str(e), "timestamp": int(time.time())}


# Global Zabbix integration instance
_zabbix_integration = SEPAZabbixIntegration()


# API Functions


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@public_api
def get_sepa_zabbix_metrics() -> Dict[str, Any]:
    """
    Get SEPA metrics for Zabbix monitoring

    Returns:
        Zabbix-formatted metrics
    """
    # See _require_zabbix_auth (#3734): raised BEFORE the swallowing try/except below.
    _require_zabbix_auth()
    try:
        return _zabbix_integration.get_zabbix_metrics()
    except Exception as e:
        frappe.logger().error(f"Error in get_sepa_zabbix_metrics: {str(e)}")
        return {
            "timestamp": int(time.time()),
            "metrics": {},
            "host": frappe.local.site or "verenigingen",
            "status": "error",
            "error": str(e),
        }


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@public_api
def get_sepa_zabbix_discovery() -> Dict[str, Any]:
    """
    Get Zabbix low-level discovery data for SEPA

    Returns:
        Discovery data
    """
    # See _require_zabbix_auth (#3734): raised BEFORE the swallowing try/except below.
    _require_zabbix_auth()
    try:
        return _zabbix_integration.get_zabbix_discovery_data()
    except Exception as e:
        frappe.logger().error(f"Error in get_sepa_zabbix_discovery: {str(e)}")
        return {"data": []}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def get_zabbix_item_config(item_key: str) -> Optional[Dict[str, Any]]:
    """
    Get Zabbix item configuration

    Args:
        item_key: Zabbix item key

    Returns:
        Item configuration
    """
    return _zabbix_integration.get_zabbix_item_prototype(item_key)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def get_zabbix_trigger_configs() -> List[Dict[str, Any]]:
    """
    Get Zabbix trigger configurations

    Returns:
        List of trigger configurations
    """
    return _zabbix_integration.get_zabbix_trigger_prototypes()


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def test_sepa_zabbix_integration() -> Dict[str, Any]:
    """
    Test SEPA Zabbix integration

    Returns:
        Test results
    """
    if Roles.SYSTEM_MANAGER not in frappe.get_roles():
        frappe.throw(_("Only system managers can test Zabbix integration"))

    return _zabbix_integration.test_zabbix_connectivity()


# Compatibility wrapper for existing Zabbix integration
@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
@public_api
def get_enhanced_metrics_for_zabbix() -> Dict[str, Any]:
    """
    Enhanced version of get_metrics_for_zabbix with SEPA-specific metrics

    Returns:
        Combined metrics from original and SEPA-enhanced monitoring
    """
    # See _require_zabbix_auth (#3734): raised BEFORE the swallowing try/except below.
    _require_zabbix_auth()
    try:
        # Get SEPA-specific metrics
        sepa_metrics = _zabbix_integration.get_zabbix_metrics()

        # Try to get original metrics if available
        try:
            from verenigingen.monitoring.zabbix_integration import get_metrics_for_zabbix

            original_metrics = get_metrics_for_zabbix()

            # Merge metrics
            combined_metrics = original_metrics.get("metrics", {})
            combined_metrics.update(sepa_metrics.get("metrics", {}))

            return {
                "timestamp": sepa_metrics.get("timestamp"),
                "metrics": combined_metrics,
                "host": sepa_metrics.get("host"),
                "status": "success",
                "enhanced": True,
            }

        except ImportError:
            # Return only SEPA metrics if original integration not available
            return sepa_metrics

    except Exception as e:
        frappe.logger().error(f"Error in get_enhanced_metrics_for_zabbix: {str(e)}")
        return {
            "timestamp": int(time.time()),
            "metrics": {},
            "host": frappe.local.site or "verenigingen",
            "status": "error",
            "error": str(e),
        }


# Helper function for direct integration
def get_zabbix_integration_instance() -> SEPAZabbixIntegration:
    """Get the global Zabbix integration instance"""
    return _zabbix_integration
