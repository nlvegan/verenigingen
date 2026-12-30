"""
Enterprise SEPA Configuration Management System for Payment Processing

This module provides comprehensive configuration management for SEPA (Single Euro
Payments Area) payment processing within the Verenigingen platform. It centralizes
all SEPA-related settings, validation rules, and configuration parameters to ensure
consistent and compliant payment processing across the entire system.

Key Features:
    * Centralized SEPA configuration, always read fresh from the stored settings
    * Multi-source configuration aggregation and validation
    * Company-specific SEPA parameters and credentials
    * Batch processing configuration and scheduling
    * Notification and alerting system configuration
    * Validation rules for IBAN, BIC, and creditor identifiers
    * Environment-specific configuration support

Configuration Sources:
    1. Verenigingen Payments Settings DocType (financial/SEPA configuration)
    2. Verenigingen Settings DocType (general settings, company reference)
    3. Company DocType (company-specific information)
    4. System defaults and fallback values
    5. Environment-specific overrides

SEPA Compliance:
    Ensures all configuration parameters comply with SEPA regulations including
    creditor identifier formats, IBAN validation, BIC requirements, and batch
    processing timelines as mandated by European banking standards.

Usage Context:
    This configuration manager is used throughout the SEPA payment processing
    pipeline including mandate management, batch creation, XML generation, and
    reconciliation processes to ensure consistent configuration access.
"""

from typing import Any, Dict, List, Optional

import frappe
from frappe import _
from frappe.utils import add_days, getdate, today

from verenigingen.utils.email_addresses import split_email_addresses
from verenigingen.utils.security.api_security_framework import OperationType, critical_api, high_security_api
from verenigingen.utils.settings_utils import get_payments_settings

UNUSABLE_BATCH_CREATION_DAYS_TITLE = "SEPA batch creation days unusable"


def parse_batch_creation_days(value) -> tuple:
    """The ONE reading of ``Verenigingen Payments Settings.batch_creation_days`` (#4689).

    Returns ``(days, unreadable)``: the days of the month (1-31, sorted, each once) and the
    tokens that are not one. There is deliberately NO fallback day: the two scheduled jobs
    each had their own ("19,20" and "1"), so a blank value collected on days nobody had set.
    A blank value now names no day at all.
    """
    days, unreadable = set(), []
    for token in str(value if value is not None else "").split(","):
        token = token.strip()
        if not token:
            continue
        # Plain digits only: int() would also read "+5", "1_5" and non-ASCII digits as days.
        if token.isascii() and token.isdigit() and 1 <= int(token) <= 31:
            days.add(int(token))
        else:
            unreadable.append(token)
    return sorted(days), unreadable


def batch_creation_days_problem(value) -> Optional[str]:
    """What an operator must be told about the setting, or None when every token is a day."""
    days, unreadable = parse_batch_creation_days(value)
    if not days:
        return (
            f"Verenigingen Payments Settings.batch_creation_days is {value!r}, which names no day "
            "of the month (1-31). Automatic SEPA batch creation is on but will NOT run on any day "
            "until a day is set."
        )
    if unreadable:
        return (
            f"Verenigingen Payments Settings.batch_creation_days is {value!r}: "
            f"{', '.join(unreadable)} is not a day of the month (1-31) and is ignored. "
            f"Automatic SEPA batch creation runs only on day(s) {', '.join(map(str, days))}."
        )
    return None


def batch_creation_days_refusal(value) -> Optional[str]:
    """Why this value may not be stored as the creation days, or None when it may."""
    days, unreadable = parse_batch_creation_days(value)
    if unreadable:
        return _(
            "Batch Creation Days must be days of the month (1-31) separated by commas. Not a day: {0}"
        ).format(", ".join(unreadable))
    if not days:
        return _(
            "Fill in Batch Creation Days (days of the month, 1-31, separated by commas), "
            "or switch automatic batch creation off."
        )
    return None


