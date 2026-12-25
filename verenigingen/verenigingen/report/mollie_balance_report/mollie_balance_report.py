"""
Mollie Balance Report

Provides balance information from Mollie in Frappe report format.
"""

import frappe
from frappe import _
from frappe.utils import escape_html, flt, formatdate, getdate

from verenigingen.utils.security.client_ip import get_client_ip_or_none
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.dashboards.financial_dashboard import FinancialDashboard
from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config


def execute(filters=None):
    """
    Execute the Mollie Balance Report

    Returns:
        tuple: (columns, data)
    """
    columns = get_columns()
    data = get_data(filters)

    return columns, data


def get_columns():
    """Get report columns"""
    return [
        {"label": _("Currency"), "fieldname": "currency", "fieldtype": "Data", "width": 100},
        {"label": _("Available Balance"), "fieldname": "available", "fieldtype": "Currency", "width": 150},
        {"label": _("Pending Balance"), "fieldname": "pending", "fieldtype": "Currency", "width": 150},
        {"label": _("Total Balance"), "fieldname": "total", "fieldtype": "Currency", "width": 150},
        {"label": _("Status"), "fieldname": "status", "fieldtype": "Data", "width": 100},
        {"label": _("Last Updated"), "fieldname": "last_updated", "fieldtype": "Datetime", "width": 160},
    ]


def get_data(filters=None):
    """Get balance data from Mollie dashboard.

    A failure is not an empty or zero result (#4797). In a web request it is thrown, because a Number
    Card shows no messages and would add an empty result up to 0. In a background job it is one row
    without amounts: frappe's ``send_monthly`` sends every monthly report in one unguarded loop, so
    an exception here would roll back the mails of the other reports too.

    Neither consumer works at present: the shipped report has an empty ``ref_doctype``, so frappe
    cannot run it for anyone.
    """
    data = []

    try:
        # SECURITY: Validate user has permission to access financial configuration
        if not frappe.has_permission("Mollie Settings", "read"):
            frappe.msgprint(_("Insufficient permissions to access Mollie configuration"))
            frappe.logger().warning(
                f"Unauthorized Mollie configuration access attempt by {frappe.session.user} in balance report"
            )
            return data

        # Check if Mollie Backend API is enabled
        if not get_mollie_config().is_backend_api_enabled():
            frappe.msgprint(_("Mollie Backend API is not enabled. Please enable it in Mollie Settings."))
            return data

        # AUDIT: Log configuration access for financial compliance
        frappe.logger().info(
            f"Mollie Balance Report: Configuration accessed by {frappe.session.user} "
            f"from {get_client_ip_or_none() or 'unknown IP'}"
        )

        # Get password field (requires direct settings access)
        settings = frappe.get_single("Mollie Settings")
        oat = settings.get_password("organization_access_token", raise_exception=False)
        if not oat:
            frappe.msgprint(
                _("Organization Access Token is not configured. Please configure it in Mollie Settings.")
            )
            return data

        # Get dashboard data
        dashboard = FinancialDashboard()
        summary = dashboard.get_dashboard_summary()

        balance_overview = summary.get("balance_overview", {})
        if "error" in balance_overview:
            raise frappe.ValidationError(balance_overview["error"])

        if balance_overview.get("balances"):
            for balance in balance_overview["balances"]:
                available = flt(balance.get("available", 0))
                pending = flt(balance.get("pending", 0))

                data.append(
                    {
                        "currency": balance.get("currency", "EUR"),
                        "available": available,
                        "pending": pending,
                        "total": available + pending,
                        "status": balance.get("status", "active"),
                        "last_updated": balance_overview.get("last_updated"),
                    }
                )
        else:
            # Fallback to summary data
            available = flt(balance_overview.get("total_available_eur", 0))
            pending = flt(balance_overview.get("total_pending_eur", 0))

            data.append(
                {
                    "currency": "EUR",
                    "available": available,
                    "pending": pending,
                    "total": available + pending,
                    "status": balance_overview.get("health_status", "unknown"),
                    "last_updated": balance_overview.get("last_updated"),
                }
            )

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.log_error(f"Mollie Balance Report error: {str(e)}", "Mollie Balance Report")
        reason = escape_html(str(e))
        if frappe.request:
            frappe.throw(_("Error loading Mollie balance data: {0}").format(reason))
        return [
            {
                "currency": None,
                "available": None,
                "pending": None,
                "total": None,
                "status": _("Not available: {0}").format(reason),
                "last_updated": None,
            }
        ]

    return data
