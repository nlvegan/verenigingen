"""
Contact Request Automation
Handles automated workflows for member contact requests and CRM integration
"""

import frappe
from frappe import _
from frappe.utils import add_days, escape_html, today

from verenigingen.services.communication.email_service import get_email_service
from verenigingen.utils.constants import Roles
from verenigingen.utils.notification_helpers import resolve_admin_recipients
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.security.api_security_framework import OperationType, critical_api, high_security_api
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS


def process_contact_request_automation():
    """
    Scheduled task to process contact request automation
    - Follow-up reminders
    - Escalation for overdue requests
    - Auto-close resolved requests
    """

    try:
        send_follow_up_reminders()
        escalate_overdue_requests()
        auto_close_resolved_requests()
        sync_crm_status_updates()

        frappe.logger().info("Contact request automation completed successfully")

    except NON_RESUMABLE_DB_ERRORS:
        # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        frappe.log_error(f"Error in contact request automation: {str(e)}", "Contact Request Automation")


def send_follow_up_reminders():
    """Send follow-up reminders for pending requests"""

    # Get requests that need follow-up reminders
    overdue_requests = frappe.get_all(
        "Member Contact Request",
        filters={
            "status": ["in", ["Open", "In Progress"]],
            "follow_up_date": ["<=", today()],
            "assigned_to": ["!=", ""],
        },
        fields=["name", "subject", "assigned_to", "member_name", "urgency", "follow_up_date"],
    )

    for request in overdue_requests:
        try:
            # Send reminder email to assigned user
            assigned_user = frappe.get_doc("User", request.assigned_to)
            if assigned_user.enabled and assigned_user.email:
                subject = f"Follow-up Reminder: {request.subject}"
                message = f"""
                <h3>Contact Request Follow-up Reminder</h3>
                <p>This is a reminder that the following contact request needs follow-up:</p>

                <p><strong>Request:</strong> {escape_html(request.subject)}</p>
                <p><strong>Member:</strong> {escape_html(request.member_name)}</p>
                <p><strong>Urgency:</strong> {request.urgency}</p>
                <p><strong>Follow-up Date:</strong> {request.follow_up_date}</p>

                <p><a href="/app/member-contact-request/{request.name}">View Contact Request</a></p>
                """

                email_service = get_email_service()
                result = email_service.send_simple_email(
                    recipients=[assigned_user.email],
                    subject=subject,
                    message=message,
                    reference_doctype="Member Contact Request",
                    reference_name=request.name,
                    notification_key="contact_request_assigned",
                    cooldown_scope=request.name,
                )

                # A skip (cooldown, disabled key, opt-out) or a failure reminded nobody: leave the
                # request due rather than pushing its follow-up date out (#2178)
                if not result.success or result.skip_reason:
                    continue

                # Update follow-up date to avoid duplicate reminders
                frappe.db.set_value(
                    "Member Contact Request", request.name, "follow_up_date", add_days(today(), 2)
                )

                frappe.logger().info(f"Sent follow-up reminder for contact request {request.name}")

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            frappe.log_error(
                f"Error sending follow-up reminder for {request.name}: {str(e)}", "Follow-up Reminder Error"
            )


def escalate_overdue_requests():
    """Escalate contact requests that are significantly overdue"""

    # Define escalation thresholds based on urgency
    urgency_thresholds = {
        "Urgent": 1,  # Escalate after 1 day
        "High": 3,  # Escalate after 3 days
        "Normal": 7,  # Escalate after 1 week
        "Low": 14,  # Escalate after 2 weeks
    }

    for urgency, threshold_days in urgency_thresholds.items():
        cutoff_date = add_days(today(), -threshold_days)

        overdue_requests = frappe.get_all(
            "Member Contact Request",
            filters={
                "status": ["in", ["Open", "In Progress"]],
                "urgency": urgency,
                "request_date": ["<=", cutoff_date],
            },
            fields=["name", "subject", "member_name", "assigned_to", "request_date", "urgency"],
        )

        for request in overdue_requests:
            try:
                escalate_contact_request(request, threshold_days)
            except Exception as e:
                frappe.log_error(
                    f"Error escalating contact request {request.name}: {str(e)}", "Escalation Error"
                )


