import frappe
from frappe import _
from frappe.utils import add_days, getdate, today
from frappe.utils.background_jobs import enqueue

from verenigingen.services.billing.billing_period_calculator import NO_DUES_SCHEDULE_TYPES_SQL
from verenigingen.utils.constants import Roles
from verenigingen.utils.notification_helpers import resolve_admin_recipients
from verenigingen.utils.security.api_security_framework import OperationType, critical_api
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS, atomic_status_transition
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout
from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config


def setup_membership_scheduler_events():
    """Set up the scheduler events for membership automation"""
    return {
        "daily": [
            "verenigingen.verenigingen.doctype.membership.scheduler.process_expired_memberships",
            "verenigingen.verenigingen.doctype.membership.scheduler.send_renewal_reminders",
            # Note: Auto-renewal removed - renewal is handled by the billing/dues schedule system
        ]
    }


def notify_about_orphaned_records():
    """Send email notifications about orphaned memberships and dues schedules"""
    try:
        # TODO: The orphaned_dues_schedules_report module is missing
        # For now, we'll implement a simple query directly here

        orphaned_data = _get_orphaned_records_data()

        if not orphaned_data:
            return

        # Prepare the email content
        email_content = "<h3>Orphaned Memberships and Dues Schedules Report</h3>"
        email_content += "<p>The following issues were detected in the system:</p>"

        email_content += "<table border='1' cellpadding='5' style='border-collapse: collapse;'>"
        email_content += "<tr><th>Type</th><th>Document</th><th>Status</th><th>Issue</th></tr>"

        for item in orphaned_data:
            email_content += "<tr>"
            email_content += f"<td>{item['record_type']}</td>"
            email_content += f"<td><a href='/app/{item['record_type'].lower()}/{item['document']}'>{item['document']}</a></td>"
            email_content += f"<td>{item['status']}</td>"
            email_content += f"<td>{item['issue']}</td>"
            email_content += "</tr>"

        email_content += "</table>"

        email_content += "<p>Please review these issues and take appropriate action.</p>"

        # Get recipients from Verenigingen Settings
        settings = frappe.get_single("Verenigingen Settings")
        # Add appropriate roles or specific users as recipients
        # The key's own recipients first, then enabled Staff holders; never Administrator (#2095).
        recipients = resolve_admin_recipients(
            notification_key="system_stuck_schedules",
            default_roles=[Roles.VERENIGINGEN_STAFF],
            exclude_users=("Administrator",),
            key_first=True,
        )

        # Also add any specific emails configured in settings
        if hasattr(settings, "orphaned_report_recipients") and settings.orphaned_report_recipients:
            recipients.extend([r.strip() for r in settings.orphaned_report_recipients.split(",")])

        if recipients:
            # MIGRATED: Use unified EmailService for orphaned records report
            from verenigingen.services.communication.email_service import get_email_service

            email_service = get_email_service()

            context = {
                "orphaned_data": orphaned_data,
                "company": get_mollie_config().get_default_company(),
            }

            email_service.send_templated_email(
                template_name="orphaned_records_report",
                recipients=recipients,
                context=context,
                reference_doctype="Membership",
                reference_name="Report",
                notification_key="system_stuck_schedules",  # Admin notification about data issues
            )
    except ImportError as e:
        frappe.log_error(
            f"Could not import orphaned dues schedules report: {str(e)}", "Scheduler Import Error"
        )
        return
    except NON_RESUMABLE_DB_ERRORS:
        # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception as e:
        frappe.log_error(f"Error in notify_about_orphaned_records: {str(e)}", "Scheduler Error")
        return


def process_expired_memberships():
    """Mark memberships as expired if end date has passed"""
    from verenigingen.utils.db_advisory_lock import get_lock, release_lock

    if not get_lock("sched_process_expired_memberships", timeout=0):
        frappe.logger().info("process_expired_memberships already running, skipping")
        return 0

    try:
        return _process_expired_memberships_impl()
    finally:
        release_lock("sched_process_expired_memberships")


