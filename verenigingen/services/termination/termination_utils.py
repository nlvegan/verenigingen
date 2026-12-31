import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    high_security_api,
    standard_api,
)
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS

# Stable names of the two PROBLEMS the daily termination_overdue alerts report. Each alert lists a
# changing set of requests, so no one document identifies it; these make a recurrence one Staff Alert
# Event (one row per problem) instead of a new Open row every day (#1979).
OVERDUE_ALERT_REFERENCE = "overdue-pending-requests"
COMPLIANCE_ALERT_REFERENCE = "compliance-audit"

# ===== Your existing functions from paste.txt go here =====


def has_died(member_name) -> bool:
    """Deceased, or about to be: an approved death request ends things before it sets the status (#5051)."""
    return frappe.db.get_value("Member", member_name, "status") == "Deceased" or bool(
        frappe.db.exists(
            "Membership Termination Request",
            {
                "member": member_name,
                "termination_type": "Deceased",
                "status": ["in", ["Approved", "Executed"]],
            },
        )
    )


def get_latest_executed_termination_type(member_name):
    """Type of the member's most recently executed termination, or None if there is none.

    The one place that decides "how did this member's last membership end": the Quit
    reapplication gate and the dues-schedule reuse at approval both read it, so a stale
    earlier request (a Voluntary one before a later Disciplinary one) cannot make them disagree.
    """
    return frappe.db.get_value(
        "Membership Termination Request",
        {"member": member_name, "status": "Executed"},
        "termination_type",
        order_by="execution_date desc, creation desc",
    )


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def validate_termination_readiness(member_name: str):
    """
    Validate if a member is ready for termination and return impact assessment
    """
    try:
        member = frappe.get_doc("Member", member_name)

        readiness = {
            "ready": True,
            "warnings": [],
            "blockers": [],
            "cancellable_invoice_starts": [],  # not in "impact": its values are counts that are added up
            "impact": {
                "active_memberships": 0,
                "sepa_mandates": 0,
                "board_positions": 0,
                "outstanding_invoices": 0,
                "cancellable_invoices": 0,
                "active_subscriptions": 0,
                "volunteer_records": 0,
                "pending_volunteer_expenses": 0,
                "employee_records": 0,
                "user_account": False,
            },
        }

        # Check active memberships
        active_memberships = frappe.db.count(
            "Membership", {"member": member_name, "status": ["in", ["Active", "Pending"]], "docstatus": 1}
        )
        readiness["impact"]["active_memberships"] = active_memberships

        if active_memberships > 1:
            readiness["warnings"].append(f"Member has {active_memberships} active memberships")

        # Check SEPA mandates
        active_mandates = frappe.db.count(
            "SEPA Mandate", {"member": member_name, "status": "Active", "is_active": 1}
        )
        readiness["impact"]["sepa_mandates"] = active_mandates

        # Check Mollie mandates
        mollie_mandate_id = frappe.db.get_value("Member", member_name, "mollie_mandate_id")
        readiness["impact"]["mollie_mandates"] = 1 if mollie_mandate_id else 0
        readiness["impact"]["mollie_subscriptions"] = int(
            bool(member.mollie_subscription_id)
            and member.subscription_status not in ("canceled", "completed")
        )

        # Check board positions - look for both volunteer-linked and direct member-linked positions
        board_positions = 0

        # Method 1: Check via volunteer records
        volunteer_records = frappe.get_all("Volunteer", filters={"member": member_name}, fields=["name"])
        for volunteer in volunteer_records:
            board_positions += frappe.db.count(
                "Chapter Board Member", {"volunteer": volunteer.name, "is_active": 1}
            )

        # Method 2: Check for volunteer-based board positions
        try:
            # Get volunteer linked to this member
            volunteer_name = frappe.db.get_value("Volunteer", {"member": member_name}, "name")
            if volunteer_name:
                direct_board_positions = frappe.db.count(
                    "Chapter Board Member", {"volunteer": volunteer_name, "is_active": 1}
                )
                board_positions += direct_board_positions
        except NON_RESUMABLE_DB_ERRORS:
            raise
        except Exception:
            # If queries fail, that's OK - continue with 0
            pass

        readiness["impact"]["board_positions"] = board_positions

        if board_positions > 0:
            readiness["warnings"].append(f"Member holds {board_positions} board position(s)")

        # Check outstanding invoices and subscriptions
        if member.customer:
            outstanding_invoices = frappe.db.count(
                "Sales Invoice",
                {
                    "customer": member.customer,
                    "docstatus": 1,
                    "status": ["in", ["Unpaid", "Overdue", "Partially Paid"]],
                },
            )
            readiness["impact"]["outstanding_invoices"] = outstanding_invoices

            # What the cancel would actually do (#4648): the same rule, not a second copy of it
            from verenigingen.services.termination.termination_integration import plan_invoice_cancellation

            plan = plan_invoice_cancellation(member.customer, member.name)
            readiness["impact"]["cancellable_invoices"] = len(plan["cancel"])
            # Those that start after the date staff choose are cancelled without a tick too (#5046)
            readiness["cancellable_invoice_starts"] = [
                str(start)
                for start in frappe.get_all(
                    "Sales Invoice",
                    filters={"name": ["in", plan["cancel"]], "custom_coverage_start_date": ["is", "set"]},
                    pluck="custom_coverage_start_date",
                )
            ]

            active_dues_schedules = frappe.db.count(
                "Membership Dues Schedule",
                {
                    "member": member.name,
                    "status": ["in", ["Active", "Past Due"]],
                },
            )
            readiness["impact"]["active_dues_schedules"] = active_dues_schedules

            if outstanding_invoices > 5:
                readiness["warnings"].append(f"Member has {outstanding_invoices} outstanding invoices")

        # Check for existing termination requests
        existing_requests = frappe.db.count(
            "Membership Termination Request",
            {"member": member_name, "status": ["in", ["Draft", "Pending", "Approved"]]},
        )

        if existing_requests > 0:
            readiness["ready"] = False
            readiness["blockers"].append("Member already has pending termination request(s)")

        # Check volunteer records
        volunteer_records = frappe.db.count(
            "Volunteer",
            # New/Onboarding count too: full activation creates an Onboarding volunteer (#1612)
            # that holds the Volunteer profile, and termination ends every volunteer record.
            {"member": member_name, "status": ["in", ["New", "Onboarding", "Active", "On Leave"]]},
        )
        readiness["impact"]["volunteer_records"] = volunteer_records

        if volunteer_records > 0:
            readiness["warnings"].append(f"Member has {volunteer_records} active volunteer record(s)")

            # Note: Volunteer Expense DocType was archived - expenses now use native Expense Claim
            # Check pending native expense claims instead
            pending_expenses = frappe.db.sql(
                """
                SELECT COUNT(*)
                FROM `tabExpense Claim` ec
                INNER JOIN `tabEmployee` e ON ec.employee = e.name
                INNER JOIN `tabVolunteer` v ON v.employee_id = e.name
                WHERE v.member = %s
                AND ec.docstatus = 0
                AND ec.status IN ('Draft', 'Unpaid')
            """,
                (member_name,),
            )[0][0]

            readiness["impact"]["pending_volunteer_expenses"] = pending_expenses
            if pending_expenses > 0:
                readiness["warnings"].append(f"Member has {pending_expenses} pending expense claim(s)")

        # Check employee records and user account
        user_email = frappe.db.get_value("Member", member_name, "user")
        employee_records = 0

        if user_email:
            readiness["impact"]["user_account"] = True

            # Method 1: Check via user_id linkage (existing logic)
            employee_records = frappe.db.count(
                "Employee", {"user_id": user_email, "status": ["in", ["Active", "On Leave"]]}
            )

            # If no results with user_id, try alternative field names
            if employee_records == 0:
                # Try with email field (some ERPNext versions use this)
                employee_records += frappe.db.count(
                    "Employee", {"personal_email": user_email, "status": ["in", ["Active", "On Leave"]]}
                )

                # Try with company_email field
                if employee_records == 0:
                    employee_records += frappe.db.count(
                        "Employee", {"company_email": user_email, "status": ["in", ["Active", "On Leave"]]}
                    )

        # Method 2: Check direct employee link from Member doctype
        # This handles cases where member.employee is set but member.user is not,
        # or where the employee record doesn't have the correct user_id
        direct_employee_link = frappe.db.get_value("Member", member_name, "employee")
        if direct_employee_link and frappe.db.exists("Employee", direct_employee_link):
            # Check if this employee is active
            employee_status = frappe.db.get_value("Employee", direct_employee_link, "status")
            if employee_status in ["Active", "On Leave"]:
                # Avoid double counting - check if this employee is already counted
                employee_user_id = frappe.db.get_value("Employee", direct_employee_link, "user_id")
                if not user_email or employee_user_id != user_email:
                    # Either no user email or different employee, add to count
                    employee_records += 1

        readiness["impact"]["employee_records"] = employee_records

        if employee_records > 0:
            readiness["warnings"].append(f"Member has {employee_records} active employee record(s)")

        return readiness

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        return {"ready": False, "error": str(e)}


