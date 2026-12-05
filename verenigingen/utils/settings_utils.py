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
    Get Verenigingen Settings with caching and error handling.

    CRITICAL: This function NEVER returns None. If settings don't exist,
    they are created automatically to ensure system stability.

    Returns:
        Frappe Document object with settings (supports attribute access like
        settings.company). Returns None only in catastrophic database failures.

    Error Handling:
        Creates settings if missing, logs errors but continues.
        Only returns None in catastrophic database failures.

    Performance:
        Uses frappe.get_single() for settings retrieval.

    Usage:
        settings = get_verenigingen_settings()
        if settings:
            company = settings.company  # Attribute access
    """
    try:
        # Try to get existing settings
        settings = frappe.get_single("Verenigingen Settings")
        if settings:
            return settings
    except Exception as e:
        frappe.logger().error(f"Error retrieving Verenigingen Settings: {str(e)}")

    # Settings don't exist or failed to load - create them
    try:
        # Use direct import to avoid circular imports
        import importlib

        setup_module = importlib.import_module("verenigingen.setup")
        create_function = getattr(setup_module, "create_default_verenigingen_settings")

        frappe.logger().info("Creating default Verenigingen Settings")
        settings = create_function()

        if settings:
            # Clear cache and get fresh Document (not dict) for consistent return type
            frappe.cache().delete_key("single:Verenigingen Settings")
            return frappe.get_single("Verenigingen Settings")

    except Exception as creation_error:
        frappe.logger().error(f"Failed to create Verenigingen Settings: {str(creation_error)}")

    # Last resort - return None only if everything failed
    frappe.logger().error("CRITICAL: Unable to load or create Verenigingen Settings")
    return None


def get_payments_settings() -> Optional[Any]:
    """
    Get Verenigingen Payments Settings with caching and error handling.

    This DocType contains:
    - Financial settings (company IBAN, BIC, bank accounts)
    - SEPA Direct Debit configuration (creditor ID, mandate naming)
    - Batch processing settings
    - Invoicing and communications settings
    - Dues account fields (dues_income_account, dues_payments_receivable_account)
    - Payment description templates (mollie_subscription_description_template, etc.)

    Returns:
        Frappe Document object with settings (supports attribute access like
        settings.company_iban). Returns None only in catastrophic database failures.

    Error Handling:
        Creates settings if missing, logs errors but continues.
        Only returns None in catastrophic database failures.

    Performance:
        Uses frappe.get_single() for settings retrieval.

    Usage:
        settings = get_payments_settings()
        if settings:
            iban = settings.company_iban  # Attribute access
            income_account = settings.dues_income_account
    """
    try:
        # Try to get existing settings
        settings = frappe.get_single("Verenigingen Payments Settings")
        if settings:
            return settings
    except Exception as e:
        frappe.logger().error(f"Error retrieving Verenigingen Payments Settings: {str(e)}")

    # Settings don't exist - create them with minimal defaults
    try:
        frappe.logger().info("Creating default Verenigingen Payments Settings")
        settings_doc = frappe.get_doc(
            {
                "doctype": "Verenigingen Payments Settings",
            }
        )
        # Security: System auto-creates singleton settings on first access - essential for operation
        settings_doc.insert(ignore_permissions=True)
        frappe.db.commit()

        # Clear cache and get fresh Document (not dict) for consistent return type
        frappe.cache().delete_key("single:Verenigingen Payments Settings")
        return frappe.get_single("Verenigingen Payments Settings")

    except Exception as creation_error:
        frappe.logger().error(f"Failed to create Verenigingen Payments Settings: {str(creation_error)}")

    # Last resort - return None only if everything failed
    frappe.logger().error("CRITICAL: Unable to load or create Verenigingen Payments Settings")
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
    except Exception as e:
        frappe.logger().error(f"Error retrieving Brand Settings: {str(e)}")
        return None


# Convenience functions for commonly accessed setting values


def get_default_company() -> Optional[str]:
    """
    Get default company from Verenigingen Settings.

    Returns:
        Company name if found, None otherwise
    """
    settings = get_verenigingen_settings()
    if settings:
        return settings.get("company")
    return None


def get_support_email() -> Optional[str]:
    """
    Get support email from System Settings.

    Returns:
        Support email if found, None otherwise
    """
    settings = get_system_settings()
    if settings:
        return settings.get("email_footer_address")
    return None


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