def escalate_contact_request(request, overdue_days):
    """Escalate a specific contact request"""

    # Get managers to escalate to
    # The key's own recipients first, then enabled Verenigingen Administrators; never Administrator (#2095).
    manager_emails = resolve_admin_recipients(
        notification_key="contact_request_escalated",
        default_roles=[Roles.VERENIGINGEN_ADMIN],
        exclude_users=("Administrator",),
        key_first=True,
    )

    if manager_emails:
        subject = f"ESCALATION: Overdue Contact Request - {request.subject}"
        message = f"""
        <h3 style="color: #dc3545;">Contact Request Escalation</h3>
        <p>The following contact request is overdue and requires immediate attention:</p>

        <p><strong>Request:</strong> {escape_html(request.subject)}</p>
        <p><strong>Member:</strong> {escape_html(request.member_name)}</p>
        <p><strong>Urgency:</strong> {request.urgency}</p>
        <p><strong>Submitted:</strong> {request.request_date}</p>
        <p><strong>Days Overdue:</strong> {overdue_days}</p>
        <p><strong>Currently Assigned:</strong> {request.assigned_to or "Unassigned"}</p>

        <p style="color: #dc3545;"><strong>Action Required:</strong> Please review and assign appropriate resources to resolve this request.</p>

        <p><a href="/app/member-contact-request/{request.name}">View Contact Request</a></p>
        """

        email_service = get_email_service()
        result = email_service.send_simple_email(
            recipients=manager_emails,
            subject=subject,
            message=message,
            reference_doctype="Member Contact Request",
            reference_name=request.name,
            notification_key="contact_request_escalated",
            # Per request: another overdue request within the hour must still be escalated (#2310).
            cooldown_scope=request.name,
        )

        # The note claims the managers were notified, so only a real send may write it (#2178)
        if not result.success or result.skip_reason:
            return

        # Add escalation note to the request
        doc = frappe.get_doc("Member Contact Request", request.name)
        current_notes = doc.notes or ""
        escalation_note = (
            f"\n[{today()}] ESCALATED: Request overdue by {overdue_days} days. Managers notified."
        )
        doc.notes = current_notes + escalation_note

        from verenigingen.utils.secure_operations import secure_document_operation

        escalation_result = secure_document_operation(
            operation="save",
            doc=doc,
            justification=f"Add escalation note to overdue contact request {request.name} ({overdue_days} days overdue)",
            required_permissions=["Member Contact Request:write"],
        )
        if not escalation_result.success:
            frappe.log_error(
                f"Failed to escalate contact request {request.name}: {'; '.join(escalation_result.errors)}",
                "Contact Request Escalation Error",
            )

        frappe.logger().info(f"Escalated contact request {request.name} after {overdue_days} days")