@frappe.whitelist()
@high_security_api(operation_type=OperationType.MEMBER_DATA)
def get_termination_impact_summary(member_name: str):
    """
    Get a summary of what will be affected by member termination
    """
    try:
        readiness = validate_termination_readiness(member_name)
        impact = readiness.get("impact", {})

        summary = {
            "member_name": frappe.db.get_value("Member", member_name, "full_name"),
            "total_items_affected": sum(impact.values()),
            "categories": [],
        }

        if impact.get("active_memberships", 0) > 0:
            summary["categories"].append(
                {
                    "category": "Memberships",
                    "count": impact["active_memberships"],
                    "action": "Will be cancelled",
                }
            )

        if impact.get("sepa_mandates", 0) > 0:
            summary["categories"].append(
                {"category": "SEPA Mandates", "count": impact["sepa_mandates"], "action": "Will be cancelled"}
            )

        if impact.get("board_positions", 0) > 0:
            summary["categories"].append(
                {"category": "Board Positions", "count": impact["board_positions"], "action": "Will be ended"}
            )

        if impact.get("outstanding_invoices", 0) > 0:
            summary["categories"].append(
                {
                    "category": "Outstanding Invoices",
                    "count": impact["outstanding_invoices"],
                    "action": "Will be annotated",
                }
            )

        if impact.get("active_subscriptions", 0) > 0:
            summary["categories"].append(
                {
                    "category": "Active Subscriptions",
                    "count": impact["active_subscriptions"],
                    "action": "Will be cancelled",
                }
            )

        summary["warnings"] = readiness.get("warnings", [])
        summary["blockers"] = readiness.get("blockers", [])
        summary["ready_for_termination"] = readiness.get("ready", False)

        return summary

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        return {"error": str(e)}