def _process_expired_memberships_impl():
    """Expire a batch, committing per membership and rolling back on a lock error: call it with no
    uncommitted work of your own.

    A lock error costs only its own membership and is raised after the loop, so the run still ends as
    Failed. All-or-nothing would let one membership that is locked on every run block all others (#4783).
    Repeated lock waits (50 s each) are bounded by the job timeout, which keeps what was committed.
    """
    from verenigingen.verenigingen.doctype.membership.membership import (
        cancel_dues_schedule_if_end_of_period_cancelled,
    )

    batch_size = 500

    memberships = frappe.get_all(
        "Membership",
        filters={"status": "Active", "renewal_date": ["<", today()], "docstatus": 1},
        fields=["name"],
        limit_page_length=batch_size,
    )

    count = 0
    first_lock_error = None
    for membership in memberships:
        # Keeps the previous membership (a failed one is already undone) and starts a fresh snapshot.
        # Without it, a change by another session since the last commit is not seen, and overwritten.
        frappe.db.commit()
        try:
            with atomic_status_transition("expire_membership"):
                doc = frappe.get_doc("Membership", membership.name)
                # It may have changed since the list was read.
                still_due = getdate(doc.renewal_date) < getdate(today())
                if doc.docstatus != 1 or doc.status != "Active" or not still_due:
                    continue
                cancel_dues_schedule_if_end_of_period_cancelled(doc)
                doc.status = "Expired"
                # `status` is not allow_on_submit, so changing it on a submitted
                # (docstatus 1) membership otherwise raises UpdateAfterSubmitError —
                # which was being swallowed by the except below, leaving every
                # expired membership stuck Active. Mirror process_membership_statuses()
                # in membership.py, which sets this flag for the same status change.
                doc.flags.ignore_validate_update_after_submit = True
                doc.save()

                # Log the change
                frappe.logger().info(f"Membership {doc.name} marked as Expired")

                # Update member status
                doc.update_member_status()
            count += 1
        except Exception as e:
            reraise_if_job_timeout(e)  # RQ raises it once: it must end the job
            if isinstance(e, NON_RESUMABLE_DB_ERRORS):
                # 1213 has undone the transaction, 1205 only a statement: drop this membership's half.
                frappe.db.rollback()
                first_lock_error = first_lock_error or e
            # frappe.logger() writes nowhere a person reads; a membership stuck Active must be visible.
            frappe.log_error(
                title=f"Membership expiry failed: {membership.name}",
                message=f"{e}\n\n{frappe.get_traceback()}",
            )
    frappe.db.commit()

    if count:
        frappe.logger().info(f"Processed {count} expired memberships")
        if count >= batch_size:
            frappe.logger().warning(
                f"Batch limit ({batch_size}) reached — more expired memberships may remain for next run"
            )

    if first_lock_error:
        raise first_lock_error
    return count


def send_renewal_reminders():
    """Send renewal reminders for memberships expiring soon"""
    from verenigingen.utils.db_advisory_lock import get_lock, release_lock

    if not get_lock("sched_send_renewal_reminders", timeout=0):
        frappe.logger().info("send_renewal_reminders already running, skipping")
        return 0

    try:
        return _send_renewal_reminders_impl()
    finally:
        release_lock("sched_send_renewal_reminders")


