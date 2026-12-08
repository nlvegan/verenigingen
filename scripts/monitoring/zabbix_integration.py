#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Enhanced Zabbix Integration for Vereinigingen
Consolidates features from multiple implementations and adds Zabbix 7.0 support

This module:
1. Provides metrics endpoints for Zabbix monitoring
2. Handles webhook alerts from Zabbix
3. Supports both legacy and Zabbix 7.0 features
4. Includes auto-remediation capabilities
"""

import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import (
    add_days,
    add_to_date,
    cint,
    cstr,
    flt,
    get_datetime,
    getdate,
    now_datetime,
    today,
)

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.client_ip import get_client_ip_or_none
from verenigingen.utils.security.constant_time import safe_compare_digest

# Member.status values that mean the membership has actually ended. "Terminated" is not
# one of them -- it is not a valid option on the Member.status Select field, so a filter
# on it never matches a real row and the churn metric was always 0. Same core set used by
# services/billing/billing_date_service.py, services/account/account_creation_service.py
# and others across this app (account_creation_service.py's own set also includes
# "Rejected", which is not a churn event -- a rejected applicant never had a membership
# to end).
CHURNED_MEMBER_STATUSES = ["Quit", "Banned", "Deceased"]


class ZabbixIntegration:
    """Main Zabbix integration class supporting both legacy and 7.0 features"""

    def __init__(self):
        self.zabbix_url = frappe.conf.get("zabbix_url", "http://zabbix.example.com")
        self.zabbix_user = frappe.conf.get("zabbix_user")
        self.zabbix_password = frappe.conf.get("zabbix_password")
        self.zabbix_token = frappe.conf.get("zabbix_api_token")  # For Zabbix 7.0
        self.host_name = frappe.conf.get("zabbix_host_name", "frappe-production")
        self.webhook_secret = frappe.conf.get("zabbix_webhook_secret", "")

    def authenticate(self):
        """Authenticate with Zabbix API (supports both token and user/pass)"""
        # Implementation depends on Zabbix version
        pass


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
def get_metrics_for_zabbix():
    """
    Main metrics endpoint for Zabbix monitoring
    Consolidates all metrics from different implementations
    """
    # Guest-reachable endpoint: authenticate the caller (X-Zabbix-Token header /
    # IP allow-list) before exposing business, financial and system metrics.
    if not is_valid_request():
        raise frappe.PermissionError(_("Unauthorized Zabbix metrics request"))

    metrics = {}

    # Business Metrics
    metrics.update(get_business_metrics())

    # Financial Metrics (from main implementation)
    metrics.update(get_financial_metrics())

    # System Health Metrics
    metrics.update(get_system_metrics())

    # Dues Schedule and Invoice Metrics (updated for new system)
    metrics.update(get_dues_schedule_metrics())  # Renamed for clarity

    # Mollie Payment Integration Metrics
    metrics.update(get_mollie_payment_metrics())

    # Performance Metrics (from advanced implementation)
    if frappe.conf.get("enable_advanced_metrics", False):
        metrics.update(get_performance_percentiles())
        metrics.update(get_error_breakdown_metrics())

    # Add metadata for Zabbix 7.0
    if frappe.conf.get("zabbix_version", "6") >= "7":
        return format_metrics_for_zabbix_v7(metrics)

    return {"timestamp": now_datetime().isoformat(), "metrics": metrics}


def _count_recent_member_terminations(days=30):
    """Count members whose membership actually ended within the last ``days`` days.

    Filters on ``member_end_date``, not ``modified``: ``modified`` changes on any later
    edit to the Member document (an address correction, a nightly job), so it would
    re-count an old leaver every time something touches their record, while a leaver who
    is never touched again would drop out of the metric after 30 days regardless of when
    they actually left. ``member_end_date`` is the field the real termination flow writes
    (``update_member_status_safe`` / ``update_termination_status_display`` in
    verenigingen/verenigingen/doctype/member/member_utils.py) and the field the existing
    membership analytics reports already use to answer "when did this member leave".

    The window has an upper bound as well as a lower one. Nothing gates executing a
    termination early with a future ``termination_date`` (a grace-period checkbox, or
    simply a hand-set date), so ``member_end_date`` can legitimately be in the future at
    the moment this runs. A lower-bound-only filter (``>= today - days``) would count
    that member as churn immediately and keep counting them for a full ``days``-day
    window measured from that future date, long after "the last N days" stops
    describing anything that has actually happened.
    """
    return frappe.db.count(
        "Member",
        {
            "status": ["in", CHURNED_MEMBER_STATUSES],
            "member_end_date": ["between", [add_days(today(), -days), today()]],
        },
    )


def get_business_metrics():
    """Get business-related metrics"""
    metrics = {}

    # Member metrics
    metrics["frappe.members.active"] = frappe.db.count("Member", {"status": "Active"})
    metrics["frappe.members.total"] = frappe.db.count("Member")

    # Calculate member metrics
    total_members = metrics["frappe.members.total"]
    if total_members > 0:
        terminated_last_month = _count_recent_member_terminations()
        metrics["frappe.member.churn_rate"] = round((terminated_last_month / total_members) * 100, 2)
    else:
        metrics["frappe.member.churn_rate"] = 0

    # Volunteer metrics
    metrics["frappe.volunteers.active"] = frappe.db.count("Volunteer", {"status": "Active"})

    # Volunteer engagement
    total_volunteers = frappe.db.count("Volunteer")
    if total_volunteers > 0:
        # Count volunteers who have active assignments (child table)
        active_volunteers = frappe.db.sql("""
            SELECT COUNT(DISTINCT v.name) 
            FROM `tabVolunteer` v
            INNER JOIN `tabVolunteer Assignment` va ON va.parent = v.name
            WHERE (va.end_date IS NULL OR va.end_date > NOW())
            AND va.status = 'Active'
        """)[0][0] or 0
        metrics["frappe.volunteer.engagement"] = round((active_volunteers / total_volunteers) * 100, 2)
    else:
        metrics["frappe.volunteer.engagement"] = 0

    # Donation metrics
    today_start = datetime.combine(getdate(), datetime.min.time())
    # v16's query builder rejects a raw "SUM(amount)" string in fields; use the dict form.
    donation_totals = frappe.get_all(
        "Donation", filters={"creation": [">=", today_start]}, fields=[{"SUM": "amount", "as": "total"}]
    )
    metrics["frappe.donations.today"] = float(donation_totals[0].total or 0)

    return metrics


def get_financial_metrics():
    """Get financial and invoice metrics"""
    metrics = {}

    # Invoice metrics for today
    today_start = datetime.combine(getdate(), datetime.min.time())

    # Sales invoices
    sales_invoices_today = frappe.db.count(
        "Sales Invoice", {"docstatus": 1, "posting_date": [">=", today_start.date()]}
    )
    metrics["frappe.invoices.sales_today"] = sales_invoices_today

    # Membership dues invoices (identified by link to dues schedules) - handle gracefully if column doesn't exist
    try:
        membership_invoices_today = (
            frappe.db.sql(
                """
            SELECT COUNT(DISTINCT si.name)
            FROM `tabSales Invoice` si
            INNER JOIN `tabMember` m ON m.customer = si.customer
            INNER JOIN `tabMembership Dues Schedule` mds ON mds.member = m.name
            WHERE si.docstatus = 1 
            AND si.posting_date >= %s
            AND mds.status = 'Active'
        """,
                (today_start.date(),),
            )[0][0]
            or 0
        )
        metrics["frappe.invoices.membership_dues_today"] = membership_invoices_today
    except Exception:
        metrics["frappe.invoices.membership_dues_today"] = 0

    # Total invoices (both sales and purchase)
    total_invoices_today = sales_invoices_today + frappe.db.count(
        "Purchase Invoice", {"docstatus": 1, "posting_date": [">=", today_start.date()]}
    )
    metrics["frappe.invoices.total_today"] = total_invoices_today

    return metrics


def get_system_metrics():
    """Get system health metrics"""
    metrics = {}

    # Error logs
    error_count = frappe.db.count(
        "Error Log", {"creation": [">=", add_days(now_datetime(), -1 / 24)]}  # Last hour
    )
    metrics["frappe.error_logs.count"] = error_count

    # Calculate error rate - handle gracefully if Activity Log doesn't exist
    try:
        total_requests = (
            frappe.db.get_value(
                "Activity Log", {"creation": [">=", add_days(now_datetime(), -1 / 24)]}, "COUNT(*)"
            )
            or 1
        )  # Avoid division by zero
        metrics["frappe.error.rate"] = round((error_count / total_requests) * 100, 2)
    except Exception:
        metrics["frappe.error.rate"] = 0

    # Background jobs - RQ Job table doesn't exist in this installation
    # Setting default values instead of querying non-existent table
    metrics["frappe.queue.pending"] = 0
    metrics["frappe.queue.stuck_jobs"] = 0

    # Database connections
    db_connections = (
        frappe.db.sql(
            """
        SELECT COUNT(*) FROM information_schema.PROCESSLIST 
        WHERE db = %s
    """,
            (frappe.conf.db_name,),
        )[0][0]
        or 0
    )
    metrics["frappe.db.connections"] = db_connections

    # Response time (average from last 100 requests) - handle gracefully if column doesn't exist
    try:
        avg_response_time = (
            frappe.db.get_value(
                "Activity Log", {"creation": [">=", add_days(now_datetime(), -1 / 24)]}, "AVG(response_time)"
            )
            or 0
        )
        metrics["frappe.response.time"] = round(avg_response_time, 2)
    except Exception:
        metrics["frappe.response.time"] = 0

    # Volunteer expense status
    pending_expenses = frappe.db.count("Volunteer Expense", {"status": "Submitted"})
    metrics["frappe.expenses.pending"] = pending_expenses

    return metrics


def get_dues_schedule_metrics():
    """Get dues schedule and invoicing metrics (replaces old subscription metrics)"""
    metrics = {}

    # Active dues schedules
    try:
        active_dues_schedules = frappe.db.count("Membership Dues Schedule", {"status": "Active"})
        metrics["frappe.dues_schedules.active"] = active_dues_schedules

        # Total dues schedules
        total_dues_schedules = frappe.db.count("Membership Dues Schedule")
        metrics["frappe.dues_schedules.total"] = total_dues_schedules

        # Dues schedules by billing frequency
        frequency_counts = frappe.db.sql(
            """
            SELECT billing_frequency, COUNT(*) as count
            FROM `tabMembership Dues Schedule`
            WHERE status = 'Active'
            GROUP BY billing_frequency
        """,
            as_dict=True,
        )

        for freq in frequency_counts:
            safe_key = freq.billing_frequency.lower().replace(" ", "_")
            metrics[f"frappe.dues_schedules.frequency.{safe_key}"] = freq.count

        # NEW MONITORING METRICS REQUESTED

        # Past next invoice dates (schedules with overdue next_invoice_date)
        past_invoice_dates = frappe.db.sql("""
            SELECT COUNT(*) 
            FROM `tabMembership Dues Schedule` 
            WHERE status = 'Active' 
            AND next_invoice_date < CURDATE()
            AND next_invoice_date IS NOT NULL
        """)[0][0] or 0
        metrics["frappe.dues_schedules.past_invoice_dates"] = past_invoice_dates

        # Members without membership (active members without active membership record)
        members_without_membership = frappe.db.sql("""
            SELECT COUNT(*) 
            FROM `tabMember` m
            WHERE m.status = 'Active' 
            AND NOT EXISTS (
                SELECT 1 FROM `tabMembership` mb 
                WHERE mb.member = m.name 
                AND mb.status = 'Active' 
                AND mb.docstatus = 1
            )
        """)[0][0] or 0
        metrics["frappe.members.without_membership"] = members_without_membership

        # Members without billing dues schedule (active members without active dues schedule)
        members_without_dues_schedule = frappe.db.sql("""
            SELECT COUNT(*) 
            FROM `tabMember` m
            WHERE m.status = 'Active' 
            AND NOT EXISTS (
                SELECT 1 FROM `tabMembership Dues Schedule` mds 
                WHERE mds.member = m.name 
                AND mds.status = 'Active'
            )
        """)[0][0] or 0
        metrics["frappe.members.without_dues_schedule"] = members_without_dues_schedule

    except Exception as e:
        frappe.log_error(f"Error getting dues schedule metrics: {str(e)}")
        metrics["frappe.dues_schedules.active"] = 0
        metrics["frappe.dues_schedules.past_invoice_dates"] = 0
        metrics["frappe.members.without_membership"] = 0
        metrics["frappe.members.without_dues_schedule"] = 0

    # Invoices generated today
    try:
        today_start = datetime.combine(getdate(), datetime.min.time())
        invoices_today = frappe.db.count("Sales Invoice", {"creation": [">", today_start], "docstatus": 1})
        metrics["frappe.invoices.generated_today"] = invoices_today

        # Membership invoices today (invoices linked to dues schedules)
        membership_invoices_today = (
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
        metrics["frappe.invoices.membership_today"] = membership_invoices_today

    except Exception as e:
        frappe.log_error(f"Error getting invoice metrics: {str(e)}")
        metrics["frappe.invoices.generated_today"] = 0
        metrics["frappe.invoices.membership_today"] = 0

    # Last invoice generation time
    try:
        last_invoice = frappe.db.get_value(
            "Sales Invoice", {"docstatus": 1}, "creation", order_by="creation desc"
        )

        if last_invoice:
            hours_since = (now_datetime() - get_datetime(last_invoice)).total_seconds() / 3600
            metrics["frappe.invoices.last_generated_hours_ago"] = round(hours_since, 2)
        else:
            # Development-friendly constant for never generated
            NEVER_GENERATED_HOURS = 9999  # Clear indicator of no data
            metrics["frappe.invoices.last_generated_hours_ago"] = NEVER_GENERATED_HOURS
    except Exception:
        metrics["frappe.invoices.last_generated_hours_ago"] = NEVER_GENERATED_HOURS

    # Payment processing metrics
    try:
        # Overdue invoices
        overdue_invoices = frappe.db.count("Sales Invoice", {"status": "Overdue", "docstatus": 1})
        metrics["frappe.invoices.overdue"] = overdue_invoices

        # Total outstanding amount
        outstanding_amount = frappe.db.sql("""
            SELECT SUM(outstanding_amount)
            FROM `tabSales Invoice`
            WHERE docstatus = 1
            AND outstanding_amount > 0
        """)[0][0] or 0
        metrics["frappe.invoices.outstanding_amount"] = float(outstanding_amount)

        # Payment success rate (last 30 days)
        thirty_days_ago = add_days(now_datetime(), -30)
        total_invoices = frappe.db.count(
            "Sales Invoice", {"creation": [">", thirty_days_ago], "docstatus": 1}
        )
        paid_invoices = frappe.db.count(
            "Sales Invoice", {"creation": [">", thirty_days_ago], "docstatus": 1, "status": "Paid"}
        )

        if total_invoices > 0:
            metrics["frappe.invoices.payment_success_rate"] = round((paid_invoices / total_invoices) * 100, 2)
        else:
            metrics["frappe.invoices.payment_success_rate"] = 0

    except Exception as e:
        frappe.log_error(f"Error getting payment metrics: {str(e)}")
        metrics["frappe.invoices.overdue"] = 0
        metrics["frappe.invoices.outstanding_amount"] = 0
        metrics["frappe.invoices.payment_success_rate"] = 0

    return metrics


def get_mollie_payment_metrics():
    """
    Get Mollie API performance and payment metrics
    Tracks API health, cache performance, and payment processing
    """
    metrics = {}

    try:
        # Import Mollie clients
        from verenigingen.verenigingen_payments.clients.balances_client import BalancesClient
        from verenigingen.verenigingen_payments.clients.settlements_client import SettlementsClient

        # Initialize clients
        balances_client = BalancesClient()
        settlements_client = SettlementsClient()

        # === Cache Performance Metrics ===
        if balances_client.enable_cache and hasattr(balances_client, "cache"):
            cache_stats = balances_client.cache.get_stats()
            metrics["frappe.mollie.cache.hits"] = cache_stats.get("hits", 0)
            metrics["frappe.mollie.cache.misses"] = cache_stats.get("misses", 0)
            metrics["frappe.mollie.cache.hit_rate"] = cache_stats.get("hit_rate_percent", 0)
            metrics["frappe.mollie.cache.size"] = cache_stats.get("size", 0)
            metrics["frappe.mollie.cache.evictions"] = cache_stats.get("evictions", 0)

            # Alert if hit rate is low
            if cache_stats.get("hit_rate_percent", 0) < 50:
                metrics["frappe.mollie.cache.status"] = 0  # 0 = problem
            else:
                metrics["frappe.mollie.cache.status"] = 1  # 1 = healthy
        else:
            metrics["frappe.mollie.cache.status"] = -1  # -1 = disabled

        # === Balance Metrics ===
        # Measure API latency on the balance fetch (user-experienced latency)
        import time

        balance_start_time = time.time()
        primary_balance = None

        try:
            # Get primary balance (measures real-world latency: cache hit = fast, miss = slow)
            primary_balance = balances_client.get_primary_balance(use_cache=True)
            balance_fetch_latency = (time.time() - balance_start_time) * 1000  # milliseconds

            # Extract amounts using PaymentDataExtractor
            from verenigingen.verenigingen_payments.utils.payment_data_extractor import (
                get_payment_data_extractor,
            )

            extractor = get_payment_data_extractor()
            amounts = extractor.extract_balance_amounts(primary_balance)

            metrics["frappe.mollie.balance.available"] = amounts.get("available", 0)
            metrics["frappe.mollie.balance.pending"] = amounts.get("pending", 0)
            metrics["frappe.mollie.balance.currency"] = primary_balance.currency or "EUR"

            # Balance health check
            available = amounts.get("available", 0)
            if available < 100:  # Less than €100 available
                metrics["frappe.mollie.balance.health"] = 0  # 0 = low balance warning
            elif available < 500:  # Less than €500 available
                metrics["frappe.mollie.balance.health"] = 1  # 1 = attention needed
            else:
                metrics["frappe.mollie.balance.health"] = 2  # 2 = healthy

        except Exception as e:
            frappe.log_error(f"Error getting Mollie balance metrics: {str(e)}", "Zabbix Mollie Balance Error")
            metrics["frappe.mollie.balance.available"] = -1
            metrics["frappe.mollie.balance.pending"] = -1
            metrics["frappe.mollie.balance.health"] = -1  # -1 = error

        # === Settlement Metrics (Last 24 Hours) ===
        try:
            from datetime import datetime, timedelta

            yesterday = datetime.now() - timedelta(days=1)

            # Get recent settlements
            recent_settlements = settlements_client.list_settlements(
                from_date=yesterday, limit=100, use_cache=True
            )

            metrics["frappe.mollie.settlements.count_24h"] = len(recent_settlements)

            # Calculate total settled amount
            from verenigingen.verenigingen_payments.utils.payment_data_extractor import MollieObjectType

            total_settled = 0
            for settlement in recent_settlements:
                amount = extractor.extract_amount(
                    settlement, source_type=MollieObjectType.SETTLEMENT, allow_zero=True
                )
                total_settled += amount

            metrics["frappe.mollie.settlements.amount_24h"] = total_settled

        except Exception as e:
            frappe.log_error(
                f"Error getting Mollie settlement metrics: {str(e)}", "Zabbix Mollie Settlement Error"
            )
            metrics["frappe.mollie.settlements.count_24h"] = -1
            metrics["frappe.mollie.settlements.amount_24h"] = -1

        # === Bank Transaction Processing Metrics ===
        metrics.update(get_mollie_bank_transaction_metrics())

        # === API Health Check ===
        # Use latency measured during balance fetch (no duplicate API call)
        # This measures user-experienced latency (cache hit = fast, miss = API call)
        if primary_balance is not None:
            # Balance fetch succeeded - use measured latency
            metrics["frappe.mollie.api.latency_ms"] = round(balance_fetch_latency, 2)
            metrics["frappe.mollie.api.status"] = 1  # 1 = up

            # Latency health check
            if balance_fetch_latency > 2000:  # > 2 seconds
                metrics["frappe.mollie.api.health"] = 0  # 0 = slow/problem
            elif balance_fetch_latency > 1000:  # > 1 second
                metrics["frappe.mollie.api.health"] = 1  # 1 = attention
            else:
                metrics["frappe.mollie.api.health"] = 2  # 2 = healthy
        else:
            # Balance fetch failed - API is down
            metrics["frappe.mollie.api.status"] = 0  # 0 = down
            metrics["frappe.mollie.api.latency_ms"] = -1
            metrics["frappe.mollie.api.health"] = -1  # -1 = error

        # === Overall Mollie Integration Health ===
        # Aggregate health check (0=critical, 1=warning, 2=healthy, -1=error)
        health_scores = [
            metrics.get("frappe.mollie.cache.status", -1),
            metrics.get("frappe.mollie.balance.health", -1),
            metrics.get("frappe.mollie.bank_transactions.health", -1),
            metrics.get("frappe.mollie.api.health", -1),
        ]

        # Remove error states (-1) from health calculation
        valid_scores = [s for s in health_scores if s >= 0]

        if not valid_scores:
            metrics["frappe.mollie.overall_health"] = -1  # All checks failed
        elif any(s == 0 for s in valid_scores):
            metrics["frappe.mollie.overall_health"] = 0  # Critical issues
        elif any(s == 1 for s in valid_scores):
            metrics["frappe.mollie.overall_health"] = 1  # Warnings
        else:
            metrics["frappe.mollie.overall_health"] = 2  # All healthy

    except Exception as e:
        frappe.log_error(f"Error getting Mollie payment metrics: {str(e)}", "Zabbix Mollie Metrics Error")
        # Return safe defaults
        metrics["frappe.mollie.overall_health"] = -1
        metrics["frappe.mollie.api.status"] = -1

    return metrics


def get_mollie_bank_transaction_metrics():
    """Count/health metrics for Mollie balance-transaction Bank Transactions (#2088).

    Count, unreconciled and rate all cover the SAME trailing 24 hours (by ``creation``), and
    unreconciled is a subset of the count, so the rate stays within 0-100. "Unreconciled"
    follows the split the reconciliation summary uses (#2082): a submitted row's state is
    ERPNext's ``status``; a draft's is the reconcile pool's own marker, because ERPNext keeps
    every draft at "Pending".

    The window is ``creation``, deliberately not ``date``: ``date`` is Mollie's ``created_at``,
    so a bulk backfill of old balance transactions would be invisible to a ``date`` window.
    Cancelled rows are left out of the window: a cancelled row is neither reconciled nor
    waiting for anyone, so counting it would only inflate the denominator.
    """
    from verenigingen.verenigingen_payments.utils import bank_transaction_status as bts

    metrics = {}
    try:
        window = {
            "reference_number": ["like", "baltr_%"],
            "creation": [">=", add_to_date(now_datetime(), hours=-24)],
            "docstatus": ["!=", 2],
        }

        def count(extra):
            return frappe.db.count("Bank Transaction", {**window, **extra})

        balance_transactions_24h = count({})
        unreconciled = count({"docstatus": 1, "status": "Unreconciled"}) + count(
            {"docstatus": 0, bts.FIELD: bts.FAILED}
        )

        metrics["frappe.mollie.bank_transactions.count_24h"] = balance_transactions_24h
        metrics["frappe.mollie.bank_transactions.unreconciled"] = unreconciled

        # Reconciliation health check
        if balance_transactions_24h > 0:
            reconciliation_rate = ((balance_transactions_24h - unreconciled) / balance_transactions_24h) * 100
            metrics["frappe.mollie.bank_transactions.reconciliation_rate"] = round(reconciliation_rate, 2)

            if reconciliation_rate < 80:
                metrics["frappe.mollie.bank_transactions.health"] = 0  # 0 = problem
            elif reconciliation_rate < 95:
                metrics["frappe.mollie.bank_transactions.health"] = 1  # 1 = attention
            else:
                metrics["frappe.mollie.bank_transactions.health"] = 2  # 2 = healthy
        else:
            # No transactions in 24h - cannot determine health
            metrics["frappe.mollie.bank_transactions.reconciliation_rate"] = -1  # Unknown
            metrics["frappe.mollie.bank_transactions.health"] = -1  # Unknown state

    except Exception as e:
        frappe.log_error(
            title="Zabbix Mollie Bank Transaction Error",
            message=f"Error getting Mollie bank transaction metrics: {str(e)}",
        )
        metrics["frappe.mollie.bank_transactions.count_24h"] = -1
        metrics["frappe.mollie.bank_transactions.unreconciled"] = -1
        metrics["frappe.mollie.bank_transactions.health"] = -1

    return metrics


def get_performance_percentiles():
    """Get performance percentile metrics (from advanced implementation)"""
    metrics = {}

    # Get response times from last hour
    response_times = frappe.db.sql(
        """
        SELECT response_time 
        FROM `tabActivity Log`
        WHERE creation >= %s
        AND response_time IS NOT NULL
        ORDER BY response_time
    """,
        (add_days(now_datetime(), -1 / 24),),
        as_list=True,
    )

    if response_times:
        times = [r[0] for r in response_times]
        count = len(times)

        # Calculate percentiles
        metrics["frappe.performance.response_time_p50"] = times[int(count * 0.5)]
        metrics["frappe.performance.response_time_p95"] = times[int(count * 0.95)]
        metrics["frappe.performance.response_time_p99"] = times[int(count * 0.99)]
    else:
        metrics["frappe.performance.response_time_p50"] = 0
        metrics["frappe.performance.response_time_p95"] = 0
        metrics["frappe.performance.response_time_p99"] = 0

    return metrics


def get_error_breakdown_metrics():
    """Get error breakdown by type (from advanced implementation)"""
    metrics = {}

    # Get error breakdown
    error_types = frappe.db.sql(
        """
        SELECT 
            CASE 
                WHEN error LIKE '%PermissionError%' THEN 'permission'
                WHEN error LIKE '%ValidationError%' THEN 'validation'
                WHEN error LIKE '%DoesNotExist%' THEN 'not_found'
                WHEN error LIKE '%DuplicateEntry%' THEN 'duplicate'
                WHEN error LIKE '%Timeout%' THEN 'timeout'
                ELSE 'other'
            END as error_type,
            COUNT(*) as count
        FROM `tabError Log`
        WHERE creation >= %s
        GROUP BY error_type
    """,
        (add_days(now_datetime(), -1 / 24),),
        as_dict=True,
    )

    for row in error_types:
        metrics[f"frappe.errors.{row.error_type}"] = row.count

    return metrics


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
def health_check():
    """Enhanced health check endpoint with detailed status"""
    # Guest-reachable endpoint: this exposes DB/redis/scheduler/disk/financial
    # internals, so require an authenticated/authorized caller.
    if not is_valid_request():
        raise frappe.PermissionError(_("Unauthorized Zabbix health-check request"))

    checks = {
        "database": check_database_health(),
        "redis": check_redis_health(),
        "scheduler": check_scheduler_health(),
        "disk_space": check_disk_space(),
        "dues_schedules": check_dues_schedule_health(),
        "financial": check_financial_health(),
    }

    # Calculate overall health score
    health_score = sum(1 for v in checks.values() if v.get("status") == "healthy") / len(checks) * 100

    # Determine overall status - configurable thresholds for development
    PERFECT_HEALTH_THRESHOLD = 100
    DEGRADED_HEALTH_THRESHOLD = 80

    if health_score == PERFECT_HEALTH_THRESHOLD:
        overall_status = "healthy"
    elif health_score >= DEGRADED_HEALTH_THRESHOLD:
        overall_status = "degraded"
    else:
        overall_status = "unhealthy"

    return {
        "status": overall_status,
        "score": round(health_score, 2),
        "checks": checks,
        "timestamp": now_datetime().isoformat(),
    }


@frappe.whitelist(allow_guest=True, methods=["POST"])
def zabbix_webhook_receiver():
    """
    Enhanced webhook receiver supporting both legacy and Zabbix 7.0 formats
    Handles alerts, creates issues, and supports auto-remediation
    """
    try:
        # Auto-remediation can flush the cache, fail RQ jobs and restart Redis, so
        # this endpoint MUST authenticate. Require a valid HMAC signature over the
        # request body; validate_webhook_signature() fails closed when no
        # zabbix_webhook_secret is configured, so an unconfigured site rejects all
        # calls rather than executing remediation from an unauthenticated request.
        if not validate_webhook_signature():
            frappe.response["http_status_code"] = 401
            return {"status": "error", "message": "Invalid or missing webhook signature"}

        # Get webhook data
        data = frappe.request.get_json()

        # Detect format (legacy vs 7.0)
        if "event_id" in data:
            alert = process_zabbix_v7_webhook(data)
        else:
            alert = process_legacy_webhook(data)

        # Process based on severity and tags
        if should_auto_remediate(alert):
            result = handle_auto_remediation(alert)
        elif alert["severity"] in ["High", "Disaster"]:
            result = create_issue_from_alert(alert)
        else:
            result = log_alert(alert)

        return {
            "status": "success",
            "action_taken": result.get("action"),
            "reference": result.get("reference"),
        }

    except Exception as e:
        frappe.log_error(f"Zabbix webhook error: {str(e)}")
        frappe.response["http_status_code"] = 500
        return {"status": "error", "message": str(e)}


def format_metrics_for_zabbix_v7(metrics):
    """Format metrics with metadata for Zabbix 7.0"""
    return {
        "timestamp": now_datetime().isoformat(),
        "host": frappe.conf.get("zabbix_host_name", "frappe-production"),
        "metrics": metrics,
        "metadata": {
            "app_version": frappe.get_attr("verenigingen.__version__", "unknown"),
            "frappe_version": frappe.__version__,
            "site": frappe.local.site,
            "environment": frappe.conf.get("environment", "production"),
        },
        "tags": {
            "app": "verenigingen",
            "type": "business",
            "region": frappe.conf.get("region", "eu-west"),
            "tier": frappe.conf.get("tier", "production"),
        },
    }


# Helper functions
def is_valid_request():
    """Validate that a monitoring request is from an authorized source.

    Resolution order: authenticated session with a staff role (``Roles.ADMIN_ROLES``) > Bearer token
    (constant-time compare against ``zabbix_api_token``) > source-IP allow-list
    (``zabbix_allowed_ips``) > explicit ``zabbix_allow_guest`` opt-in.

    Fails CLOSED: with no token configured, no IP allow-list and
    ``zabbix_allow_guest`` unset, an anonymous request is denied. This is what
    keeps the metrics/health endpoints from leaking to the public internet.
    """
    # Internal dashboard calls run as a logged-in STAFF user (#3743: a plain login, e.g. a
    # portal Member, is not enough; the metrics include SEPA amounts and counts).
    if frappe.session.user and frappe.session.user != "Guest":
        if Roles.ADMIN_ROLES.intersection(frappe.get_roles()):
            return True

    # The remaining checks need an HTTP request; there is none for CLI/in-process
    # calls, where the authenticated-user branch above already applied.
    request = getattr(frappe.local, "request", None)

    # External (Zabbix) calls authenticate with a shared token sent in the
    # custom `X-Zabbix-Token` header. We deliberately do NOT use `Authorization:
    # Bearer` — Frappe intercepts that header for its own API-key/OAuth auth and
    # rejects a non-Frappe token with 401 before this endpoint runs. Compare in
    # constant time, and only when a token is actually configured, so an unset
    # token can never be matched by an empty/placeholder header.
    configured_token = frappe.conf.get("zabbix_api_token")
    if configured_token and request is not None:
        presented = (frappe.get_request_header("X-Zabbix-Token") or "").strip()
        if presented and safe_compare_digest(presented, str(configured_token)):
            return True

    # Optional source-IP allow-list.
    allowed_ips = frappe.conf.get("zabbix_allowed_ips") or []
    if allowed_ips and request is not None:
        client_ip = get_client_ip_or_none()
        if client_ip and client_ip in allowed_ips:
            return True

    # Explicit, deliberate opt-in for unauthenticated access (default: deny).
    return bool(frappe.conf.get("zabbix_allow_guest", False))


def is_valid_zabbix_request():
    """Validate if request is from authorized Zabbix server (legacy function)"""
    # Check API token
    auth_header = frappe.get_request_header("Authorization")
    if auth_header:
        token = auth_header.replace("Bearer ", "")
        return token == frappe.conf.get("zabbix_api_token")

    # Check IP whitelist
    allowed_ips = frappe.conf.get("zabbix_allowed_ips", [])
    if allowed_ips:
        client_ip = get_client_ip_or_none()
        return client_ip in allowed_ips

    # Allow guest access if explicitly configured
    return frappe.conf.get("zabbix_allow_guest", False)


def validate_webhook_signature():
    """Validate the Zabbix webhook HMAC signature.

    Fails CLOSED: returns False when no ``zabbix_webhook_secret`` is configured,
    when there is no request, or when the signature header is missing/incorrect.
    The secret guards a dangerous auto-remediation endpoint, so "no secret" must
    mean "reject", never "allow".
    """
    secret = frappe.conf.get("zabbix_webhook_secret")
    if not secret:
        return False

    request = getattr(frappe.local, "request", None)
    if request is None:
        return False

    signature = frappe.get_request_header("X-Zabbix-Signature")
    if not signature:
        return False

    # Calculate expected signature
    body = request.get_data()
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    return safe_compare_digest(signature, expected)


def check_database_health():
    """Check database connectivity and performance"""
    try:
        start = time.time()
        frappe.db.sql("SELECT 1")
        response_time = (time.time() - start) * 1000

        return {
            "status": "healthy" if response_time < 100 else "degraded",
            "response_time_ms": round(response_time, 2),
        }
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


def check_redis_health():
    """Check Redis connectivity"""
    try:
        frappe.cache().ping()
        return {"status": "healthy"}
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


def check_scheduler_health():
    """Check if scheduler is running properly"""
    last_run = frappe.db.get_value("Scheduled Job Log", {}, "creation", order_by="creation desc")

    if not last_run:
        return {"status": "unhealthy", "error": "No scheduler runs found"}

    minutes_since = (now_datetime() - get_datetime(last_run)).total_seconds() / 60

    if minutes_since < 10:
        return {"status": "healthy", "last_run_minutes_ago": round(minutes_since, 2)}
    else:
        return {"status": "unhealthy", "last_run_minutes_ago": round(minutes_since, 2)}


def check_disk_space():
    """Check available disk space"""
    import shutil

    stat = shutil.disk_usage("/")
    percent_used = (stat.used / stat.total) * 100

    if percent_used < 80:
        status = "healthy"
    elif percent_used < 90:
        status = "degraded"
    else:
        status = "unhealthy"

    return {
        "status": status,
        "percent_used": round(percent_used, 2),
        "gb_free": round(stat.free / (1024**3), 2),
    }


def check_dues_schedule_health():
    """Check dues schedule processing health"""
    # Check if dues schedules are being processed
    last_run = frappe.db.get_value(
        "Scheduled Job Log",
        {"scheduled_job_type": ["like", "%process_all_dues_schedule%"]},
        "creation",
        order_by="creation desc",
    )

    # Also check for dues schedule specific processing
    last_dues_run = frappe.db.get_value(
        "Scheduled Job Log",
        {"scheduled_job_type": ["like", "%dues_schedule%"]},
        "creation",
        order_by="creation desc",
    )

    # Use the more recent of the two
    if last_dues_run and (not last_run or get_datetime(last_dues_run) > get_datetime(last_run)):
        last_run = last_dues_run

    if not last_run:
        return {"status": "unhealthy", "error": "Dues schedule processing never run"}

    hours_since = (now_datetime() - get_datetime(last_run)).total_seconds() / 3600

    if hours_since < 25:  # Should run daily
        return {"status": "healthy", "last_run_hours_ago": round(hours_since, 2)}
    else:
        return {"status": "unhealthy", "last_run_hours_ago": round(hours_since, 2)}


def check_financial_health():
    """Check financial processing health"""
    # Check for stuck invoices
    stuck_invoices = frappe.db.count(
        "Sales Invoice", {"docstatus": 0, "creation": ["<", add_days(now_datetime(), -1)]}
    )

    if stuck_invoices == 0:
        return {"status": "healthy"}
    elif stuck_invoices < 5:
        return {"status": "degraded", "stuck_invoices": stuck_invoices}
    else:
        return {"status": "unhealthy", "stuck_invoices": stuck_invoices}


def should_auto_remediate(alert):
    """Check if alert should trigger auto-remediation"""
    # Check for auto_remediate tag (Zabbix 7.0)
    if any(tag.get("tag") == "auto_remediate" for tag in alert.get("tags", [])):
        return True

    # Check for specific trigger patterns
    auto_remediate_triggers = ["High memory usage", "Stuck background jobs", "Redis connection failed"]

    return any(trigger in alert.get("trigger_name", "") for trigger in auto_remediate_triggers)


def handle_auto_remediation(alert):
    """Handle auto-remediation for specific alerts"""
    trigger = alert.get("trigger_name", "")

    if "High memory usage" in trigger:
        # Clear caches
        frappe.cache().delete_keys("*")
        return {"action": "cleared_cache", "reference": "Memory freed"}

    elif "Stuck background jobs" in trigger:
        # Clear stuck jobs
        frappe.db.sql(
            """
            UPDATE `tabRQ Job` 
            SET status = 'failed' 
            WHERE status = 'started' 
            AND started_at < %s
        """,
            (add_days(now_datetime(), -30 / 1440),),
        )  # 30 minutes old
        frappe.db.commit()
        return {"action": "cleared_stuck_jobs", "reference": "Jobs cleared"}

    elif "Redis connection failed" in trigger:
        # Restart Redis (requires sudo permissions)
        import subprocess

        try:
            subprocess.run(["sudo", "systemctl", "restart", "redis"], check=True)
            return {"action": "restarted_redis", "reference": "Redis restarted"}
        except:
            return {"action": "failed", "reference": "Could not restart Redis"}

    return {"action": "no_remediation", "reference": "No auto-remediation available"}


def create_issue_from_alert(alert):
    """Create an Issue from high-severity alert"""
    issue = frappe.new_doc("Issue")
    issue.subject = f"[Zabbix Alert] {alert.get('trigger_name', 'Unknown Alert')}"
    issue.description = f"""
**Alert Details:**
- Host: {alert.get('host', 'Unknown')}
- Severity: {alert.get('severity', 'Unknown')}
- Time: {alert.get('timestamp', now_datetime())}
- Value: {alert.get('value', 'N/A')}

**Additional Data:**
{json.dumps(alert.get('operational_data', {}), indent=2)}
"""
    issue.priority = "High" if alert.get("severity") == "Disaster" else "Medium"
    issue.issue_type = "System Alert"
    # Security: only called from zabbix_webhook_receiver, after validate_webhook_signature()
    # (HMAC, fails closed without a configured secret); the guest session cannot insert an Issue.
    issue.insert(ignore_permissions=True)

    # Send email notification via EmailService for central control
    recipients = frappe.conf.get("alert_recipients", [])
    if recipients:
        try:
            from verenigingen.services.communication.email_service import get_email_service

            email_service = get_email_service()
            email_service.send_simple_email(
                recipients=recipients,
                subject=issue.subject,
                message=issue.description,
                notification_key="zabbix_system_alert",
                reference_doctype="Issue",
                reference_name=issue.name,
            )
        except ImportError:
            # Fallback if EmailService not available (e.g., during migrations)
            frappe.sendmail(
                recipients=recipients,
                subject=issue.subject,
                message=issue.description,
                delayed=False,
            )

    return {"action": "created_issue", "reference": issue.name}


def log_alert(alert):
    """Log alert to Analytics Alert Log if available"""
    try:
        # Try to use Analytics Alert Log if it exists
        if frappe.db.exists("DocType", "Analytics Alert Log"):
            log = frappe.new_doc("Analytics Alert Log")
            log.alert_name = alert.get("trigger_name", "Unknown Alert")
            log.alert_type = "Zabbix Alert"
            log.severity = alert.get("severity", "Info")
            log.details = json.dumps(alert)
            # Security: only called from zabbix_webhook_receiver, after validate_webhook_signature()
            # (HMAC, fails closed without a configured secret); the guest session cannot insert a log.
            log.insert(ignore_permissions=True)
            return {"action": "logged_alert", "reference": log.name}
    except:
        pass

    # Fallback to error log
    frappe.log_error(f"Zabbix Alert: {alert.get('trigger_name')}", json.dumps(alert, indent=2))

    return {"action": "logged_to_error_log", "reference": "Error Log"}


def process_zabbix_v7_webhook(data):
    """Process Zabbix 7.0 webhook format"""
    # Safe extraction of nested webhook data
    trigger_data = data.get("trigger")
    host_data = data.get("host")

    return {
        "event_id": data.get("event_id"),
        "trigger_id": data.get("trigger_id"),
        "trigger_name": trigger_data.get("name") if isinstance(trigger_data, dict) else None,
        "severity": trigger_data.get("severity") if isinstance(trigger_data, dict) else None,
        "host": host_data.get("name") if isinstance(host_data, dict) else None,
        "timestamp": data.get("timestamp"),
        "value": data.get("value"),
        "operational_data": data.get("operational_data", {}),
        "tags": data.get("tags", []) + data.get("event_tags", []),
    }


def process_legacy_webhook(data):
    """Process legacy Zabbix webhook format"""
    return {
        "trigger_name": data.get("trigger"),
        "severity": data.get("severity"),
        "host": data.get("host"),
        # Default to an ISO string, not a datetime object: the alert dict is later
        # json.dumps()'d in log_alert(), which would raise on a raw datetime.
        "timestamp": data.get("timestamp", now_datetime().isoformat()),
        "value": data.get("value"),
        "operational_data": {},
        "tags": [],
    }