# ===== Optional Scheduler Functions =====
# Add these if you want automated processing


def process_overdue_termination_requests():
    """
    OPTIONAL: Scheduled task to process overdue termination requests
    Called daily by scheduler if enabled in hooks.py
    """
    try:
        # Find requests that have been pending approval for more than 7 days
        overdue_requests = frappe.get_all(
            "Membership Termination Request",
            filters={"status": "Pending", "request_date": ["<", add_days(today(), -7)]},
            fields=["name", "member_name", "requested_by", "request_date", "termination_type"],
        )

        if overdue_requests:
            from frappe.utils import escape_html

            from verenigingen.utils.notification_helpers import notify_administrators

            frappe.logger().warning(f"Found {len(overdue_requests)} overdue termination requests")

            # Create notification content
            notification_content = """
            <h3>Overdue Termination Requests</h3>
            <p>The following termination requests have been pending for more than 7 days:</p>
            <table border="1" style="border-collapse: collapse;">
                <tr>
                    <th>Request ID</th>
                    <th>Member</th>
                    <th>Type</th>
                    <th>Request Date</th>
                    <th>Days Overdue</th>
                </tr>
            """

            for request in overdue_requests:
                days_overdue = (getdate(today()) - getdate(request.request_date)).days
                # Escape user-controlled data to prevent XSS
                notification_content += f"""
                <tr>
                    <td>{escape_html(request.name or "")}</td>
                    <td>{escape_html(request.member_name or "")}</td>
                    <td>{escape_html(request.termination_type or "")}</td>
                    <td>{request.request_date}</td>
                    <td>{days_overdue}</td>
                </tr>
                """

            notification_content += "</table>"

            # Send in-app notification to administrators
            result = notify_administrators(
                subject=f"Overdue Termination Requests - {len(overdue_requests)} items",
                message=notification_content,
                setting_field="termination_notification_emails",
                default_roles=list(Roles.ADMIN_PAIR),
                notification_type="Alert",
                document_type="Membership Termination Request",
                notification_key="termination_overdue",
                category="Admin",
                staff_alert=True,
                event_reference=OVERDUE_ALERT_REFERENCE,
            )

            if result.get("success"):
                frappe.logger().info(
                    f"Sent overdue termination notification to {result.get('notifications_created', 0)} administrators"
                )

        return {"processed": len(overdue_requests)}

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(
            f"Error processing overdue termination requests: {str(e)}", "Termination Scheduler Error"
        )
        return {"error": str(e)}


