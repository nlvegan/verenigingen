"""
Mollie Sync API Endpoints

API endpoints for synchronizing data between Mollie and the local system.
"""

from typing import Any, Dict, List, Optional

import frappe
from frappe import _
from frappe.utils import now_datetime

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import OperationType, critical_api, standard_api
from verenigingen.utils.sql_like import escape_sql_like_wildcards
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, atomic_status_transition
from verenigingen.verenigingen_payments.core.resilience.job_timeout import (
    reraise_if_job_timeout,
    reraise_lock_error_or_job_timeout,
)
from verenigingen.verenigingen_payments.utils.mollie_customer_id_list import (
    names_listing_customer_id,
)

from ..core.client import MollieClient
from ..exceptions import MollieIntegrationError
from ..services.payment_service import PaymentService
from ..services.subscription_service import SubscriptionService
from ..utils.amount_helpers import extract_amount_currency, extract_amount_float
from ..utils.audit import log_mollie_security_event


@frappe.whitelist(methods=["POST"])
@standard_api(operation_type=OperationType.FINANCIAL)
def sync_payment_status(payment_id: str) -> Dict[str, Any]:
    """
    Synchronize payment status with Mollie.

    Args:
        payment_id: Mollie payment ID to sync

    Returns:
        Sync result with updated payment information

    Security:
        Restricted to Accounts Manager, System Manager, and Verenigingen Administrator
        to prevent unauthorized financial sync operations.
    """
    # SECURITY: Restrict financial sync operations to authorized roles
    frappe.only_for(["Accounts Manager", Roles.SYSTEM_MANAGER, Roles.VERENIGINGEN_ADMIN])

    try:
        if not payment_id:
            raise MollieIntegrationError("Payment ID is required")

        payment_service = PaymentService()

        # Get current payment status from Mollie
        payment_status = payment_service.get_payment_status(payment_id)

        # Update local records if payment is completed
        processing_result = None
        if payment_status["is_paid"]:
            processing_result = payment_service.process_payment_completion(payment_id)

        return {
            "status": "success",
            "payment_id": payment_id,
            "payment_status": payment_status,
            "processing_result": processing_result,
            "synced_at": now_datetime(),
        }

    except Exception as e:
        reraise_lock_error_or_job_timeout(e)
        frappe.log_error(f"Error syncing payment status for {payment_id}: {e}", "Mollie Payment Sync")
        raise MollieIntegrationError(f"Failed to sync payment status: {e}")


@frappe.whitelist(methods=["POST"])
@standard_api(operation_type=OperationType.FINANCIAL)
def sync_subscription_status(customer_id: str, subscription_id: str) -> Dict[str, Any]:
    """
    Synchronize subscription status with Mollie.

    Security:
        Restricted to Accounts Manager, System Manager, and Verenigingen Administrator.

    Args:
        customer_id: Mollie customer ID
        subscription_id: Mollie subscription ID

    Returns:
        Sync result with updated subscription information
    """
    # SECURITY: Restrict financial sync operations to authorized roles
    frappe.only_for(["Accounts Manager", Roles.SYSTEM_MANAGER, Roles.VERENIGINGEN_ADMIN])

    try:
        if not customer_id or not subscription_id:
            raise MollieIntegrationError("Customer ID and Subscription ID are required")

        subscription_service = SubscriptionService()

        # Get current subscription status from Mollie
        subscription_status = subscription_service.get_subscription_status(customer_id, subscription_id)

        # Update local records based on status
        local_updates = _update_local_subscription_records(subscription_status)

        result = {
            "status": "success",
            "customer_id": customer_id,
            "subscription_id": subscription_id,
            "subscription_status": subscription_status,
            "local_updates": local_updates,
            "synced_at": now_datetime(),
        }
        if local_updates["errors"]:
            result.update(status="error", message="; ".join(local_updates["errors"]))
        return result

    except Exception as e:
        reraise_lock_error_or_job_timeout(e)
        frappe.log_error(
            f"Error syncing subscription status for {subscription_id}: {e}", "Mollie Subscription Sync"
        )
        raise MollieIntegrationError(f"Failed to sync subscription status: {e}")