def report_unusable_batch_creation_days(problem: Optional[str], names_no_day: bool) -> None:
    """Called by each scheduled job, on a day it does not run, once auto creation is known to be on.

    Not called from the parser: the same value is read for display while auto creation is
    off, and a blank value is then nothing to report. A value that names no day also goes
    to the financial admins, because then no automatic batch is created at all; a value
    with a usable day next to an unreadable token still runs, so it is only logged. Like
    the jobs' other failure reports it is sent on every run, so once per job per day until
    the setting is corrected.
    """
    if not problem:
        return
    frappe.log_error(title=UNUSABLE_BATCH_CREATION_DAYS_TITLE, message=problem)
    if names_no_day:
        from verenigingen.verenigingen_payments.api.sepa_batch_notifications import (
            send_system_error_notification,
        )

        send_system_error_notification(problem)


class SEPAConfigManager:
    """
    Centralized manager for all SEPA configuration settings
    Provides validated access to SEPA settings from multiple sources
    """

    # Bank-specific configurations for Dutch banks (ING and Triodos focus)
    BANK_SPECIFIC_CONFIGS = {
        "INGBNL2A": {
            "name": "ING Bank N.V.",
            "requires_structured_address": True,
            "max_remittance_length": 140,
            "supports_supplementary_data": True,
            "preferred_address_format": "structured",
            "mandate_id_max_length": 35,
            "creditor_id_validation": "strict",
        },
        "TRIONL2U": {
            "name": "Triodos Bank N.V.",
            "requires_structured_address": True,
            "max_remittance_length": 140,
            "supports_supplementary_data": True,
            "preferred_address_format": "structured",
            "mandate_id_max_length": 35,
            "creditor_id_validation": "standard",
            "ethical_screening": True,  # Triodos-specific feature
        },
        "ABNANL2A": {
            "name": "ABN AMRO Bank N.V.",
            "requires_structured_address": True,
            "max_remittance_length": 140,
            "supports_supplementary_data": True,
            "requires_creditor_postal_code": True,
        },
        "RABONL2U": {
            "name": "Rabobank",
            "requires_structured_address": True,
            "max_remittance_length": 140,
            "supports_supplementary_data": True,
        },
    }

    def __init__(self):
        # Only the bank map is cached: it is a pure function of the BIC and the class constant,
        # never of stored settings. The settings-derived config and the validation verdict are
        # deliberately NOT cached on this module-level singleton (#4362): per-process state is
        # never invalidated when Verenigingen (Payments) Settings are saved in another worker,
        # and no doc_events hook can reach that worker's copy.
        self._bank_config_cache = {}

    def get_company_sepa_config(self) -> Dict[str, Any]:
        """Get SEPA configuration for the company, built fresh from the stored settings.

        Returns a new dict per call, so callers may mutate it freely.
        """
        # Get general settings (for company reference)
        general_settings = frappe.get_single("Verenigingen Settings")
        # Get payment/SEPA-specific settings
        payment_settings = get_payments_settings()

        # Get company information
        company_name = getattr(general_settings, "company", None) or frappe.defaults.get_global_default(
            "company"
        )
        company = frappe.get_doc("Company", company_name) if company_name else None

        config = {
            # Company basics
            "company_name": company.company_name if company else "",
            "company": company_name or "",
            # SEPA specific settings from Verenigingen Payments Settings
            "company_iban": getattr(payment_settings, "company_iban", ""),
            "company_bic": getattr(payment_settings, "company_bic", ""),
            "creditor_id": getattr(payment_settings, "creditor_id", ""),
            "company_account_holder": getattr(payment_settings, "company_account_holder", "")
            or (company.company_name if company else ""),
            # Batch processing settings
            "batch_creation_days": getattr(payment_settings, "batch_creation_days", None),
            "enable_auto_batch_creation": getattr(payment_settings, "enable_auto_batch_creation", 0),
            "auto_submit_sepa_batches": getattr(payment_settings, "auto_submit_sepa_batches", 0),
            "batch_processing_lead_time": getattr(payment_settings, "batch_processing_lead_time", 7),
            # Notification settings
            "financial_admin_emails": getattr(payment_settings, "financial_admin_emails", ""),
            "send_batch_notifications": getattr(payment_settings, "send_batch_notifications", 1),
            "notification_critical_errors": getattr(payment_settings, "notification_critical_errors", 1),
            "notification_warnings": getattr(payment_settings, "notification_warnings", 1),
            # Error handling settings
            "enable_retry_mechanism": getattr(payment_settings, "enable_retry_mechanism", 1),
            "max_retry_attempts": getattr(payment_settings, "max_retry_attempts", 3),
            "circuit_breaker_enabled": getattr(payment_settings, "circuit_breaker_enabled", 1),
            "circuit_breaker_threshold": getattr(payment_settings, "circuit_breaker_threshold", 5),
            # Invoice and coverage settings
            "invoice_lookback_days": getattr(payment_settings, "invoice_lookback_days", 60),
            "coverage_verification_enabled": getattr(payment_settings, "coverage_verification_enabled", 1),
            "mandate_cache_timeout": getattr(payment_settings, "mandate_cache_timeout", 300),  # 5 minutes
            # XML and file settings
            "sepa_xml_version": getattr(payment_settings, "sepa_xml_version", "pain.008.001.08"),
            "output_directory": getattr(payment_settings, "sepa_output_directory", ""),
            "backup_processed_files": getattr(payment_settings, "backup_processed_files", 1),
        }

        return config

    def get_bank_specific_config(self, bic_code: str) -> Dict[str, Any]:
        """Get bank-specific configuration for ING, Triodos, and other Dutch banks"""
        if bic_code in self._bank_config_cache:
            return self._bank_config_cache[bic_code]

        # Get base configuration or default
        bank_config = self.BANK_SPECIFIC_CONFIGS.get(
            bic_code,
            {
                "name": f"Bank with BIC {bic_code}",
                "requires_structured_address": True,  # Default for all banks as of 2025
                "max_remittance_length": 140,
                "supports_supplementary_data": True,
                "preferred_address_format": "structured",
            },
        )

        # Cache and return
        self._bank_config_cache[bic_code] = bank_config
        return bank_config

    def get_xml_generation_config(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Get XML generation configuration with 2019 version defaults"""
        config = config or self.get_company_sepa_config()

        return {
            "xml_version": config.get("sepa_xml_version", "pain.008.001.08"),
            "namespace": "urn:iso:std:iso:20022:tech:xsd:pain.008.001.08",
            "schema_location": "urn:iso:std:iso:20022:tech:xsd:pain.008.001.08 pain.008.001.08.xsd",
            "supports_structured_address": True,
            "supports_supplementary_data": True,
            "default_address_format": "structured",
        }

    def get_batch_timing_config(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Get batch timing and scheduling configuration"""
        config = config or self.get_company_sepa_config()

        creation_days, _unreadable = parse_batch_creation_days(config.get("batch_creation_days"))

        return {
            "creation_days": creation_days,
            "creation_days_problem": batch_creation_days_problem(config.get("batch_creation_days")),
            "processing_lead_time": config.get("batch_processing_lead_time", 7),
            "auto_creation_enabled": bool(config.get("enable_auto_batch_creation", 0)),
            "auto_submit_enabled": bool(config.get("auto_submit_sepa_batches", 0)),
            "current_day": getdate(today()).day,
            "is_creation_day": getdate(today()).day in creation_days,
            "next_processing_date": add_days(today(), config.get("batch_processing_lead_time", 7)),
        }

    def get_notification_config(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Get notification configuration"""
        config = config or self.get_company_sepa_config()

        # Parse email addresses
        admin_emails = split_email_addresses(config.get("financial_admin_emails"))

        return {
            "admin_emails": admin_emails,
            "notifications_enabled": bool(config.get("send_batch_notifications", 1)),
            "critical_errors_enabled": bool(config.get("notification_critical_errors", 1)),
            "warnings_enabled": bool(config.get("notification_warnings", 1)),
            "has_recipients": len(admin_emails) > 0,
        }

    def get_error_handling_config(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Get error handling and retry configuration"""
        config = config or self.get_company_sepa_config()

        return {
            "retry_enabled": bool(config.get("enable_retry_mechanism", 1)),
            "max_retries": config.get("max_retry_attempts", 3),
            "circuit_breaker_enabled": bool(config.get("circuit_breaker_enabled", 1)),
            "circuit_breaker_threshold": config.get("circuit_breaker_threshold", 5),
            "base_delay": 1.0,  # seconds - could be configurable
            "max_delay": 60.0,  # seconds - could be configurable
            "backoff_multiplier": 2.0,  # could be configurable
        }

    def get_processing_config(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Get invoice processing and coverage configuration"""
        config = config or self.get_company_sepa_config()

        return {
            "lookback_days": config.get("invoice_lookback_days", 60),
            "coverage_verification": bool(config.get("coverage_verification_enabled", 1)),
            "mandate_cache_timeout": config.get("mandate_cache_timeout", 300),
            "batch_size_limit": 1000,  # could be configurable
            "pagination_enabled": True,
        }

    def get_file_handling_config(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Get SEPA file handling configuration"""
        config = config or self.get_company_sepa_config()

        return {
            "xml_version": config.get("sepa_xml_version", "pain.008.001.08"),
            "output_directory": config.get("output_directory", ""),
            "backup_files": bool(config.get("backup_processed_files", 1)),
            "file_naming_pattern": "SEPA-{batch_name}-{date}.xml",
        }

    def validate_sepa_config(self, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Validate complete SEPA configuration"""
        config = config or self.get_company_sepa_config()
        validation_result = {"valid": True, "errors": [], "warnings": [], "missing_optional": []}

        # Required fields validation
        required_fields = {
            "company_iban": "Company IBAN",
            "creditor_id": "Creditor ID (Incassant ID)",
            "company_account_holder": "Company Account Holder Name",
        }

        for field, label in required_fields.items():
            if not config.get(field):
                validation_result["valid"] = False
                validation_result["errors"].append(f"Missing required field: {label}")

        # IBAN format validation
        if config.get("company_iban"):
            try:
                from verenigingen.utils.validation.iban_validator import (
                    derive_bic_from_iban,
                    validate_iban,
                )

                iban_validation = validate_iban(config["company_iban"])
                if not iban_validation["valid"]:
                    validation_result["valid"] = False
                    # validate_iban() returns the failure reason under "message".
                    validation_result["errors"].append(
                        f"Invalid IBAN: {iban_validation.get('message', 'Unknown error')}"
                    )
                elif not config.get("company_bic"):
                    # Auto-derive BIC from the IBAN when one isn't configured.
                    derived_bic = derive_bic_from_iban(config["company_iban"])
                    if derived_bic:
                        config["company_bic"] = derived_bic
                        validation_result["warnings"].append(f"BIC auto-derived from IBAN: {derived_bic}")
            except ImportError:
                validation_result["warnings"].append(
                    "IBAN validator not available - cannot validate IBAN format"
                )

        # Notification configuration validation
        notification_config = self.get_notification_config(config)
        if notification_config["notifications_enabled"] and not notification_config["has_recipients"]:
            validation_result["warnings"].append(
                "Notifications enabled but no admin email addresses configured"
            )

        # Batch timing validation
        timing_config = self.get_batch_timing_config(config)
        if timing_config["auto_creation_enabled"] and not timing_config["creation_days"]:
            validation_result["valid"] = False
            validation_result["errors"].append("Auto batch creation enabled but no creation days configured")

        # Optional field recommendations
        optional_fields = {
            "company_bic": "Company BIC (improves processing speed)",
            "sepa_output_directory": "Output directory for SEPA files",
            "financial_admin_emails": "Admin emails for notifications",
        }

        for field, description in optional_fields.items():
            if not config.get(field):
                validation_result["missing_optional"].append(description)

        return validation_result

    def get_complete_config(self) -> Dict[str, Any]:
        """Get complete SEPA configuration with all sections, from ONE read of the settings"""
        config = self.get_company_sepa_config()
        return {
            "company_sepa": config,
            "batch_timing": self.get_batch_timing_config(config),
            "notifications": self.get_notification_config(config),
            "error_handling": self.get_error_handling_config(config),
            "processing": self.get_processing_config(config),
            "file_handling": self.get_file_handling_config(config),
            "validation": self.validate_sepa_config(config),
        }

    def update_setting(self, section: str, key: str, value: Any) -> bool:
        """Update a specific SEPA setting"""
        try:
            settings = get_payments_settings()

            # Map section.key to actual field names
            field_mapping = {
                "company_sepa.company_iban": "company_iban",
                "company_sepa.company_bic": "company_bic",
                "company_sepa.creditor_id": "creditor_id",
                "company_sepa.company_account_holder": "company_account_holder",
                "batch_timing.batch_creation_days": "batch_creation_days",
                "batch_timing.enable_auto_batch_creation": "enable_auto_batch_creation",
                "batch_timing.auto_submit_sepa_batches": "auto_submit_sepa_batches",
                "batch_timing.batch_processing_lead_time": "batch_processing_lead_time",
                "notifications.financial_admin_emails": "financial_admin_emails",
                "notifications.send_batch_notifications": "send_batch_notifications",
                "error_handling.enable_retry_mechanism": "enable_retry_mechanism",
                "error_handling.max_retry_attempts": "max_retry_attempts",
                "processing.invoice_lookback_days": "invoice_lookback_days",
                "processing.coverage_verification_enabled": "coverage_verification_enabled",
            }

            setting_key = f"{section}.{key}"
            if setting_key in field_mapping:
                field_name = field_mapping[setting_key]
                if field_name == "batch_creation_days" and batch_creation_days_refusal(value):
                    frappe.logger().error(f"Refused SEPA setting {setting_key} = {value!r}")
                    return False
                setattr(settings, field_name, value)
                settings.save()

                frappe.logger().info(f"Updated SEPA setting {setting_key} = {value}")
                return True
            else:
                frappe.logger().error(f"Unknown SEPA setting: {setting_key}")
                return False

        except Exception as e:
            frappe.log_error(
                f"Error updating SEPA setting {section}.{key}: {str(e)}", "SEPA Config Manager Error"
            )
            return False


# Global configuration manager instance
_config_manager = None


def get_sepa_config_manager() -> SEPAConfigManager:
    """Get the global SEPA configuration manager instance"""
    global _config_manager
    if _config_manager is None:
        _config_manager = SEPAConfigManager()
    return _config_manager


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_sepa_config(section: str = None):
    """API to get SEPA configuration"""
    manager = get_sepa_config_manager()

    if section:
        # Return specific section
        method_name = f"get_{section}_config"
        if hasattr(manager, method_name):
            return getattr(manager, method_name)()
        else:
            return {"error": f"Unknown configuration section: {section}"}
    else:
        # Return complete configuration
        return manager.get_complete_config()


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def validate_sepa_configuration():
    """API to validate SEPA configuration"""
    manager = get_sepa_config_manager()
    return manager.validate_sepa_config()


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def update_sepa_setting(section, key, value):
    """API to update a SEPA setting"""
    manager = get_sepa_config_manager()
    success = manager.update_setting(section, key, value)

    if success:
        return {"success": True, "message": f"Updated {section}.{key} successfully"}
    else:
        return {"success": False, "message": f"Failed to update {section}.{key}"}