def generate_weekly_termination_report():
    """
    OPTIONAL: Generate weekly termination report
    Called weekly by scheduler if enabled in hooks.py
    """
    try:
        # Get termination requests from the last week
        week_ago = add_days(today(), -7)

        weekly_requests = frappe.get_all(
            "Membership Termination Request",
            filters={"request_date": [">=", week_ago]},
            fields=["name", "member_name", "termination_type", "status", "request_date", "execution_date"],
        )

        if not weekly_requests:
            frappe.logger().info("No termination requests in the past week")
            return {"message": "No requests to report"}

        # Categorize requests
        report_data = {
            "total_requests": len(weekly_requests),
            "by_status": {},
            "by_type": {},
            "executed_count": 0,
            "pending_count": 0,
        }

        for request in weekly_requests:
            # Count by status
            status = request.status
            report_data["by_status"][status] = report_data["by_status"].get(status, 0) + 1

            # Count by type
            req_type = request.termination_type
            report_data["by_type"][req_type] = report_data["by_type"].get(req_type, 0) + 1

            # Count executed vs pending
            if status == "Executed":
                report_data["executed_count"] += 1
            elif status in ["Draft", "Pending", "Approved"]:
                report_data["pending_count"] += 1

        # Send report to administrators
        # Its own key, whose seeded roles are Verenigingen Administrator: the report's old audience,
        # reached by role as well as by profile. Never the Administrator user (#2240).
        from verenigingen.utils.notification_helpers import resolve_admin_recipients

        admin_emails = resolve_admin_recipients(
            notification_key="termination_weekly_report",
            default_roles=[Roles.VERENIGINGEN_ADMIN],
            exclude_users=("Administrator",),
            key_first=True,
        )

        if admin_emails:
            # Create report content
            report_content = f"""
            <h3>Weekly Termination Report</h3>
            <p>Period: {week_ago} to {today()}</p>

            <h4>Summary</h4>
            <ul>
                <li>Total Requests: {report_data['total_requests']}</li>
                <li>Executed: {report_data['executed_count']}</li>
                <li>Pending: {report_data['pending_count']}</li>
            </ul>

            <h4>By Status</h4>
            <ul>
            """

            for status, count in report_data["by_status"].items():
                report_content += f"<li>{status}: {count}</li>"

            report_content += """
            </ul>

            <h4>By Type</h4>
            <ul>
            """

            for req_type, count in report_data["by_type"].items():
                report_content += f"<li>{req_type}: {count}</li>"

            report_content += "</ul>"

            # Send email using unified EmailService
            from verenigingen.services.communication.email_service import get_email_service

            email_service = get_email_service()
            email_service.send_simple_email(
                recipients=admin_emails,
                subject=f"Weekly Termination Report - {report_data['total_requests']} requests",
                message=report_content,
                notification_key="termination_weekly_report",
            )

            frappe.logger().info(f"Sent weekly termination report to {len(admin_emails)} administrators")

        return report_data

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(f"Error generating weekly termination report: {str(e)}", "Termination Report Error")
        return {"error": str(e)}


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_termination_statistics():
    """
    Get overall termination statistics for dashboard
    """
    try:
        stats = {
            "total_requests": frappe.db.count("Membership Termination Request"),
            "pending_requests": frappe.db.count("Membership Termination Request", {"status": "Pending"}),
            "executed_requests": frappe.db.count("Membership Termination Request", {"status": "Executed"}),
            "this_month": frappe.db.count(
                # today() returns a string, so .replace(day=1) would be str.replace
                # (wrong args). Use getdate() to get a date before replacing the day.
                "Membership Termination Request",
                {"request_date": [">=", getdate(today()).replace(day=1)]},
            ),
        }

        # Get breakdown by type
        type_breakdown = frappe.db.sql(
            """
            SELECT termination_type, COUNT(*) as count
            FROM `tabMembership Termination Request`
            GROUP BY termination_type
        """,
            as_dict=True,
        )

        stats["by_type"] = {row.termination_type: row.count for row in type_breakdown}

        return stats

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        return {"error": str(e)}


