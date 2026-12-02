"""
SEPA Batch Validation Notification System
Handles automated notifications for batch processing validation results
"""

import frappe
from frappe import _
from frappe.utils import get_url_to_form, today

from verenigingen.utils.constants import Roles
from verenigingen.utils.notification_helpers import resolve_admin_recipients
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api, standard_api
from verenigingen.utils.security.authorization import (
    SEPAOperation,
    SEPAPermissionLevel,
    require_sepa_permission,
)
from verenigingen.utils.settings_utils import get_payments_settings
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

NO_RECIPIENTS_LOG_TITLE = "SEPA notification recipients"
NO_RECIPIENTS_CACHE_PREFIX = "sepa_no_recipients_logged"


def _get_email_config_service():
    """Get EmailConfigurationService if available.

    Returns None if the service or DocType is not yet installed,
    allowing graceful degradation during migrations.
    """
    try:
        from verenigingen.services.communication.email_configuration_service import (
            get_email_configuration_service,
        )

        return get_email_configuration_service()
    except Exception:
        return None


def get_financial_admin_emails(notification_key=None, default_roles=None, include_payments_settings=True):
    """Get email addresses for financial administrators

    The shared staff resolver in key-first mode (utils.notification_helpers):
    1. the notification key's own recipients (Verenigingen Email Configuration)
    2. Email Configuration admin emails, only when configured
    3. Verenigingen Payments Settings.financial_admin_emails (unless ``include_payments_settings`` is False:
       an alert whose audience was ruled to be the key row and then ``default_roles`` alone, #2107)
    4. enabled holders of ``default_roles`` (default: the admin roles, Roles.ADMIN_PAIR)

    The Administrator user is never a recipient (it is not in active use), and there is no
    literal fallback address (#2002). Recipients are resolved whatever the key's enabled state (EmailService skips a
    disabled key itself). When nobody resolves, or the lookup fails, one Error Log row per key per
    day is written (none for a disabled key) and the caller gets [], which every caller treats as "send nothing".
    """
    try:
        recipients = resolve_admin_recipients(
            notification_key=notification_key,
            extra_emails=_payments_settings_recipients() if include_payments_settings else (),
            default_roles=default_roles,
            exclude_users=("Administrator",),
            key_first=True,
        )
        reason = "no recipient is configured and no enabled user holds the role"
    except frappe.QueryDeadlockError:
        # 1213 rolled the transaction back; "no recipients" would make the caller return quietly (#2996)
        raise
    except Exception as e:
        recipients = []
        reason = f"the recipient lookup failed: {e}\n{frappe.get_traceback(with_context=False)}"

    if not recipients and _is_enabled(notification_key):
        _log_no_recipients_once(notification_key, reason)
    return recipients


def _is_enabled(notification_key):
    """False for a disabled key: nothing is sent for it (EmailService skips it), so a gap in
    its recipients is not worth an Error Log row. Recipients are resolved regardless."""
    config_service = _get_email_config_service()
    if not notification_key or not config_service:
        return True
    return config_service.is_notification_enabled(notification_key)


def _payments_settings_recipients():
    emails = getattr(get_payments_settings(), "financial_admin_emails", None)
    return [email.strip() for email in emails.split(",") if email.strip()] if emails else []


def _log_no_recipients_once(notification_key, reason):
    """Error Log row at most once a day per key, so a daily scheduler does not flood the log."""
    cache = frappe.cache()
    cache_key = f"{NO_RECIPIENTS_CACHE_PREFIX}:{notification_key or 'any'}"
    if cache.get_value(cache_key):
        return
    cache.set_value(cache_key, 1, expires_in_sec=86400)
    frappe.log_error(
        title=NO_RECIPIENTS_LOG_TITLE,
        message=f"Not sent ({notification_key or 'SEPA notification'}): {reason}. "
        "Set recipients in Verenigingen Email Configuration or Payments Settings.",
    )


def send_critical_batch_notification(batch, errors):
    """Send urgent notification for blocked batches"""
    try:
        recipients = get_financial_admin_emails("sepa_batch_error")
        if not recipients:
            return

        subject = f"🚨 URGENT: SEPA Batch {batch.name} Blocked - Manual Intervention Required"

        # MIGRATED: Use unified EmailService with payment notification template
        from verenigingen.services.communication.email_service import get_email_service

        email_service = get_email_service()

        # Format error details for template
        error_details = []
        for error in errors:
            error_details.append(
                f"Invoice {error['invoice']}: {error['issue']} (Expected: {error.get('expected', 'N/A')}, Actual: {error.get('actual', 'N/A')})"
            )

        context = {
            "member_name": "Financial Administrator",
            "notification_message": f"SEPA batch processing has been automatically blocked due to {len(errors)} critical sequence type errors that violate SEPA compliance requirements.",
            "payment_reference": batch.name,
            "amount": f"€{batch.total_amount:,.2f}",
            "payment_date": str(batch.batch_date),
            "payment_method": "SEPA Direct Debit",
            "action_required": f"Review and correct sequence types in batch {batch.name}. Critical errors: {'; '.join(error_details[:3])}{'...' if len(error_details) > 3 else ''}",
            "next_steps": "Re-run batch creation after corrections. Monitor submission deadlines: FRST transactions must be submitted 5 business days before target date, RCUR transactions must be submitted 2 business days before target date.",
            "company": get_mollie_config().get_default_company(),
        }

        email_service.send_templated_email(
            template_name="payment_notification",
            recipients=recipients,
            context=context,
            subject_override=subject,
            reference_doctype="Direct Debit Batch",
            reference_name=batch.name,
            notification_key="sepa_batch_error",
            priority="high",
        )

        frappe.logger().info(
            f"Critical batch notification sent for {batch.name} to {len(recipients)} recipients"
        )

    except Exception as e:
        frappe.log_error(
            f"Error sending critical batch notification for {batch.name}: {str(e)}", "Notification System"
        )


