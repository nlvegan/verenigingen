"""
Email Utilities for Verenigingen App

This module provides utility functions for email management that integrate
with the email fixtures and Frappe settings.
"""

import frappe

from verenigingen.utils.email_addresses import (
    get_placeholder_email,
    get_test_email,
    is_dev_email,
    is_test_email,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


def get_member_contact_email() -> str:
    """
    Get the member contact email with proper fallback chain.

    Returns:
        str: Member contact email address
    """
    try:
        # First, try to get from Verenigingen Settings
        settings_email = frappe.db.get_single_value("Verenigingen Settings", "member_contact_email")
        if settings_email and settings_email.strip():
            return settings_email.strip()
    except Exception:
        pass

    try:
        # Fallback to Company email
        company = frappe.defaults.get_global_default("company")
        if company:
            company_email = frappe.db.get_value("Company", company, "email")
            if company_email and company_email.strip():
                return company_email.strip()
    except Exception:
        pass

    # Final fallback to placeholder email
    return get_placeholder_email("support")


def get_association_name(settings=None) -> str:
    """
    Get the association name for notice and email headers and signatures: the ONE
    resolver for "who is this mail from" (#4130, #4150). Not for SEPA creditor names:
    the SEPA file takes Company.company_name of Settings.company (sepa_config_service).

    Source order:
      1. Verenigingen Settings.company_name
      2. Company.company_name of Settings.company, else of the global default company
      3. "" (never None, so a template prints nothing instead of "None", and a
         caller that needs a name can test for it)

    Args:
        settings: an already-loaded Verenigingen Settings document (or any object
            exposing company_name / company); read from the database when omitted.
    """
    if settings is None:
        settings = frappe.get_cached_doc("Verenigingen Settings")
    name = getattr(settings, "company_name", None)
    if not name:
        company = getattr(settings, "company", None) or frappe.defaults.get_global_default("company")
        name = frappe.db.get_value("Company", company, "company_name") if company else None
    return name or ""


def get_support_contact_email(allow_placeholder: bool = True) -> str:
    """
    Get the support contact email: the ONE resolver for "who do members write to".

    Source order (#3911 s1_utils-11):
      1. Verenigingen Settings.support_email, the dedicated field ("Support email
         address for member inquiries")
      2. Company.email of the global default company
      3. the placeholder address, unless allow_placeholder is False (portal pages
         hide the contact link rather than show support@example.com to a member)

    Returns:
        str: Support contact email address ("" when nothing is configured and
        allow_placeholder is False)
    """
    try:
        settings_email = frappe.db.get_single_value("Verenigingen Settings", "support_email")
        if settings_email and settings_email.strip():
            return settings_email.strip()
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:
        # Pages must still render without a support link, but leave a trace.
        frappe.log_error(
            title="Support email: Verenigingen Settings read failed",
            message=frappe.get_traceback(),
        )

    try:
        company = frappe.defaults.get_global_default("company")
        if company:
            company_email = frappe.db.get_value("Company", company, "email")
            if company_email and company_email.strip():
                return company_email.strip()
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception:
        frappe.log_error(
            title="Support email: Company email read failed",
            message=frappe.get_traceback(),
        )

    return get_placeholder_email("support") if allow_placeholder else ""


def get_app_contact_email() -> str:
    """
    Get the main app contact email.

    Returns:
        str: App contact email address
    """
    return get_placeholder_email("support")


def get_notification_email() -> str:
    """
    Get email for system notifications.

    Returns:
        str: Notification email address
    """
    return get_placeholder_email("support")


def create_test_user_email(purpose: str, user_id: str = None) -> str:
    """
    Create a test user email address.

    Args:
        purpose: Purpose of the test user (admin, member, volunteer, etc.)
        user_id: Optional user ID to make email unique

    Returns:
        str: Test user email address
    """
    base_email = get_test_email(purpose)

    if user_id:
        # Insert user_id before the @ symbol
        local, domain = base_email.split("@", 1)
        return f"{local}.{user_id}@{domain}"

    return base_email


def sanitize_email_for_testing(email: str) -> str:
    """
    Convert a potentially real email to a safe test email.

    Args:
        email: Original email address

    Returns:
        str: Safe test email address
    """
    if is_test_email(email) or is_dev_email(email):
        return email

    # Convert to test email format
    if "@" in email:
        local_part = email.split("@")[0]
        # Create a test email based on the local part
        return f"{local_part}.test@example.com"

    return get_test_email("generic")


def get_email_for_context(context: dict) -> str:
    """
    Get appropriate email based on context (template context, etc.).

    Args:
        context: Context dictionary containing environment info

    Returns:
        str: Appropriate email address
    """
    # Check if we have member_contact_email in context
    if "member_contact_email" in context:
        return context["member_contact_email"]

    # Check if we have support_email in context
    if "support_email" in context:
        return context["support_email"]

    # Default to member contact email
    return get_member_contact_email()


def validate_email_usage(email: str, context: str = "") -> dict:
    """
    Validate that email usage is appropriate for the environment.

    Args:
        email: Email address to validate
        context: Context where the email is being used

    Returns:
        dict: Validation result with warnings/recommendations
    """
    result = {"is_valid": True, "warnings": [], "recommendations": [], "email_type": "unknown"}

    if is_test_email(email):
        result["email_type"] = "test"
        if "production" in context.lower():
            result["warnings"].append("Test email used in production context")
            result["recommendations"].append("Use production email configuration")
    elif is_dev_email(email):
        result["email_type"] = "development"
        if "production" in context.lower():
            result["warnings"].append("Development email used in production context")
            result["recommendations"].append("Use production email configuration")
    elif email == get_support_contact_email(allow_placeholder=False):
        result["email_type"] = "production"
    else:
        result["email_type"] = "unknown"
        result["warnings"].append("Unknown email type - not in fixtures")
        result["recommendations"].append("Add email to fixtures if it's a standard address")

    return result


# Template helper functions
def get_template_email_context() -> dict:
    """
    Get email context suitable for template rendering.

    Returns:
        dict: Email context for templates
    """
    return {
        "member_contact_email": get_member_contact_email(),
        "support_email": get_support_contact_email(),
        "app_contact_email": get_app_contact_email(),
    }


def update_template_context_with_emails(context: dict) -> dict:
    """
    Update template context with appropriate email addresses.

    Args:
        context: Existing template context

    Returns:
        dict: Updated context with email addresses
    """
    email_context = get_template_email_context()

    # Only update if not already present
    for key, value in email_context.items():
        if key not in context:
            context[key] = value

    return context