@frappe.whitelist(methods=["POST"])
@standard_api(operation_type=OperationType.FINANCIAL)
def sync_customer_payments(customer_id: str, limit: int = 50) -> Dict[str, Any]:
    """
    Synchronize all payments for a customer.

    Args:
        customer_id: Mollie customer ID
        limit: Maximum number of payments to sync

    Returns:
        Sync result with payment information

    Security:
        Restricted to Accounts Manager, System Manager, and Verenigingen Administrator.
    """
    # SECURITY: Restrict financial sync operations to authorized roles
    frappe.only_for(["Accounts Manager", Roles.SYSTEM_MANAGER, Roles.VERENIGINGEN_ADMIN])

    try:
        if not customer_id:
            raise MollieIntegrationError("Customer ID is required")

        client = MollieClient()

        # Get customer payments from Mollie
        payments = client.list_customer_payments(customer_id, limit=limit)

        # Process each payment
        sync_results = []
        for payment in payments:
            try:
                payment_data = {
                    "id": payment.id,
                    "amount": extract_amount_float(payment.amount),
                    "currency": extract_amount_currency(payment.amount),
                    "status": payment.status,
                    "paid_at": payment.paid_at,
                    "method": payment.method,
                    "description": payment.description,
                }

                # Check if we need to process this payment
                if payment.status == "paid":
                    # Check if already processed locally
                    existing_log = frappe.db.exists(
                        "Mollie Audit Log",
                        {
                            "event_type": "payment_completed",
                            # #1277: payment.id is Mollie-supplied and routinely
                            # contains a literal '_' (e.g. "tr_abc123"), a LIKE
                            # wildcard unless escaped -- see #1153.
                            "event_data": (
                                "like",
                                f"%{escape_sql_like_wildcards(payment.id)}%",
                            ),
                        },
                    )

                    if not existing_log:
                        # Process the payment
                        payment_service = PaymentService()
                        processing_result = payment_service.process_payment_completion(payment.id)
                        payment_data["processing_result"] = processing_result

                sync_results.append(payment_data)

            except Exception as e:
                reraise_lock_error_or_job_timeout(e)
                frappe.log_error(
                    f"Error processing payment {payment.id} during sync: {e}", "Customer Payment Sync"
                )
                sync_results.append({"id": payment.id, "error": str(e)})

        synced = [r for r in sync_results if "error" not in r]
        return {
            "status": "success" if len(synced) == len(sync_results) else "error",
            "customer_id": customer_id,
            "payments_synced": len(synced),
            "payments": sync_results,
            "synced_at": now_datetime(),
        }

    except Exception as e:
        reraise_lock_error_or_job_timeout(e)
        frappe.log_error(f"Error syncing customer payments for {customer_id}: {e}", "Mollie Customer Sync")
        raise MollieIntegrationError(f"Failed to sync customer payments: {e}")


@frappe.whitelist(methods=["POST"])
@standard_api(operation_type=OperationType.FINANCIAL)
def sync_member_subscriptions(member_id: str) -> Dict[str, Any]:
    """
    Synchronize subscriptions for a specific member.

    Args:
        member_id: Frappe member document ID

    Returns:
        Sync result with subscription information

    Security:
        Restricted to Accounts Manager, System Manager, and Verenigingen Administrator.
    """
    # SECURITY: Restrict financial sync operations to authorized roles
    frappe.only_for(["Accounts Manager", Roles.SYSTEM_MANAGER, Roles.VERENIGINGEN_ADMIN])

    try:
        if not member_id:
            raise MollieIntegrationError("Member ID is required")

        # Get member record
        member = frappe.get_doc("Member", member_id)

        if not member.mollie_customer_id:
            return {
                "status": "skipped",
                "message": "Member has no Mollie customer ID",
                "member_id": member_id,
            }

        subscription_service = SubscriptionService()

        # Get member's subscriptions
        subscriptions = subscription_service.list_member_subscriptions(member_id)

        # Sync each subscription
        sync_results = []
        for subscription in subscriptions:
            try:
                # Get latest status from Mollie
                status = subscription_service.get_subscription_status(
                    member.mollie_customer_id, subscription["id"]
                )

                # Update local records
                local_updates = _update_member_subscription_status(member, status)

                sync_results.append(
                    {"subscription_id": subscription["id"], "status": status, "local_updates": local_updates}
                )

            except NON_RESUMABLE_DB_ERRORS:
                # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
                raise
            except Exception as e:
                reraise_lock_error_or_job_timeout(e)
                frappe.log_error(
                    f"Error syncing subscription {subscription['id']}: {e}", "Member Subscription Sync"
                )
                sync_results.append({"subscription_id": subscription["id"], "error": str(e)})

        synced = [r for r in sync_results if "error" not in r and r["local_updates"]["updated"]]
        return {
            "status": "success" if len(synced) == len(sync_results) else "error",
            "member_id": member_id,
            "subscriptions_synced": len(synced),
            "subscriptions": sync_results,
            "synced_at": now_datetime(),
        }

    except NON_RESUMABLE_DB_ERRORS:
        # #3002: 1213/1205 are not resumable; keep the type, not MollieIntegrationError
        raise
    except Exception as e:
        reraise_lock_error_or_job_timeout(e)
        frappe.log_error(
            f"Error syncing member subscriptions for {member_id}: {e}", "Member Subscription Sync"
        )
        raise MollieIntegrationError(f"Failed to sync member subscriptions: {e}")