def send_batch_warning_notification(batch, warnings):
    """Send informational notification for processed batches with warnings"""
    try:
        recipients = get_financial_admin_emails("sepa_batch_warning")
        if not recipients:
            return

        subject = f"ℹ️ SEPA Batch {batch.name} Processed with Warnings"

        # MIGRATED: Use unified EmailService with payment notification template
        from verenigingen.services.communication.email_service import get_email_service

        email_service = get_email_service()

        # Format warning details for template
        warning_details = []
        for warning in warnings:
            warning_details.append(
                f"Invoice {warning['invoice']}: {warning['issue']} (Expected: {warning.get('expected', 'N/A')}, Actual: {warning.get('actual', 'N/A')})"
            )

        context = {
            "member_name": "Financial Administrator",
            "notification_message": f"SEPA batch has been processed successfully but contains {len(warnings)} sequence type warnings that should be reviewed when convenient.",
            "payment_reference": batch.name,
            "amount": f"€{batch.total_amount:,.2f}",
            "payment_date": str(batch.batch_date),
            "payment_method": "SEPA Direct Debit",
            "next_steps": f"The batch can be submitted as-is, but please review these warnings: {'; '.join(warning_details[:3])}{'...' if len(warning_details) > 3 else ''}",
            "company": get_mollie_config().get_default_company(),
        }

        email_service.send_templated_email(
            template_name="payment_notification",
            recipients=recipients,
            context=context,
            subject_override=subject,
            reference_doctype="Direct Debit Batch",
            reference_name=batch.name,
            notification_key="sepa_batch_warning",
        )

        frappe.logger().info(
            f"Warning batch notification sent for {batch.name} to {len(recipients)} recipients"
        )

    except Exception as e:
        frappe.log_error(
            f"Error sending warning batch notification for {batch.name}: {str(e)}", "Notification System"
        )


def send_daily_batch_summary(validation_summary, batch_result):
    """Send daily summary of batch processing results"""
    try:
        recipients = get_financial_admin_emails("sepa_batch_success")
        if not recipients:
            return

        total_batches = sum(validation_summary.values())
        if total_batches == 0:
            return  # No batches to report

        subject = f"📊 Daily SEPA Batch Summary - {today()}"

        # MIGRATED: Use unified EmailService with payment notification template
        from verenigingen.services.communication.email_service import get_email_service

        email_service = get_email_service()

        status_summary = f"Successfully Processed: {validation_summary.get('processed', 0)} batches, With Warnings: {validation_summary.get('processed_with_warnings', 0)} batches, Blocked: {validation_summary.get('blocked', 0)} batches"

        context = {
            "member_name": "Financial Administrator",
            "notification_message": f"Daily SEPA batch processing summary for {today()}. Total batches: {total_batches}",
            "payment_reference": f"Daily Summary {today()}",
            "amount": f"{batch_result.get('total_invoices', 0)} invoices processed",
            "payment_date": today(),
            "payment_method": "SEPA Batch Processing",
            "next_steps": f"Processing Results: {status_summary}. Batches Created: {batch_result.get('batches_created', 0)}. Success Rate: {((validation_summary.get('processed', 0) + validation_summary.get('processed_with_warnings', 0)) / total_batches * 100):.1f}%",
            "action_required": (
                f"{validation_summary.get('blocked', 0)} batch(es) require manual intervention"
                if validation_summary.get("blocked", 0) > 0
                else None
            ),
            "company": get_mollie_config().get_default_company(),
        }

        email_service.send_templated_email(
            template_name="payment_notification",
            recipients=recipients,
            context=context,
            subject_override=subject,
            reference_doctype=None,
            reference_name=None,
            notification_key="sepa_batch_success",
        )

        frappe.logger().info(f"Daily batch summary sent to {len(recipients)} recipients")

    except Exception as e:
        frappe.log_error(f"Error sending daily batch summary: {str(e)}", "Notification System")