def auto_close_resolved_requests():
    """Automatically close resolved requests after a grace period"""

    grace_period_days = 7  # Wait 7 days before auto-closing resolved requests
    cutoff_date = add_days(today(), -grace_period_days)

    resolved_requests = frappe.get_all(
        "Member Contact Request",
        filters={
            "status": "Resolved",
            "closed_date": ["is", "not set"],
            "response_date": ["<=", cutoff_date],
        },
        fields=["name", "subject", "member", "member_name"],
    )

    for request in resolved_requests:
        try:
            # Update status to closed
            doc = frappe.get_doc("Member Contact Request", request.name)
            doc.status = "Closed"
            doc.closed_date = today()

            # Add auto-close note
            current_notes = doc.notes or ""
            auto_close_note = f"\n[{today()}] AUTO-CLOSED: Request automatically closed after {grace_period_days} day grace period."
            doc.notes = current_notes + auto_close_note

            from verenigingen.utils.secure_operations import secure_document_operation

            close_result = secure_document_operation(
                operation="save",
                doc=doc,
                justification=f"Auto-close resolved contact request {request.name} after {grace_period_days} day grace period",
                required_permissions=["Member Contact Request:write"],
            )
            if not close_result.success:
                frappe.log_error(
                    f"Failed to auto-close contact request {request.name}: {'; '.join(close_result.errors)}",
                    "Contact Request Auto-Close Error",
                )
                continue  # Skip to next request if this one fails

            # Notify member that their request has been closed
            member_doc = frappe.get_doc("Member", request.member)
            if member_doc.email:
                subject = f"Contact Request Closed: {request.subject}"
                message = f"""
                <h3>Contact Request Closed</h3>
                <p>Dear {escape_html(request.member_name)},</p>

                <p>Your contact request "{escape_html(request.subject)}" has been marked as closed.</p>

                <p>If you need further assistance with this matter, please feel free to submit a new contact request through the member portal.</p>

                <p>Thank you for being a valued member!</p>

                <p><a href="/contact_request">Submit New Contact Request</a></p>
                """

                email_service = get_email_service()
                email_service.send_simple_email(
                    recipients=[member_doc.email],
                    subject=subject,
                    message=message,
                    reference_doctype="Member Contact Request",
                    reference_name=request.name,
                    notification_key="contact_request_response_sent",
                )

            frappe.logger().info(f"Auto-closed contact request {request.name}")

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            frappe.log_error(
                f"Error auto-closing contact request {request.name}: {str(e)}", "Auto-close Error"
            )