@frappe.whitelist(methods=["POST"])
@critical_api(operation_type=OperationType.ADMIN)
def bulk_sync_recent_payments(hours: int = 24) -> Dict[str, Any]:
    """
    Bulk synchronize recent payments.

    Args:
        hours: Number of hours back to sync (default: 24)

    Returns:
        Bulk sync results

    Security:
        Restricted to System Manager only due to bulk operation scope.
    """
    # SECURITY: Restrict bulk operations to system administrators only
    frappe.only_for([Roles.SYSTEM_MANAGER])

    try:
        # Security check - limit bulk operations to reasonable timeframes
        if hours > 168:  # 1 week
            log_mollie_security_event(
                "bulk_sync_limit_exceeded",
                f"Bulk sync requested for {hours} hours (max: 168)",
                {"requested_hours": hours, "user": frappe.session.user},
                "warning",
            )
            hours = 168

        # Get recent payment IDs from audit logs
        from frappe.utils import add_to_date

        cutoff_time = add_to_date(now_datetime(), hours=-hours)

        recent_payment_logs = frappe.db.sql(
            """
            SELECT DISTINCT
                JSON_UNQUOTE(JSON_EXTRACT(event_data, '$.payment_id')) as payment_id
            FROM `tabMollie Audit Log`
            WHERE event_category = 'payment'
            AND event_type = 'payment_created'
            AND timestamp >= %(cutoff_time)s
            AND JSON_UNQUOTE(JSON_EXTRACT(event_data, '$.payment_id')) IS NOT NULL
        """,
            {"cutoff_time": cutoff_time},
            as_dict=True,
        )

        # Sync each payment
        payment_service = PaymentService()
        sync_results = {"synced": 0, "errors": 0, "skipped": 0, "details": []}

        for log in recent_payment_logs:
            payment_id = log.payment_id
            if not payment_id:
                continue

            try:
                # Check current status
                payment_status = payment_service.get_payment_status(payment_id)

                result = {"payment_id": payment_id, "status": payment_status["status"]}

                # Process if completed and not already processed
                if payment_status["is_paid"]:
                    # Check if already processed
                    completed_log = frappe.db.exists(
                        "Mollie Audit Log",
                        {
                            "event_type": "payment_completed",
                            # #1277: same wildcard hazard as sync_customer_payments above.
                            "event_data": (
                                "like",
                                f"%{escape_sql_like_wildcards(payment_id)}%",
                            ),
                        },
                    )

                    if not completed_log:
                        processing_result = payment_service.process_payment_completion(payment_id)
                        result["processing_result"] = processing_result
                        sync_results["synced"] += 1
                    else:
                        result["already_processed"] = True
                        sync_results["skipped"] += 1
                else:
                    result["not_completed"] = True
                    sync_results["skipped"] += 1

                sync_results["details"].append(result)

            except Exception as e:
                reraise_lock_error_or_job_timeout(e)
                frappe.log_error(f"Error in bulk sync for payment {payment_id}: {e}", "Bulk Payment Sync")
                sync_results["errors"] += 1
                sync_results["details"].append({"payment_id": payment_id, "error": str(e)})

        return {
            "status": "completed",
            "timeframe_hours": hours,
            "results": sync_results,
            "synced_at": now_datetime(),
        }

    except Exception as e:
        reraise_lock_error_or_job_timeout(e)
        frappe.log_error(f"Error in bulk payment sync: {e}", "Bulk Payment Sync")
        raise MollieIntegrationError(f"Failed to perform bulk sync: {e}")


def _update_local_subscription_records(subscription_status: Dict[str, Any]) -> Dict[str, Any]:
    """Update local subscription records based on Mollie status."""
    updates = {"updated_records": 0, "errors": []}

    try:
        subscription_id = subscription_status["id"]
        customer_id = subscription_status["customer_id"]

        # Find member with this subscription
        # mollie_customer_id may hold a comma-separated list (#2675)
        member_names = names_listing_customer_id(
            "Member", customer_id, filters={"mollie_subscription_id": subscription_id}, limit=None
        )

        for member_name in member_names:
            try:
                member = frappe.get_doc("Member", member_name)
                member.subscription_status = subscription_status["status"]
                member.next_payment_date = subscription_status.get("next_payment_date")
                # A save can fail after the row is written: a member reported as failed keeps the old values
                with atomic_status_transition("mollie_subscription_sync"):
                    # Security: Admin sync endpoint protected by frappe.only_for() role check - updates Mollie-sourced subscription data
                    member.save(ignore_permissions=True)
                updates["updated_records"] += 1

            except Exception as e:
                reraise_lock_error_or_job_timeout(e)
                updates["errors"].append(f"Failed to update member {member_name}: {e}")

    except Exception as e:
        reraise_lock_error_or_job_timeout(e)
        updates["errors"].append(f"General error updating records: {e}")

    return updates