def get_quit_members_without_executed_termination():
    """Names of Members with status Quit and no Executed Membership Termination Request.

    The termination service sets Quit and the Executed request together, so this state
    comes from a hand edit of Member.status or the CSV import ('opgezegd' rows), never
    from the service (#1777). Members created by an import (`import_source` set: the
    importers write Quit for historical ex-members without any request) are excluded.
    """
    return frappe.db.sql_list(
        """
        SELECT m.name
        FROM `tabMember` m
        WHERE m.status = 'Quit'
        AND IFNULL(m.import_source, '') = ''
        AND NOT EXISTS (
            SELECT 1 FROM `tabMembership Termination Request` mtr
            WHERE mtr.member = m.name AND mtr.status = 'Executed'
        )
        ORDER BY m.name
        """
    )


QUIT_FINDING_LIST_CAP = 50


def _report_quit_members_without_termination(audit_results):
    """Add the Quit-without-termination finding to the audit and put it in front of an operator.

    The Error Log row is the operator channel; the alert email fires from the caller.
    Runs in its own try so a failure here cannot skip the orphaned/stale alerts.
    """
    try:
        names = get_quit_members_without_executed_termination()
        audit_results["quit_without_termination"] = len(names)
        for name in names:
            audit_results["data_integrity_issues"].append(
                f"Member {name} has status Quit but no Executed termination request"
            )
        if names:
            shown = names[:QUIT_FINDING_LIST_CAP]
            frappe.log_error(
                title="Quit Member Without Executed Termination",
                message=(
                    f"{len(names)} Member(s) with status Quit and no Executed Membership "
                    f"Termination Request (showing {len(shown)}):\n" + "\n".join(shown)
                ),
            )
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(
            title="Quit Member Integrity Check Error",
            message=f"Quit-without-termination check failed: {e}\n{frappe.get_traceback()}",
        )