def _send_renewal_reminders_impl():
    # Look for memberships expiring in the next 30, 15, and 7 days
    upcoming_expiry = []

    for days in [30, 15, 7, 1]:
        expiry_date = add_days(today(), days)

        memberships = frappe.get_all(
            "Membership",
            filters={"status": "Active", "renewal_date": expiry_date, "docstatus": 1},
            fields=["name", "member", "member_name", "email", "membership_type", "renewal_date"],
        )

        for membership in memberships:
            membership.days_to_expiry = days
            upcoming_expiry.append(membership)

    count = 0
    for membership in upcoming_expiry:
        try:
            # Get email template
            template = f"membership_renewal_reminder_{membership.days_to_expiry}_days"
            if not frappe.db.exists("Email Template", template):
                template = "membership_renewal_reminder"

            if not frappe.db.exists("Email Template", template):
                frappe.logger().warning(f"Email template {template} not found")
                continue

            # Get member details
            member = frappe.get_doc("Member", membership.member)

            # Context prepared below as enhanced_context

            # MIGRATED: Use unified EmailService for renewal reminders
            from verenigingen.services.communication.email_service import get_email_service

            email_service = get_email_service()

            # Enhanced context for unified service
            enhanced_context = {
                "member": member.as_dict(),
                "membership": membership,
                "days_to_expiry": membership.days_to_expiry,
                "company": frappe.defaults.get_global_default("company"),
            }

            result = email_service.send_templated_email(
                template_name=template,
                recipients=[membership.email],
                context=enhanced_context,
                subject_override=f"Membership Renewal Reminder: {membership.days_to_expiry} days left",
                reference_doctype="Membership",
                reference_name=membership.name,
                notification_key="membership_renewal_reminder",
            )

            # A skip (cooldown, disabled key, opt-out) or a failure sent nothing (#2178)
            if not result.success or result.skip_reason:
                continue

            frappe.logger().info(
                f"Sent renewal reminder to {membership.email} for membership {membership.name}"
            )
            count += 1

        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            reraise_if_job_timeout(e)
            frappe.logger().error(f"Error sending renewal reminder for {membership.name}: {str(e)}")

    if count:
        frappe.logger().info(f"Sent {count} renewal reminders")

    return count


def process_auto_renewals():
    """DEPRECATED: Auto-renewal is now handled by the billing/dues schedule system"""
    # Auto-renewal functionality has been moved to the dues schedule system
    # This function is kept for backward compatibility but does nothing
    frappe.logger().info("Auto-renewal is now handled by the billing/dues schedule system")
    return 0


def generate_direct_debit_batch():
    """Generate a batch for direct debit payments"""
    # To be implemented for Nederlandse incassobatches
    # This is a placeholder for the Dutch-specific direct debit functionality
    # that doesn't exist in ERPNext yet

    pending_memberships = frappe.get_all(
        "Membership",
        filters={"status": "Pending", "docstatus": 1},
        fields=["name", "member", "member_name"],
    )

    if not pending_memberships:
        frappe.logger().info("No pending memberships for direct debit")
        return 0

    # Create batch header
    # Note: This is placeholder code - actual amounts would come from dues schedules
    batch = {
        "creation_date": today(),
        "total_amount": 0,  # Would be calculated from dues schedules
        "currency": "EUR",  # Default currency
        "entry_count": len(pending_memberships),
        "entries": [],
    }

    # Add entries to batch
    for membership in pending_memberships:
        member = frappe.get_doc("Member", membership.member)

        # Skip if no bank details
        if not hasattr(member, "bank_account") or not member.bank_account:
            frappe.logger().warning(f"No bank account for member {member.name}")
            continue

        batch["entries"].append(
            {
                "membership": membership.name,
                "member": member.name,
                "member_name": member.full_name,
                "bank_account": member.bank_account_name,
                "amount": 0,  # Would be fetched from dues schedule
            }
        )

    # TODO: Implement actual generation of SEPA Direct Debit XML file
    # For now, just return the batch data structure
    return batch


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def enqueue_process_expired_memberships():
    """Enqueue processing of expired memberships as a background job"""
    return enqueue(
        process_expired_memberships, queue="long", timeout=30000, job_name="process_expired_memberships"
    )


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def enqueue_send_renewal_reminders():
    """Enqueue sending of renewal reminders as a background job"""
    return enqueue(send_renewal_reminders, queue="long", timeout=30000, job_name="send_renewal_reminders")


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def enqueue_process_auto_renewals():
    """DEPRECATED: Auto-renewal is now handled by the billing/dues schedule system"""
    frappe.logger().info("Auto-renewal is now handled by the billing/dues schedule system")
    return {
        "status": "deprecated",
        "message": "Auto-renewal is now handled by the billing/dues schedule system",
    }