def sync_crm_status_updates():
    """Sync status updates between Contact Requests and CRM Leads"""

    # Get contact requests with linked CRM leads
    linked_requests = frappe.get_all(
        "Member Contact Request", filters={"crm_lead": ["!=", ""]}, fields=["name", "status", "crm_lead"]
    )

    for request in linked_requests:
        try:
            if frappe.db.exists("Lead", request.crm_lead):
                lead_doc = frappe.get_doc("Lead", request.crm_lead)

                # Sync status from contact request to lead
                lead_status_map = {
                    "Open": "Open",
                    "In Progress": "Open",
                    "Waiting for Response": "Replied",
                    "Resolved": "Converted",
                    "Closed": "Do Not Contact",
                }

                new_lead_status = lead_status_map.get(request.status, "Open")

                if lead_doc.status != new_lead_status:
                    lead_doc.status = new_lead_status
                    from verenigingen.utils.secure_operations import secure_document_operation

                    crm_result = secure_document_operation(
                        operation="save",
                        doc=lead_doc,
                        justification=f"Sync CRM Lead {request.crm_lead} status to {new_lead_status} based on contact request {request.name}",
                        required_permissions=["Lead:write"],
                    )
                    if not crm_result.success:
                        frappe.log_error(
                            f"Failed to sync CRM Lead status for {request.crm_lead}: {'; '.join(crm_result.errors)}",
                            "CRM Sync Error",
                        )
                        continue

                    frappe.logger().info(
                        f"Synced status for CRM Lead {request.crm_lead} to {new_lead_status}"
                    )

        except Exception as e:
            frappe.log_error(
                f"Error syncing CRM status for contact request {request.name}: {str(e)}", "CRM Sync Error"
            )


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def create_opportunity_from_contact_request(contact_request_name: str):
    """Create a CRM Opportunity from a contact request"""

    try:
        contact_request = frappe.get_doc("Member Contact Request", contact_request_name)

        if not contact_request.crm_lead:
            frappe.throw(_("No CRM Lead linked to this contact request"))

        lead_doc = frappe.get_doc("Lead", contact_request.crm_lead)

        # Check if opportunity already exists
        if contact_request.crm_opportunity:
            frappe.throw(_("Opportunity already exists for this contact request"))

        # Create opportunity
        opportunity_data = {
            "doctype": "Opportunity",
            "opportunity_from": "Lead",
            "party_name": lead_doc.name,
            "customer_name": lead_doc.lead_name,
            "contact_email": lead_doc.email_id,
            "contact_mobile": lead_doc.phone,
            # Use .get() so a Lead schema without a `source` field (e.g. when the
            # CRM `source` field is not installed) does not raise AttributeError
            # and abort opportunity creation.
            "source": lead_doc.get("source"),
            "opportunity_type": "Sales",
            "title": f"Follow-up: {contact_request.subject}",
            "with_items": 0,
            "custom_member_contact_request": contact_request.name,
            "custom_member_id": contact_request.member,
        }

        opportunity_doc = frappe.get_doc(opportunity_data)
        # Create the opportunity with proper security validation
        opp_result = secure_document_operation(
            operation="insert",
            doc=opportunity_doc,
            justification=f"Create CRM opportunity from contact request {contact_request_name}",
            required_permissions=["Opportunity:create"],
        )
        if not opp_result.success:
            error_details = "; ".join(opp_result.errors)
            frappe.throw(
                _("Failed to create CRM opportunity from contact request {0}: {1}").format(
                    contact_request_name, error_details
                )
            )

        # Link back to contact request
        contact_request.crm_opportunity = opportunity_doc.name
        link_result = secure_document_operation(
            operation="save",
            doc=contact_request,
            justification=f"Link CRM opportunity {opportunity_doc.name} to contact request {contact_request_name}",
            required_permissions=["Member Contact Request:write"],
        )
        if not link_result.success:
            error_details = "; ".join(link_result.errors)
            frappe.throw(
                _("Failed to link opportunity {0} to contact request {1}: {2}").format(
                    opportunity_doc.name, contact_request_name, error_details
                )
            )

        return {
            "success": True,
            "message": _("Opportunity created successfully"),
            "opportunity": opportunity_doc.name,
        }

    except Exception as e:
        frappe.log_error(
            f"Error creating opportunity from contact request {contact_request_name}: {str(e)}",
            "Opportunity Creation Error",
        )
        frappe.throw(_("Failed to create opportunity: {0}").format(str(e)))


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def get_contact_request_analytics():
    """Get analytics data for contact requests"""

    try:
        # Get request counts by status
        status_counts = frappe.db.sql(
            """
            SELECT status, COUNT(*) as count
            FROM `tabMember Contact Request`
            GROUP BY status
        """,
            as_dict=True,
        )

        # Get request counts by type
        type_counts = frappe.db.sql(
            """
            SELECT request_type, COUNT(*) as count
            FROM `tabMember Contact Request`
            GROUP BY request_type
            ORDER BY count DESC
        """,
            as_dict=True,
        )

        # Get average response time
        avg_response_time = frappe.db.sql(
            """
            SELECT AVG(DATEDIFF(response_date, request_date)) as avg_days
            FROM `tabMember Contact Request`
            WHERE response_date IS NOT NULL
        """,
            as_dict=True,
        )

        # Get monthly request volume
        monthly_volume = frappe.db.sql(
            """
            SELECT
                YEAR(request_date) as year,
                MONTH(request_date) as month,
                COUNT(*) as count
            FROM `tabMember Contact Request`
            WHERE request_date >= DATE_SUB(CURDATE(), INTERVAL 12 MONTH)
            GROUP BY YEAR(request_date), MONTH(request_date)
            ORDER BY year, month
        """,
            as_dict=True,
        )

        return {
            "status_distribution": status_counts,
            "request_types": type_counts,
            "avg_response_time_days": (
                avg_response_time[0].avg_days if avg_response_time and avg_response_time[0].avg_days else 0
            ),
            "monthly_volume": monthly_volume,
        }

    except Exception as e:
        frappe.log_error(f"Error getting contact request analytics: {str(e)}", "Analytics Error")
        return {}