def audit_termination_compliance():
    """
    Daily audit of termination compliance and data integrity
    """
    try:
        audit_results = {
            "orphaned_records": 0,
            "stale_requests": 0,
            "quit_without_termination": 0,
            "compliance_issues": [],
            "data_integrity_issues": [],
        }

        # Check for orphaned termination requests (member doesn't exist).
        # Join on the `member` Link field, NOT `member_name`: member_name is a
        # Data field fetched from member.full_name (a person's name), so joining
        # it against Member.name (the ID) flags every request as orphaned.
        orphaned_requests = frappe.db.sql(
            """
            SELECT mtr.name, mtr.member, mtr.member_name
            FROM `tabMembership Termination Request` mtr
            LEFT JOIN `tabMember` m ON mtr.member = m.name
            WHERE m.name IS NULL
        """,
            as_dict=True,
        )

        audit_results["orphaned_records"] = len(orphaned_requests)

        if orphaned_requests:
            for request in orphaned_requests:
                audit_results["data_integrity_issues"].append(
                    f"Termination request {request.name} references non-existent member {request.member}"
                )

        # Check for stale requests (approved but not executed after 30 days)
        stale_requests = frappe.db.sql(
            """
            SELECT name, member_name, request_date, status
            FROM `tabMembership Termination Request`
            WHERE status = 'Approved'
            AND request_date < %s
        """,
            [add_days(today(), -30)],
            as_dict=True,
        )

        audit_results["stale_requests"] = len(stale_requests)

        if stale_requests:
            for request in stale_requests:
                audit_results["compliance_issues"].append(
                    f"Request {request.name} has been approved but not executed for over 30 days"
                )

        # Check for members with multiple active termination requests.
        # Group by the `member` Link field (the stable ID), not member_name
        # (a non-unique display name fetched from full_name).
        duplicate_requests = frappe.db.sql(
            """
            SELECT member, COUNT(*) as count
            FROM `tabMembership Termination Request`
            WHERE status IN ('Draft', 'Pending', 'Approved')
            GROUP BY member
            HAVING COUNT(*) > 1
        """,
            as_dict=True,
        )

        if duplicate_requests:
            for dup in duplicate_requests:
                audit_results["compliance_issues"].append(
                    f"Member {dup.member} has {dup.count} active termination requests"
                )

        _report_quit_members_without_termination(audit_results)

        # Log significant issues
        total_issues = len(audit_results["compliance_issues"]) + len(audit_results["data_integrity_issues"])

        if total_issues > 0:
            frappe.logger().warning(f"Termination compliance audit found {total_issues} issues")

            # If critical issues, notify administrators
            if (
                audit_results["orphaned_records"] > 0
                or audit_results["stale_requests"] > 5
                or audit_results["quit_without_termination"] > 0
            ):
                from frappe.utils import escape_html

                from verenigingen.utils.notification_helpers import notify_administrators

                notification_content = f"""
                <h3>Termination Compliance Alert</h3>
                <p>The daily audit has identified compliance issues that require attention:</p>

                <h4>Summary</h4>
                <ul>
                    <li>Orphaned Records: {audit_results['orphaned_records']}</li>
                    <li>Stale Requests: {audit_results['stale_requests']}</li>
                    <li>Quit Without Executed Termination: {audit_results['quit_without_termination']}</li>
                    <li>Total Issues: {total_issues}</li>
                </ul>
                """

                if audit_results["compliance_issues"]:
                    notification_content += "<h4>Compliance Issues</h4><ul>"
                    for issue in audit_results["compliance_issues"][:10]:  # Limit to first 10
                        notification_content += f"<li>{escape_html(str(issue))}</li>"
                    notification_content += "</ul>"

                if audit_results["data_integrity_issues"]:
                    notification_content += "<h4>Data Integrity Issues</h4><ul>"
                    for issue in audit_results["data_integrity_issues"][:10]:  # Limit to first 10
                        notification_content += f"<li>{escape_html(str(issue))}</li>"
                    notification_content += "</ul>"

                notify_administrators(
                    subject="Termination Compliance Issues Detected",
                    message=notification_content,
                    setting_field="termination_notification_emails",
                    default_roles=list(Roles.ADMIN_PAIR),
                    notification_type="Alert",
                    document_type="Membership Termination Request",
                    notification_key="termination_overdue",
                    category="Admin",
                    staff_alert=True,
                    event_reference=COMPLIANCE_ALERT_REFERENCE,
                )
        else:
            frappe.logger().info("Termination compliance audit completed - no issues found")

        return audit_results

    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        frappe.log_error(
            f"Error in termination compliance audit: {str(e)}", "Termination Compliance Audit Error"
        )
        return {"error": str(e)}
