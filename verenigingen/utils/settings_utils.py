#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Settings Utilities for Verenigingen
====================================

Centralized settings retrieval with caching and error handling.
Eliminates scattered frappe.get_single() calls throughout the codebase.

Key Features:
- Cached settings retrieval for better performance
- Consistent error handling across all settings
- Type hints and comprehensive documentation
- Fallback mechanisms for missing settings
- Returns Frappe Document objects (supports attribute access)

Usage:
    from verenigingen.utils.settings_utils import (
        get_verenigingen_settings,
        get_payments_settings,
        get_e_boekhouden_settings,
        get_mollie_settings
    )

    # All getters return Document objects supporting attribute access
    settings = get_verenigingen_settings()
    if settings:
        default_company = settings.company  # Attribute access

    # For payment/SEPA/financial settings
    pay_settings = get_payments_settings()
    if pay_settings:
        iban = pay_settings.company_iban  # Attribute access
        income_account = pay_settings.dues_income_account
"""

from typing import Any, Dict, Optional

import frappe
from frappe import _
from frappe.utils import cint

from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


def get_verenigingen_settings() -> Optional[Any]:
    """
    Get Verenigingen Settings with error handling.

    Returns:
        Frappe Document object with settings (supports attribute access like
        settings.company). Returns None only when the read FAILED (an Error Log
        row is written); callers must treat None as "settings unavailable".

    Error Handling:
        A deadlock or lock-wait timeout (NON_RESUMABLE_DB_ERRORS) is re-raised: it has
        already destroyed the caller's transaction state (#4158). Any other failure is
        logged and returns None. It never writes: ``frappe.get_single`` returns a default
        document even for a Single with no stored rows, so no lazy create is needed, and
        ``create_default_verenigingen_settings`` ends in ``Document.insert``, which on a
        Single deletes the stored rows first (#1957). Creation belongs to the install and
        after-migrate steps, which call it directly.

    Usage:
        settings = get_verenigingen_settings()
        if settings:
            company = settings.company  # Attribute access
    """
    try:
        return frappe.get_single("Verenigingen Settings")
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:  # swallow-ok: caller-checks (None = read failed, callers guard on falsy)
        frappe.log_error(
            title="Failed to load Verenigingen Settings",
            message=frappe.get_traceback(),
        )
        return None


def payments_settings_unavailable_message() -> str:
    """The one user-facing message for a None from get_payments_settings() (#4165)."""
    return _("Payments settings could not be read; see Error Log")


DEFAULT_DUES_KEYWORDS = ("contributie",)  # equals the DocType default of dues_keywords


def parse_dues_keywords(value: Optional[str]) -> list:
    """The ONE reading of ``Verenigingen Payments Settings.dues_keywords`` (#4680).

    Comma-separated, stripped, lower-cased, empty tokens dropped (an empty keyword is a
    substring of every text). A value with no usable token (None, "", " ", ",,") means the
    default word, so every reader agrees on what a blank setting means.
    """
    keywords = [token.strip().lower() for token in (value or "").split(",") if token.strip()]
    return keywords or list(DEFAULT_DUES_KEYWORDS)


def get_payments_settings() -> Optional[Any]:
    """
    Get Verenigingen Payments Settings with error handling.

    This DocType contains:
    - Financial settings (company IBAN, BIC, bank accounts)
    - SEPA Direct Debit configuration (creditor ID, mandate naming)
    - Batch processing settings
    - Invoicing and communications settings
    - Dues account fields (dues_income_account, dues_payments_receivable_account)
    - Payment description templates (mollie_subscription_description_template, etc.)

    Returns:
        Frappe Document object with settings (supports attribute access like
        settings.company_iban). Returns None only when the read FAILED (an Error Log
        row is written); callers must treat None as "settings unavailable".

    Error Handling:
        A deadlock or lock-wait timeout (NON_RESUMABLE_DB_ERRORS) is re-raised: it has
        already destroyed the caller's transaction state and this helper sits on the
        Sales Invoice validate path (#4146). Any other failure is logged and returns
        None. It never writes: ``frappe.get_single`` returns a default document even for
        a Single with no stored rows, so no lazy create is needed, and inserting after a
        failed read would replace the stored values with defaults and commit them.

    Usage:
        settings = get_payments_settings()
        if settings:
            iban = settings.company_iban  # Attribute access
            income_account = settings.dues_income_account
    """
    try:
        return frappe.get_single("Verenigingen Payments Settings")
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:  # swallow-ok: caller-checks (None = read failed; dereferencers guard, #4165)
        from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

        reraise_if_job_timeout(e)
        frappe.log_error(
            title="Failed to load Verenigingen Payments Settings",
            message=frappe.get_traceback(),
        )
        return None


def get_e_boekhouden_settings() -> Optional[Dict[str, Any]]:
    """
    Get E-Boekhouden Settings with caching and error handling.

    Returns:
        Dict with settings if found, None if error occurs

    Error Handling:
        Returns None on any database or access errors.
        Logs errors for debugging purposes.

    Performance:
        Uses frappe.get_single() for settings retrieval.
    """
    try:
        settings = frappe.get_single("E-Boekhouden Settings")
        return settings
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.logger().error(f"Error retrieving E-Boekhouden Settings: {str(e)}")
        return None


def get_mollie_settings(gateway_name: str = "Default") -> Optional[Dict[str, Any]]:
    """
    Get Mollie Settings for specified gateway with caching.

    Args:
        gateway_name: Name of the gateway settings to retrieve (default: "Default")

    Returns:
        Dict with settings if found, None if error occurs

    Error Handling:
        Returns None if gateway not found or on database errors.
        Logs errors for debugging purposes.

    Performance:
        Uses frappe.get_cached_doc() for better performance.
    """
    try:
        if not frappe.db.exists("Mollie Settings", gateway_name):
            frappe.logger().warning(f"Mollie Settings '{gateway_name}' does not exist")
            return None

        settings = frappe.get_doc("Mollie Settings", gateway_name)
        return settings.as_dict()
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.logger().error(f"Error retrieving Mollie Settings '{gateway_name}': {str(e)}")
        return None


def get_system_settings() -> Optional[Dict[str, Any]]:
    """
    Get System Settings with caching and error handling.

    Returns:
        Dict with settings if found, None if error occurs

    Error Handling:
        Returns None on any database or access errors.
        Logs errors for debugging purposes.

    Performance:
        Uses frappe.get_single() for settings retrieval.
    """
    try:
        settings = frappe.get_single("System Settings")
        return settings
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.logger().error(f"Error retrieving System Settings: {str(e)}")
        return None


def get_domain_settings() -> Optional[Dict[str, Any]]:
    """
    Get Domain Settings with caching and error handling.

    Returns:
        Dict with settings if found, None if error occurs

    Error Handling:
        Returns None on any database or access errors.
        Logs errors for debugging purposes.

    Performance:
        Uses frappe.get_single() for settings retrieval.
    """
    try:
        settings = frappe.get_single("Domain Settings")
        return settings
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.logger().error(f"Error retrieving Domain Settings: {str(e)}")
        return None


def get_brand_settings() -> Optional[Dict[str, Any]]:
    """
    Get Brand Settings with caching and error handling.

    Returns:
        Dict with settings if found, None if error occurs

    Error Handling:
        Returns None on any database or access errors.
        Logs errors for debugging purposes.

    Performance:
        Uses frappe.get_single() for settings retrieval.
    """
    try:
        settings = frappe.get_single("Brand Settings")
        return settings
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.logger().error(f"Error retrieving Brand Settings: {str(e)}")
        return None


# Convenience functions for commonly accessed setting values


def resolve_company(*, required: bool = True) -> Optional[str]:
    """The one answer to "which company does this app act for".

    Order: Verenigingen Settings.company, then the Global Defaults company, then the
    user's default Company. Settings come first so that every caller agrees with the
    configured organization; the user default is the last resort, never the first.

    A company that is set but no longer exists is refused here (``frappe.ValidationError``)
    rather than handed on to fail at a later insert. It does NOT fall through to the next
    source: a dangling Settings.company is a configuration error to fix, not to paper over.

    Args:
        required: raise ``frappe.ValidationError`` when no source names a company (the
            default: a booking must be visibly refused, not skipped). ``False`` returns
            None instead, for callers that can legitimately run without one. It does NOT
            relax the exists check: ``required=False`` still raises for a configured
            company that no longer exists, so a caller that must never raise (a validator
            that reports, a job that carries on) has to catch ``frappe.ValidationError``.
    """
    company = (
        frappe.db.get_single_value("Verenigingen Settings", "company")
        or frappe.defaults.get_global_default("company")
        or frappe.defaults.get_user_default("Company")
    )
    if not company:
        if required:
            frappe.throw(
                _(
                    "No company configured. "
                    "Please set company in Verenigingen Settings or configure a default company in Global Defaults."
                ),
                frappe.ValidationError,
            )
        return None
    if not frappe.db.exists("Company", company):
        frappe.throw(
            _("Company '{0}' does not exist. Please check the company name.").format(company),
            frappe.ValidationError,
        )
    return company


def get_e_boekhouden_api_credentials() -> Optional[Dict[str, str]]:
    """
    Get E-Boekhouden REST API credentials safely.

    The current E-Boekhouden Settings DocType uses the REST API and exposes
    `api_token` (encrypted Password) and `api_url` (Data). The legacy SOAP
    fields (`username` / `security_code`) no longer exist on the doctype.

    Returns:
        Dict with 'api_token' and 'api_url' if found, None on error

    Security:
        Uses get_password() for secure retrieval of the encrypted api_token.
    """
    try:
        settings_doc = frappe.get_doc("E-Boekhouden Settings")
        if not settings_doc:
            return None

        return {
            "api_token": (
                # raise_exception=False: an unconfigured token must yield None,
                # not raise.
                settings_doc.get_password("api_token", raise_exception=False)
                if hasattr(settings_doc.__class__, "get_password")
                else settings_doc.get("api_token")
            ),
            "api_url": settings_doc.get("api_url"),
        }
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.logger().error(f"Error retrieving E-Boekhouden API credentials: {str(e)}")
        return None


def get_mollie_api_key(gateway_name: str = "Default") -> Optional[str]:
    """
    Get Mollie API key securely.

    Args:
        gateway_name: Name of the gateway settings (default: "Default")

    Returns:
        API key if found, None otherwise

    Security:
        Uses get_password() method for secure credential retrieval
    """
    try:
        if not frappe.db.exists("Mollie Settings", gateway_name):
            return None

        settings = frappe.get_doc("Mollie Settings", gateway_name)
        if hasattr(settings.__class__, "get_password"):
            return settings.get_password("api_key")
        return settings.get("api_key")
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.logger().error(f"Error retrieving Mollie API key for '{gateway_name}': {str(e)}")
        return None


def is_e_boekhouden_enabled() -> bool:
    """
    Check if E-Boekhouden integration is enabled.

    The E-Boekhouden REST integration is considered enabled when an API token
    is configured (there is no separate enable flag; `api_token` is the gating
    credential for the REST API).

    Returns:
        True if an API token is configured, False otherwise
    """
    try:
        api_token = frappe.db.get_single_value("E-Boekhouden Settings", "api_token")
        return bool(api_token)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.logger().error(f"Error checking E-Boekhouden enabled state: {str(e)}")
        return False


def read_chapter_management_flag() -> Optional[bool]:
    """Read ``Verenigingen Settings.enable_chapter_management``; None when the read FAILED.

    The one place this flag is read (#3906). Policy, ruled by the maintainer 2026-12-05 and
    matching #733: a failed read means chapters are treated as DISABLED and an Error Log row is
    written, so the caller can tell "off" (False) from "could not read" (None) and decline to
    cache the latter. A deadlock or lock-wait timeout is re-raised with its own class: it has
    already destroyed the caller's savepoints and must not be flattened into a settings answer
    (#2711).

    A read that SUCCEEDS but finds no stored value (a Single with no row, as on a site where the
    setting was never saved) means disabled: frappe.db.get_single_value does not apply the field
    default (1), it casts the missing Check value to 0. Every former copy treated it the same
    way (`== 1` / cint).
    """
    try:
        return bool(cint(frappe.db.get_single_value("Verenigingen Settings", "enable_chapter_management")))
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:  # swallow-ok: caller-checks (None = read failed; fail closed by ruling, #3906)
        frappe.log_error(
            title="Failed to check chapter management setting (treated as disabled)",
            message=frappe.get_traceback(),
        )
        return None


def is_chapter_management_enabled() -> bool:
    """True when chapter management is on; False when off OR when the setting cannot be read."""
    return bool(read_chapter_management_flag())


def is_mollie_enabled(gateway_name: str = "Default") -> bool:
    """
    Check if Mollie integration is configured.

    Mollie Settings is a Single DocType; it has no `enabled`/`api_key` fields.
    Integration is considered enabled when a secret key is configured. We honor
    `test_mode` to check the key that would actually be used (test vs live), so
    a half-configured Single (only the unused key set) reads as not-enabled.

    Args:
        gateway_name: Legacy gateway parameter. A non-Single name resolves to
            "does not exist" and returns False; the Single is "Mollie Settings".

    Returns:
        True if the relevant secret key is configured, False otherwise
    """
    try:
        if not frappe.db.exists("Mollie Settings", gateway_name):
            return False

        settings_doc = frappe.get_doc("Mollie Settings", gateway_name)

        # In test mode the test key is used; otherwise the live key.
        key_field = "test_secret_key" if settings_doc.get("test_mode") else "live_secret_key"

        if hasattr(settings_doc.__class__, "get_password"):
            # raise_exception=False: an unconfigured Password field has no stored
            # value, and get_password() would otherwise raise.
            secret = settings_doc.get_password(key_field, raise_exception=False)
        else:
            secret = settings_doc.get(key_field)

        return bool(secret)
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.logger().error(f"Error checking Mollie enabled state for '{gateway_name}': {str(e)}")
        return False


# Template context helpers — extract duplicate patterns from template pages


DEFAULT_DAYS_BACK_LIMIT = 1825  # 5 years


def populate_mollie_context(context) -> None:
    """Populate standard Mollie context fields for template pages.

    Sets on context: mollie_configured, test_mode, api_key_type, mollie_settings.
    On failure, sets safe defaults (unconfigured, test mode).
    """
    try:
        mollie_settings = frappe.get_single("Mollie Settings")
        context.mollie_configured = bool(mollie_settings.test_secret_key or mollie_settings.live_secret_key)
        context.test_mode = mollie_settings.test_mode
        context.api_key_type = "test" if mollie_settings.test_mode else "live"
        context.mollie_settings = mollie_settings
    except Exception:
        context.mollie_configured = False
        context.test_mode = True
        context.api_key_type = "unknown"
        context.mollie_settings = frappe._dict({"payment_retrieval_days_back_limit": DEFAULT_DAYS_BACK_LIMIT})


def populate_income_calculator_context(context, settings=None) -> None:
    """Populate income calculator context fields from Verenigingen Settings.

    Args:
        context: Template context object to populate.
        settings: Optional pre-loaded Verenigingen Settings document.
            If None, loads from DB.

    Sets on context: enable_income_calculator, income_percentage_rate, calculator_description.
    """
    if settings is None:
        settings = get_verenigingen_settings()
    if not settings:
        return
    context.enable_income_calculator = getattr(settings, "enable_income_calculator", 0)
    context.income_percentage_rate = getattr(settings, "income_percentage_rate", 0.5)
    context.calculator_description = getattr(
        settings,
        "calculator_description",
        "Our suggested contribution is 0.5% of your monthly net income."
        " This helps ensure fair and equitable contributions based on your financial capacity.",
    )


def get_mollie_days_back_limit() -> int:
    """Get the payment_retrieval_days_back_limit from Mollie Settings.

    Returns:
        Max days back for payment retrieval (default 1825 = 5 years).
    """
    try:
        mollie_settings = frappe.get_single("Mollie Settings")
        return mollie_settings.payment_retrieval_days_back_limit or DEFAULT_DAYS_BACK_LIMIT
    except Exception:
        return DEFAULT_DAYS_BACK_LIMIT


# Cache invalidation utilities


def clear_settings_cache():
    """
    Clear all settings cache for immediate refresh.

    Use this after making changes to any settings DocTypes.
    """
    try:
        # Clear specific settings caches
        cache_keys = [
            "Verenigingen Settings",
            "Verenigingen Payments Settings",
            "E-Boekhouden Settings",
            "System Settings",
            "Domain Settings",
            "Brand Settings",
        ]

        for key in cache_keys:
            try:
                frappe.cache().delete_key(f"single:{key}")
            except (ConnectionError, TimeoutError) as cache_error:
                frappe.logger().warning(f"Cache delete failed for '{key}': {cache_error}")
            except Exception as e:
                frappe.logger().error(f"Unexpected cache error for '{key}': {e}")

        frappe.logger().info("Settings cache cleared successfully")

    except Exception as e:
        frappe.logger().error(f"Error clearing settings cache: {str(e)}")


def refresh_settings_cache():
    """
    Refresh all settings cache by clearing and reloading.

    Use this to ensure latest settings are loaded.
    """
    clear_settings_cache()

    # Preload commonly used settings
    get_verenigingen_settings()
    get_payments_settings()
    get_e_boekhouden_settings()
    get_system_settings()

    frappe.logger().info("Settings cache refreshed successfully")