def _get_orphaned_records_data():
    """Get orphaned memberships and dues schedules data"""
    orphaned_records = []

    try:
        # Find memberships without dues schedules
        # A Lifetime membership has no dues schedule by design (#4450): not an orphan.
        orphaned_memberships = frappe.db.sql(
            f"""
            SELECT
                m.name,
                m.member,
                m.membership_type,
                m.status
            FROM `tabMembership` m
            LEFT JOIN `tabMembership Dues Schedule` mds ON mds.membership = m.name
            WHERE m.docstatus = 1
            AND m.status = 'Active'
            AND m.membership_type NOT IN {NO_DUES_SCHEDULE_TYPES_SQL}
            AND mds.name IS NULL
        """,
            as_dict=True,
        )

        for membership in orphaned_memberships:
            orphaned_records.append(
                {
                    "record_type": "Membership",
                    "document": membership.name,
                    "status": membership.status,
                    "issue": "No dues schedule found",
                }
            )

        # Find dues schedules without active memberships.
        #
        # NOT `mds.docstatus = 1`: Membership Dues Schedule has no
        # `is_submittable` in its DocType JSON (#992/#987/#350), so an
        # ordinary schedule sits at docstatus 0 for its whole life and that
        # predicate could never match -- this half of the daily orphaned-
        # records report (registered in hooks/scheduler.py) has surfaced
        # nothing since it was written. `status != 'Cancelled'` is this
        # app's established way to exclude a schedule that is expected to
        # have no active membership (see termination_integration.py's
        # identical filter).
        #
        # The two extra guards are NOT incidental -- without them, fixing the
        # docstatus predicate turns a query that reported NOTHING into one that
        # reports almost EVERYTHING, which is worse (a daily staff email nobody
        # can act on).
        #
        #   is_template = 0        -- a template belongs to a membership TYPE,
        #                             not a member, so it never has a membership
        #                             and is never "orphaned". Measured on
        #                             test_site_2: 1589 templates would have been
        #                             reported.
        #   membership IS NOT NULL -- `membership` is OPTIONAL on this doctype
        #                             (reqd=0). With a LEFT JOIN, every row that
        #                             names no membership matches `m.name IS
        #                             NULL`. "Orphaned" is only a meaningful
        #                             question for a schedule that declares one;
        #                             a schedule that never had one is UNLINKED,
        #                             a different and legitimate state.
        #
        # With those two guards the `m.name IS NULL` disjunct becomes dead (the
        # join cannot miss for a non-null membership that exists), so the
        # predicate is now the direct question: this schedule names a membership,
        # and that membership is not Active.
        orphaned_schedules = frappe.db.sql(
            """
            SELECT
                mds.name,
                mds.membership,
                mds.status
            FROM `tabMembership Dues Schedule` mds
            LEFT JOIN `tabMembership` m ON m.name = mds.membership
            WHERE mds.status != 'Cancelled'
            AND mds.is_template = 0
            AND mds.membership IS NOT NULL AND mds.membership != ''
            AND m.status != 'Active'
        """,
            as_dict=True,
        )

        for schedule in orphaned_schedules:
            orphaned_records.append(
                {
                    "record_type": "Membership Dues Schedule",
                    "document": schedule.name,
                    "status": schedule.status,
                    "issue": "Membership not found or inactive",
                }
            )
    except Exception as e:
        frappe.log_error(f"Error getting orphaned records data: {str(e)}", "Orphaned Records Query Error")

    return orphaned_records