def _update_member_subscription_status(member, subscription_status: Dict[str, Any]) -> Dict[str, Any]:
    """Update member subscription status with failure handling."""
    try:
        old_status = member.subscription_status
        new_status = subscription_status["status"]

        member.subscription_status = new_status
        member.next_payment_date = subscription_status.get("next_payment_date")

        # A save can fail after the row is written: a member reported as failed keeps the old values
        with atomic_status_transition("mollie_member_sync"):
            # Security: Called from admin sync endpoints protected by role-based access - updates authoritative Mollie data
            member.save(ignore_permissions=True)

        # Handle status change notifications: after the save, so that a failed one sends no mail (#4860)
        if old_status != new_status:
            _handle_subscription_status_change(member, old_status, new_status, subscription_status)

        return {
            "updated": True,
            "status": new_status,
            "previous_status": old_status,
            "next_payment_date": subscription_status.get("next_payment_date"),
        }

    except NON_RESUMABLE_DB_ERRORS:
        # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        return {"updated": False, "error": str(e)}


def _handle_subscription_status_change(member, old_status, new_status, subscription_status):
    """Handle subscription status changes with appropriate notifications."""
    try:
        frappe.logger().info(f"🔄 Subscription status change for {member.name}: {old_status} → {new_status}")

        # Handle transitions to problematic states
        if new_status in ["canceled", "suspended"] and old_status in ["active", "pending"]:
            frappe.logger().warning(f"⚠️ Subscription {new_status} for member {member.name}")

            # Send notification email if member has email
            if member.email:
                _notify_subscription_status_change(member, old_status, new_status, subscription_status)

            # Log the status change for audit purposes
            frappe.log_error(
                f"Subscription status changed to {new_status} for member {member.name} (was: {old_status})",
                "Subscription Status Change",
            )

        # Handle reactivation
        elif new_status == "active" and old_status in ["canceled", "suspended"]:
            frappe.logger().info(f"✅ Subscription reactivated for member {member.name}")

    except NON_RESUMABLE_DB_ERRORS:
        # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"❌ Error handling subscription status change: {e}")
        # Don't raise - status update is more important than notification


def _notify_subscription_status_change(member, old_status, new_status, subscription_status):
    """Send notification email for subscription status changes."""
    try:
        from verenigingen.services.communication.email_service import (
            get_email_service,
            get_member_mail_language,
        )

        # Determine appropriate template
        template_name = None
        if new_status == "canceled":
            template_name = "subscription_cancelled"
        elif new_status == "suspended":
            template_name = "subscription_suspended"

        if not template_name:
            return

        # Check if template exists
        if not frappe.db.exists("Email Template", template_name):
            frappe.logger().warning(f"⚠️ Email template {template_name} not found")
            return

        # Send notification
        email_service = get_email_service()

        context = {
            "member": member,
            "old_status": old_status,
            "new_status": new_status,
            "subscription_status": subscription_status,
            "subscription_id": subscription_status.get("id"),
            "next_payment_date": subscription_status.get("next_payment_date"),
        }

        # Map template to notification key
        notification_key_map = {
            "subscription_cancelled": "subscription_cancelled",
            "subscription_suspended": "subscription_suspended",
        }
        notification_key = notification_key_map.get(template_name, "subscription_cancelled")

        result = email_service.send_templated_email(
            template_name=template_name,
            recipients=[member.email],
            context=context,
            reference_doctype="Member",
            reference_name=member.name,
            notification_key=notification_key,
            language=get_member_mail_language(member),
        )

        # send_templated_email returns an OperationResult dataclass (which has no
        # dict-style .get); read its .success flag rather than result.get("status"),
        # otherwise this raised AttributeError on every send and logged a spurious
        # error even when the email went out fine (same class as the sibling fix
        # in payment_webhook.py's payment-failure notifier).
        if result.skip_reason:
            # Cooldown / disabled key / opt-out: nothing went out (#2096)
            frappe.logger().info(f"Subscription status notification skipped: {result.skip_reason}")
        elif result.success:
            frappe.logger().info(f"✅ Subscription status notification sent to {member.email}")
        else:
            frappe.logger().warning(f"⚠️ Failed to send status notification: {result.error_message}")

    except NON_RESUMABLE_DB_ERRORS:
        # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        frappe.logger().error(f"❌ Error sending subscription status notification: {e}")