def send_system_error_notification(error_message):
    """Send notification for system-level errors"""
    try:
        recipients = get_financial_admin_emails("sepa_batch_error")
        if not recipients:
            return

        subject = f"🔥 CRITICAL: SEPA Batch System Error - {today()}"

        # MIGRATED: Use unified EmailService with payment notification template
        from verenigingen.services.communication.email_service import get_email_service

        email_service = get_email_service()

        context = {
            "member_name": "System Administrator",
            "notification_message": "The automated SEPA batch processing system has encountered a critical error that prevented batch creation.",
            "payment_reference": f"System Error {today()}",
            "amount": "N/A",
            "payment_date": str(frappe.utils.now()),
            "payment_method": "SEPA System",
            "action_required": f"Critical system error: {error_message[:200]}{'...' if len(error_message) > 200 else ''}",
            "next_steps": "Check system logs for detailed error information. Verify SEPA system configuration and dependencies. Run manual batch creation if needed. Contact system administrator if error persists.",
            "company": get_mollie_config().get_default_company(),
        }

        email_service.send_templated_email(
            template_name="payment_notification",
            recipients=recipients,
            context=context,
            subject_override=subject,
            reference_doctype=None,
            reference_name=None,
            notification_key="sepa_batch_error",
            priority="high",
        )

        frappe.logger().error(f"System error notification sent: {error_message}")

    except Exception as e:
        frappe.log_error(f"Error sending system error notification: {str(e)}", "Notification System")


def get_batch_url(batch_name):
    """Get URL to batch document"""
    try:
        return get_url_to_form("Direct Debit Batch", batch_name)
    except Exception:
        return f"{frappe.utils.get_url()}/app/direct-debit-batch/{batch_name}"


def handle_automated_batch_validation(batch, critical_errors, warnings):
    """Handle validation results in automated context"""
    try:
        if critical_errors:
            # BLOCK: Critical SEPA compliance issues
            # "Validation Failed" is an option of `validation_status`, not of `status`;
            # db_set skips Select validation, so an invented status persists and the
            # next save() is rejected (#2946, #1237 class). Maintainer ruling: "Failed".
            batch.db_set("status", "Failed")
            batch.add_comment(
                "Info",
                f"Automated processing blocked: {len(critical_errors)} critical sequence type errors",
            )

            # Send urgent notification
            send_critical_batch_notification(batch, critical_errors)
            return {"action": "blocked", "requires_intervention": True}

        elif warnings:
            # PROCEED WITH WARNING: Minor issues, but notify
            batch.add_comment(
                "Info", f"Processed with {len(warnings)} sequence type warnings - review recommended"
            )

            # Send informational notification
            send_batch_warning_notification(batch, warnings)
            return {"action": "processed_with_warnings", "requires_intervention": False}

        else:
            # PROCEED: No issues
            batch.add_comment("Info", "Sequence type validation passed - no issues found")
            return {"action": "processed", "requires_intervention": False}

    except Exception as e:
        frappe.log_error(
            f"Error handling automated batch validation for {batch.name}: {str(e)}",
            "Batch Validation Handler",
        )
        return {"action": "error", "requires_intervention": True}


@standard_api(operation_type=OperationType.FINANCIAL)
@require_sepa_permission(SEPAPermissionLevel.ADMIN, SEPAOperation.BATCH_VALIDATE)
@frappe.whitelist()
def test_notification_system():
    """Test the notification system - for development/testing only"""
    try:
        # Test email configuration
        recipients = get_financial_admin_emails("email_template_test")
        if not recipients:
            return {"success": False, "error": "No recipients resolved; nothing was sent"}

        subject = "🧪 SEPA Notification System Test"

        # MIGRATED: Use unified EmailService with payment notification template
        from verenigingen.services.communication.email_service import get_email_service

        email_service = get_email_service()

        context = {
            "member_name": "System Administrator",
            "notification_message": "This is a test message to verify the SEPA batch notification system is working correctly.",
            "payment_reference": f"Test {frappe.utils.now()}",
            "amount": "N/A",
            "payment_date": str(frappe.utils.now()),
            "payment_method": "SEPA Notification Test",
            "next_steps": f"System Information: Site: {frappe.local.site}, Recipients Found: {len(recipients)}. If you receive this message, the notification system is configured correctly.",
            "company": get_mollie_config().get_default_company(),
        }

        result = email_service.send_templated_email(
            template_name="payment_notification",
            recipients=recipients,
            context=context,
            subject_override=subject,
            reference_doctype=None,
            reference_name=None,
            notification_key="email_template_test",
        )
        if not result.success or result.skip_reason:
            # A skip (cooldown, disabled key, opt-out) or a failure sent nothing (#2178)
            return {"success": False, "error": result.skip_reason or "Test notification was not queued"}

        return {
            "success": True,
            "message": f"Test notification sent to {len(recipients)} recipients",
            "recipients": recipients,
        }

    except NON_RESUMABLE_DB_ERRORS:
        # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        frappe.log_error(f"Error testing notification system: {str(e)}", "Notification System")
        return {"success": False, "error": str(e)}
