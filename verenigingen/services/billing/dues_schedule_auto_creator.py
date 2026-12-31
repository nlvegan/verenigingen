# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

"""
Scheduled task to auto-create missing dues schedules for members with assigned membership types
"""

import html

import frappe
from frappe import _
from frappe.utils import flt, today
from markupsafe import Markup

from verenigingen.services.billing.agreed_dues import AgreedDuesUnclear, agreed_dues_rate, billing_period
from verenigingen.services.billing.billing_period_calculator import (
    NO_DUES_SCHEDULE_TYPES_SQL,
    calculate_next_invoice_date,
    frequency_for_new_schedule,
    membership_type_has_no_dues_schedule,
    no_dues_schedule_message,
)
from verenigingen.services.billing.dues_currency import dues_invoice_currency
from verenigingen.services.billing.dues_schedule_lifecycle_service import live_schedule_statuses_sql
from verenigingen.utils.constants import Roles
from verenigingen.utils.email_addresses import split_email_addresses
from verenigingen.utils.notification_helpers import resolve_admin_recipients
from verenigingen.utils.secure_operations import secure_document_operation
from verenigingen.utils.security.api_security_framework import (
    OperationType,
    critical_api,
    high_security_api,
    standard_api,
)
from verenigingen.utils.settings_utils import get_payments_settings
from verenigingen.utils.transaction_errors import NON_RESUMABLE_DB_ERRORS
from verenigingen.verenigingen_payments.core.resilience.job_timeout import reraise_if_job_timeout

# One predicate for "the member already has a schedule" (#4015): any live status, not only Active.
LIVE_SCHEDULE_STATUSES_SQL = live_schedule_statuses_sql()


def _get_template_dues_rate(template):
    """Get dues rate from template with fallback logic"""
    if template.suggested_amount:
        return template.suggested_amount
    elif hasattr(template, "dues_rate") and template.dues_rate:
        return template.dues_rate
    else:
        raise ValueError(
            f"Template '{template.name}' must have either suggested_amount or dues_rate configured"
        )


def _validate_final_dues_rate(template_dues_rate, membership_type_doc):
    """Validate final dues rate with proper fallback"""
    if template_dues_rate and template_dues_rate > 0:
        return template_dues_rate

    # Fallback to membership type minimum_amount if template rate is not available
    minimum_amount = getattr(membership_type_doc, "minimum_amount", 0)
    if minimum_amount and minimum_amount > 0:
        return minimum_amount

    # If no valid rate found, raise error
    raise ValueError(
        f"No valid dues rate found for membership type '{membership_type_doc.name}'. "
        f"Template must have suggested_amount or membership type must have minimum_amount."
    )


def _new_schedule_terms(member_name, membership_type_doc):
    """Amount, frequency and currency of the missing schedule of this member (#4903).

    The amount agreed with the member, or the standard amount if there never was one. An amount belongs to
    a frequency, so the two are decided together. Raises AgreedDuesUnclear if staff must decide.
    """
    standard = _standard_terms(membership_type_doc)
    agreed = agreed_dues_rate(
        member_name, membership_type_doc.name, billing_period(standard), standard.template_rate
    )
    if agreed is not None:
        standard.update(
            dues_rate=agreed, reason=f"Auto-created with the amount agreed with the member ({agreed:.2f})"
        )
        return standard

    # Validate dues rate - require explicit configuration, with minimum_amount as floor constraint
    dues_rate = _validate_final_dues_rate(standard.template_rate, membership_type_doc)
    standard.update(
        dues_rate=max(dues_rate, flt(membership_type_doc.minimum_amount)),
        reason=f"Auto-created from membership type {membership_type_doc.name}",
    )
    return standard


def _apply_terms(dues_schedule, terms):
    """Put the terms on the new schedule: the one place for every route, so none of them forgets a part."""
    dues_schedule.update(
        {
            "dues_rate": terms.dues_rate,
            "currency": terms.currency,
            "billing_frequency": terms.billing_frequency,
            "custom_frequency_number": terms.custom_frequency_number,
            "custom_frequency_unit": terms.custom_frequency_unit,
            "next_invoice_date": calculate_next_invoice_date(
                terms.billing_frequency, None, terms.custom_frequency_number, terms.custom_frequency_unit
            ),
        }
    )


def _standard_terms(membership_type_doc):
    """The standard amount of the membership type with its own frequency, and the currency.

    The rate and its period come from the same source. A type with a template takes the template's rate, so
    the template's frequency (Monthly when it names none); a type with no template takes its own minimum
    amount, priced for the type's billing_period, else Monthly.

    A template that cannot be read is an error for this member. Going on with Monthly could bill the amount
    of a year every month.
    """
    # No template to take a currency from: the one the invoice is made in (#5009)
    terms = frappe._dict(template_rate=0, currency=dues_invoice_currency() or "EUR")
    if membership_type_doc.dues_schedule_template:
        template = frappe.get_doc("Membership Dues Schedule", membership_type_doc.dues_schedule_template)
        terms.update(currency=template.currency or "EUR", template_rate=_get_template_dues_rate(template))
        frequency = frequency_for_new_schedule(template)
    else:
        frequency = frequency_for_new_schedule(
            None, membership_type_doc.billing_period, membership_type_doc.billing_period_in_months
        )
    terms.billing_frequency, terms.custom_frequency_number, terms.custom_frequency_unit = frequency
    return terms


def _preview_terms(member_name, membership_type):
    """(terms, reason why no schedule would be made) for the previews; what the real run does, unsaved."""
    try:
        return _new_schedule_terms(member_name, frappe.get_doc("Membership Type", membership_type)), None
    except NON_RESUMABLE_DB_ERRORS:
        raise
    except Exception as e:
        reraise_if_job_timeout(e)
        return None, str(e)


def _add_not_created(result, member_name, full_name, reason):
    """Not an error: staff have to say which amount is right (#4903)."""
    result["not_created"].append({"member": member_name, "member_name": full_name, "reason": str(reason)})


def _warn_if_ambiguous_membership_type(member, result, ambiguous_members):
    """Record a warning when the Active Membership picked for `member` (the most
    recently created one, per #663's ROW_NUMBER dedupe) is not the member's only
    candidate: their other Active membership(s) carry a DIFFERENT
    membership_type, so a different dues_rate/template would have been picked
    had a different one won. The pick itself is a deliberate, defensible
    default (see #663's commit message) -- this only makes it visible instead
    of silent, on the same admin-facing result dict that already surfaces
    per-member errors.
    """
    if member.member_name in ambiguous_members:
        result.setdefault("warnings", []).append(
            f"Member {member.member_name} has multiple Active memberships with different "
            f"membership types; auto-created dues schedule using the most recently created "
            f"membership's type ({member.membership_type})."
        )


def auto_create_missing_dues_schedules_scheduled():
    """
    Scheduled task version - Auto-create missing dues schedules for members who have:
    1. An active membership with a membership type
    2. No active dues schedule

    This scheduled task ensures billing continuity for members.
    Note: Retry logic is now handled by DuesScheduleCreationService with frappe.enqueue().
    """
    from verenigingen.utils.db_advisory_lock import get_lock, release_lock

    if not get_lock("sched_auto_create_dues_schedules", timeout=0):
        frappe.logger().info("auto_create_missing_dues_schedules already running, skipping")
        return {"total_found": 0, "created": 0, "errors": 0, "skipped": True}

    try:
        return _auto_create_missing_dues_schedules_impl()
    finally:
        release_lock("sched_auto_create_dues_schedules")


def _auto_create_missing_dues_schedules_impl():
    frappe.logger().info("Starting scheduled auto-creation of missing dues schedules")

    # Call the enhanced version that's defined later in this file
    result = auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=True)

    # Only send summary email if inner function didn't already send one
    # (i.e., when there are errors but no creations)
    if (
        result.get("created_count", 0) == 0
        and result.get("error_count", 0) > 0
        and not result.get("email_sent")
    ):
        _send_summary_email(result)

    return {
        "total_found": result.get("total_members", 0),
        "created": result.get("created_count", 0),
        "errors": result.get("error_count", 0),
        "not_created": len(result.get("not_created", [])),
    }


def _process_dues_schedule_retry_queue():
    """
    DEPRECATED: Process the retry queue for failed dues schedule creations

    This function is obsolete and will be removed in a future version.
    Retry logic is now handled by DuesScheduleCreationService using frappe.enqueue().

    Returns empty result for backward compatibility.
    """
    frappe.logger().warning(
        "[DEPRECATED] _process_dues_schedule_retry_queue() is deprecated. "
        "Use DuesScheduleCreationService instead."
    )
    return {
        "processed_count": 0,
        "created_count": 0,
        "error_count": 0,
        "failed_retries": [],
        "successful_retries": [],
    }


def _create_max_retry_alert(member_name, retry_data):
    """
    DEPRECATED: Create alert when member reaches maximum retry attempts

    This function is obsolete and will be removed in a future version.
    Alerts are now handled by DuesScheduleCreationService._create_failure_alert().
    """
    frappe.logger().warning(
        "[DEPRECATED] _create_max_retry_alert() is deprecated. "
        "Use DuesScheduleCreationService._create_failure_alert() instead."
    )
    return  # No-op for backward compatibility


def _send_enhanced_summary_email(main_result, retry_result):
    """
    DEPRECATED: Send enhanced summary email including retry processing results

    This function is obsolete - retry results are no longer generated.
    Falls back to standard _send_summary_email().
    """
    frappe.logger().warning(
        "[DEPRECATED] _send_enhanced_summary_email() is deprecated. Using _send_summary_email() instead."
    )
    _send_summary_email(main_result)
    return  # No-op for backward compatibility


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def preview_missing_dues_schedules():
    """Preview members who would get dues schedules created (for testing)"""
    # Same row-grain fix as auto_create_missing_dues_schedules_enhanced (#663,
    # see #616 for the sibling defect in the SEPA collection path): dedupe to
    # one (most recently created) Active Membership per member before applying
    # LIMIT 10, so this preview matches what would actually be created, and
    # ORDER BY explicitly so which 10 members show up is deterministic rather
    # than left to the window function's internal materialisation order.
    members_without_schedules = frappe.db.sql(
        f"""
        SELECT
            ranked.name as membership_name,
            ranked.member as member_name,
            ranked.membership_type,
            mem.full_name,
            mt.minimum_amount as membership_type_amount
        FROM (
            SELECT
                m.name,
                m.member,
                m.membership_type,
                m.creation,
                ROW_NUMBER() OVER (
                    PARTITION BY m.member
                    ORDER BY m.creation DESC, m.name DESC
                ) AS rn
            FROM `tabMembership` m
            WHERE
                m.status = 'Active'
                AND m.docstatus = 1
                AND m.membership_type IS NOT NULL
                AND m.membership_type NOT IN {NO_DUES_SCHEDULE_TYPES_SQL}
                AND NOT EXISTS (
                    SELECT 1
                    FROM `tabMembership Dues Schedule` mds
                    WHERE mds.member = m.member
                    AND mds.status IN ({LIVE_SCHEDULE_STATUSES_SQL})
                )
        ) ranked
        INNER JOIN `tabMember` mem ON ranked.member = mem.name
        LEFT JOIN `tabMembership Type` mt ON ranked.membership_type = mt.name
        WHERE ranked.rn = 1
        ORDER BY ranked.creation DESC, ranked.member DESC
        LIMIT 10
    """,
        as_dict=True,
    )
    for member in members_without_schedules:
        terms, member.not_created_reason = _preview_terms(member.member_name, member.membership_type)
        member.dues_rate = terms and terms.dues_rate
        member.billing_frequency = terms and terms.billing_frequency

    return members_without_schedules


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def run_auto_creation_manually():
    """Allow administrators to run the auto-creation manually"""
    if not frappe.has_permission("Membership Dues Schedule", "create"):
        frappe.throw("You don't have permission to create dues schedules")

    return auto_create_missing_dues_schedules()


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def auto_create_missing_dues_schedules(preview_mode: bool = False, send_emails: bool = True):
    """Web interface version that matches the expected signature"""
    return auto_create_missing_dues_schedules_enhanced(preview_mode=preview_mode, send_emails=send_emails)


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def auto_create_missing_dues_schedules_enhanced(preview_mode: bool = False, send_emails: bool = True):
    """Enhanced version that supports preview mode and returns detailed results"""
    if not frappe.has_permission("Membership Dues Schedule", "create"):
        frappe.throw("You don't have permission to create dues schedules")

    # Get members without schedules. Multiple Active memberships per member are
    # permitted (frappe.flags.allow_multiple_memberships, set by the whitelisted
    # `allow_multiple_memberships` server action), so a plain join on `m.member`
    # is one-to-MANY: one row per Active Membership, not one per member. #663,
    # see #616 for the sibling defect this same join shape caused in the SEPA
    # collection path -- pick a single (most recently created) Active Membership
    # per member via ROW_NUMBER, the same PARTITION BY member pattern the
    # members_without_active_memberships report already uses, so the row grain
    # here matches what is actually being created: one schedule per member.
    members_without_schedules = frappe.db.sql(
        f"""
        SELECT
            ranked.name as membership_name,
            ranked.member as member_name,
            ranked.membership_type,
            mem.full_name,
            mem.member_id,
            mt.minimum_amount as membership_type_amount
        FROM (
            SELECT
                m.name,
                m.member,
                m.membership_type,
                ROW_NUMBER() OVER (
                    PARTITION BY m.member
                    ORDER BY m.creation DESC, m.name DESC
                ) AS rn
            FROM `tabMembership` m
            WHERE
                m.status = 'Active'
                AND m.docstatus = 1
                AND m.membership_type IS NOT NULL
                AND m.membership_type NOT IN {NO_DUES_SCHEDULE_TYPES_SQL}
                AND NOT EXISTS (
                    SELECT 1
                    FROM `tabMembership Dues Schedule` mds
                    WHERE mds.member = m.member
                    AND mds.status IN ({LIVE_SCHEDULE_STATUSES_SQL})
                )
        ) ranked
        INNER JOIN `tabMember` mem ON ranked.member = mem.name
        LEFT JOIN `tabMembership Type` mt ON ranked.membership_type = mt.name
        WHERE ranked.rn = 1
    """,
        as_dict=True,
    )

    # Members whose OTHER (discarded) Active membership(s) carry a DIFFERENT
    # membership_type than the one the ranked query above picked. This DB's
    # MariaDB does not support COUNT(DISTINCT ...) as a window function, so
    # this is a separate aggregate query rather than a column on `ranked`
    # above; the WHERE clause intentionally mirrors it so the two queries
    # agree on which rows are "without a schedule".
    ambiguous_members = set(
        frappe.db.sql_list(
            f"""
            SELECT m.member
            FROM `tabMembership` m
            WHERE
                m.status = 'Active'
                AND m.docstatus = 1
                AND m.membership_type IS NOT NULL
                AND m.membership_type NOT IN {NO_DUES_SCHEDULE_TYPES_SQL}
                AND NOT EXISTS (
                    SELECT 1
                    FROM `tabMembership Dues Schedule` mds
                    WHERE mds.member = m.member
                    AND mds.status IN ({LIVE_SCHEDULE_STATUSES_SQL})
                )
            GROUP BY m.member
            HAVING COUNT(DISTINCT m.membership_type) > 1
        """
        )
    )

    result = {
        "total_members": len(members_without_schedules),
        "created_count": 0,
        "error_count": 0,
        "created_schedules": [],
        "not_created": [],
        "errors": [],
        "preview_mode": preview_mode,
    }

    if preview_mode:
        # Just return the members that would be processed
        for member in members_without_schedules:
            _warn_if_ambiguous_membership_type(member, result, ambiguous_members)
            terms, reason = _preview_terms(member.member_name, member.membership_type)
            if reason:
                _add_not_created(result, member.member_name, member.full_name, reason)
                continue
            result["created_schedules"].append(
                {
                    "member": member.member_name,
                    "member_name": member.full_name,
                    "membership_type": member.membership_type,
                    "dues_rate": terms.dues_rate,
                    "billing_frequency": terms.billing_frequency,
                }
            )
        return result

    # Actually create the schedules
    for member in members_without_schedules:
        try:
            _warn_if_ambiguous_membership_type(member, result, ambiguous_members)
            membership_type_doc = frappe.get_doc("Membership Type", member.membership_type)
            terms = _new_schedule_terms(member.member_name, membership_type_doc)

            dues_schedule = frappe.new_doc("Membership Dues Schedule")
            from verenigingen.utils.schedule_naming_helper import generate_dues_schedule_name

            dues_schedule.schedule_name = generate_dues_schedule_name(
                member.member_name, member.membership_type
            )
            dues_schedule.member = member.member_name
            dues_schedule.member_name = member.full_name
            dues_schedule.membership = member.membership_name
            dues_schedule.membership_type = member.membership_type
            dues_schedule.status = "Active"
            _apply_terms(dues_schedule, terms)
            dues_schedule.contribution_mode = "Fixed"  # Auto-created schedules use Fixed mode
            dues_schedule.uses_custom_amount = 1  # Mark as custom amount
            dues_schedule.custom_amount_approved = 1  # Auto-approve for system creation
            dues_schedule.custom_amount_reason = terms.reason
            dues_schedule.custom_amount_approved_by = frappe.session.user
            dues_schedule.custom_amount_approved_date = today()
            dues_schedule.auto_generate = 1
            dues_schedule.notes = f"Auto-created via manual trigger on {today()}"

            # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
            operation_result = secure_document_operation(
                operation="insert",
                doc=dues_schedule,
                justification=f"Auto-create missing dues schedule for member {member.member_name} with membership type {member.membership_type} - automated billing continuity",
                required_permissions=["Membership Dues Schedule:create"],
            )

            if not operation_result.success:
                result["errors"].append(
                    f"Failed to create dues schedule for {member.member_name}: {'; '.join(operation_result.errors)}"
                )
                result["error_count"] += 1
                continue

            # ✅ NEW: Update member fields when creating schedule
            try:
                # Update member's current_dues_schedule and dues_rate
                frappe.db.set_value("Member", member.member_name, "current_dues_schedule", dues_schedule.name)
                frappe.db.set_value("Member", member.member_name, "dues_rate", dues_schedule.dues_rate)
                frappe.db.set_value(
                    "Member", member.member_name, "next_invoice_date", dues_schedule.next_invoice_date
                )

                # Add fee change history entry via the canonical writer (dedup,
                # billing-frequency validation, old_dues_rate default, 50-row cap).
                from verenigingen.services.member.history.member_fee_change_history_service import (
                    get_member_fee_change_history_service,
                )

                member_doc = frappe.get_doc("Member", member.member_name)
                get_member_fee_change_history_service().add_fee_change_to_history(
                    member_doc,
                    {
                        "name": dues_schedule.name,
                        "billing_frequency": dues_schedule.billing_frequency,
                        "dues_rate": dues_schedule.dues_rate,
                        "change_type": "Schedule Created",
                        "reason": terms.reason,
                        "changed_by": frappe.session.user,
                    },
                )
                member_doc.save()

            except NON_RESUMABLE_DB_ERRORS:
                # #4147: a 1213/1205 from the Member save (or its history write) is not "sync failed,
                # carry on": 1213 killed the transaction, 1205 left the Member row written with its
                # later on_update hooks unrun, and the per-member commit below would persist that.
                raise
            except Exception as sync_error:
                reraise_if_job_timeout(sync_error)
                # Don't fail the entire operation if sync fails, just log it
                frappe.log_error(
                    f"Failed to sync member fields for {member.member_name}: {str(sync_error)}",
                    "Auto-Creator Field Sync Error",
                )

            result["created_schedules"].append(
                {
                    "member": member.member_name,
                    "member_name": member.full_name,
                    "schedule_name": dues_schedule.name,
                    "dues_rate": dues_schedule.dues_rate,
                    "billing_frequency": dues_schedule.billing_frequency,
                }
            )
            result["created_count"] += 1

        except AgreedDuesUnclear as reason:
            _add_not_created(result, member.member_name, member.full_name, reason)
        except NON_RESUMABLE_DB_ERRORS as lock_error:
            # #4147 (maintainer, 2026-12-22): a lock error on ONE member fails that member and the run
            # goes on. The inner handlers (templates, field sync) re-raise it to here.
            _fail_member_on_lock_error(result, f"{member.member_name} ({member.full_name})", lock_error)
        except Exception as e:
            reraise_if_job_timeout(e)
            # NOTE: the SQL row exposes `full_name` (aliased from Member.full_name)
            # and `member_name` (aliased from Membership.member). `member_full_name`
            # does not exist on the row, so referencing it here used to raise
            # AttributeError inside the handler and mask the real error.
            result["errors"].append(f"Error creating schedule for {member.full_name}: {str(e)}")
            result["error_count"] += 1

        # Per member, not once at the end: a job timeout propagates and execute_job rolls back
        # everything uncommitted, so the schedules created so far must already be committed (#2446,
        # as #2359 did for the invoice chunks). Not in a `finally`, so on a timeout the in-flight
        # member rolls back. An ordinary caught error or `continue` rolls nothing back: the next
        # commit persists any partial write, as the single end-of-loop commit always did.
        frappe.db.commit()

    if result["created_count"] > 0:
        frappe.db.commit()

    # Send email if requested and not in preview mode
    if send_emails and not preview_mode and (result["created_count"] > 0 or _staff_do_not_know_yet(result)):
        try:
            result["email_sent"] = _send_summary_email(result)
        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            result["errors"].append(f"Error sending email: {str(e)}")

    return result


def _fail_member_on_lock_error(result, member_label, lock_error):
    """Fail ONE member on a 1213/1205 and let the caller's loop continue (#4147).

    The rollback comes first: after a 1213 the server already killed the transaction, and after a
    1205 it discards only this member's uncommitted work (earlier members are committed per member,
    #2446). The log row is written AFTER the rollback so it is not issued on the dead transaction
    (Error Log is MyISAM, so a rollback would not remove the row itself). A lock error on that
    write must not kill the loop either, so it gets one more rollback and no retry.
    """
    frappe.db.rollback()
    result["errors"].append(f"Lock error creating schedule for {member_label}: {lock_error}")
    result["error_count"] += 1
    try:
        frappe.log_error(
            title="Dues schedule auto-creation: lock error",
            message=f"{member_label}: {lock_error!r}; the member was rolled back and skipped.",
        )
    except NON_RESUMABLE_DB_ERRORS:
        frappe.db.rollback()


def _not_created_comment(row):
    """The comment on the Member that says staff were told; the same reason gives the same text."""
    text = _("No dues schedule was made for this member: {0}. Staff got a mail about it.").format(
        row["reason"]
    )
    return html.escape(text, quote=False)


def _staff_do_not_know_yet(result):
    """The members without a schedule about whom no summary went out yet (#4903).

    The job sees them again every day. Without this it would send the same mail every day. A comment from
    before the last change of the member's schedules is about an earlier case.
    """
    return [row for row in result["not_created"] if not _staff_were_told(row)]


def _staff_were_told(row):
    filters = {
        "reference_doctype": "Member",
        "reference_name": row["member"],
        "comment_type": "Info",
        "content": _not_created_comment(row),
    }
    last_change = frappe.db.get_value(
        "Membership Dues Schedule",
        {"member": row["member"], "is_template": 0},
        "modified",
        order_by="modified desc",
    )
    if last_change:
        filters["creation"] = [">", last_change]
    return frappe.db.exists("Comment", filters)


def _not_created_html(result):
    """The list for the summary. Names and reasons are text, never HTML."""
    rows = result.get("not_created")
    if not rows:
        return ""
    items = "".join(
        f'<li><a href="{html.escape(frappe.utils.get_url_to_form("Member", row["member"]))}">'
        f'{html.escape(row["member_name"] or row["member"])}</a>: {html.escape(row["reason"])}</li>'
        for row in rows
    )
    explanation = _(
        "No dues schedule was made for these members, so they get no invoices. "
        "Decide which amount is right and make the schedule by hand:"
    )
    return f"<p>{html.escape(explanation)}</p><ul>{items}</ul>"


def _send_summary_email(result):
    """Send summary email about manual dues schedule creation; True if it went out"""
    # The key's own recipients (seeded: Verenigingen Administrator), by role or by role profile, never
    # the Administrator user (#2169, #2240); the settings lists below remain the fallback.
    admins = resolve_admin_recipients(
        notification_key="dues_schedule_manual_creation",
        default_roles=[Roles.VERENIGINGEN_ADMIN],
        exclude_users=("Administrator",),
        key_first=True,
    )

    if not admins:
        try:
            settings = frappe.get_single("Verenigingen Settings")
            payments_settings = get_payments_settings()
            # Try to get notification emails from settings
            if (
                hasattr(settings, "stuck_schedule_notification_emails")
                and settings.stuck_schedule_notification_emails
            ):
                admins = split_email_addresses(settings.stuck_schedule_notification_emails)
            elif (
                payments_settings
                and hasattr(payments_settings, "financial_admin_emails")
                and payments_settings.financial_admin_emails
            ):
                admins = split_email_addresses(payments_settings.financial_admin_emails)
            elif hasattr(settings, "member_contact_email") and settings.member_contact_email:
                admins = [settings.member_contact_email]
        except Exception:
            pass

        if not admins and result.get("not_created"):
            # A member without invoices must reach somebody: the other half of the administrators
            admins = resolve_admin_recipients(
                default_roles=[Roles.SYSTEM_MANAGER], exclude_users=("Administrator",), key_first=True
            )

        if not admins:
            frappe.logger().warning(
                "Manual dues schedule creation: No valid admin emails found for notifications. Configure stuck_schedule_notification_emails in Verenigingen Settings or financial_admin_emails in Verenigingen Payments Settings."
            )
            return False

    subject = f"Manual Dues Schedule Creation - {today()}"
    not_created = result.get("not_created") or []
    if not_created:
        subject += " - " + _("{0} member(s) without a schedule").format(len(not_created))

    message = f"""
    <h3>Manual Dues Schedule Creation Summary</h3>

    <p>Dues schedules were manually created via the admin interface.</p>

    <table style="border-collapse: collapse;">
        <tr>
            <td style="border: 1px solid #ddd; padding: 8px;"><strong>Total Members Processed:</strong></td>
            <td style="border: 1px solid #ddd; padding: 8px;">{result['total_members']}</td>
        </tr>
        <tr>
            <td style="border: 1px solid #ddd; padding: 8px;"><strong>Schedules Created:</strong></td>
            <td style="border: 1px solid #ddd; padding: 8px;">{result['created_count']}</td>
        </tr>
        <tr>
            <td style="border: 1px solid #ddd; padding: 8px;"><strong>Errors:</strong></td>
            <td style="border: 1px solid #ddd; padding: 8px;">{result['error_count']}</td>
        </tr>
    </table>

    {_not_created_html(result)}

    <p>Created by: {frappe.session.user}</p>
    """

    try:
        # Use EmailService for UI-controllable notifications
        from verenigingen.services.communication.email_service import get_email_service
        from verenigingen.verenigingen_payments.services.mollie_configuration_service import get_mollie_config

        email_service = get_email_service()
        context = {
            "member_name": "System Administrator",
            "notification_message": f"Manual dues schedule creation completed. {result['created_count']} schedules created by {frappe.session.user}.",
            "payment_reference": f"Manual Creation {today()}",
            "amount": f"{result['created_count']} created",
            "payment_date": str(today()),
            "payment_method": "Manual Admin Action",
            # The template escapes text; this is HTML in which every name and reason is escaped already
            "action_required": Markup(message),
            "next_steps": (
                f"Review any errors ({result['error_count']}) in the system logs."
                if result["error_count"] > 0
                else _("Make the dues schedules that are missing by hand.")
                if not_created
                else "No action required."
            ),
            "company": get_mollie_config().get_default_company(),
        }

        sent = email_service.send_templated_email(
            template_name="payment_notification",
            recipients=admins,
            context=context,
            subject_override=subject,
            reference_doctype=None,
            reference_name=None,
            notification_key="dues_schedule_manual_creation",
        )
        if not sent.success or (sent.data or {}).get("skipped"):
            return False
        for row in _staff_do_not_know_yet({"not_created": not_created}):
            frappe.get_doc("Member", row["member"]).add_comment("Info", _not_created_comment(row))
        return True
    except NON_RESUMABLE_DB_ERRORS:
        # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
        raise
    except Exception:  # swallow-ok: best-effort (the schedules are made; the next run mails again)
        frappe.log_error(title="Dues schedule creation: summary mail failed", message=frappe.get_traceback())
        return False


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_members_without_dues_schedules():
    """Get list of members without active dues schedules"""
    if not frappe.has_permission("Membership Dues Schedule", "create"):
        frappe.throw("You don't have permission to create dues schedules")

    # Same row-grain fix as auto_create_missing_dues_schedules_enhanced (#663):
    # `mb ON mb.member = m.name` is one-to-MANY when a member holds more than one
    # Active Membership, so dedupe to one (most recently created) Active
    # Membership per member.
    members = frappe.db.sql(
        f"""
        SELECT
            ranked.name,
            ranked.member_id,
            ranked.full_name,
            ranked.status,
            ranked.membership_type,
            ranked.membership_status
        FROM (
            SELECT
                m.name,
                m.member_id,
                m.full_name,
                m.status,
                mb.membership_type,
                mb.status as membership_status,
                ROW_NUMBER() OVER (
                    PARTITION BY m.name
                    ORDER BY mb.creation DESC, mb.name DESC
                ) AS rn
            FROM `tabMember` m
            INNER JOIN `tabMembership` mb ON mb.member = m.name
            LEFT JOIN `tabMembership Dues Schedule` ds ON ds.member = m.name AND ds.status IN ({LIVE_SCHEDULE_STATUSES_SQL})
            WHERE
                mb.status = 'Active'
                AND mb.membership_type IS NOT NULL
                AND mb.membership_type NOT IN {NO_DUES_SCHEDULE_TYPES_SQL}
                AND mb.membership_type != ''
                AND mb.docstatus = 1
                AND ds.name IS NULL
        ) ranked
        WHERE ranked.rn = 1
        ORDER BY ranked.full_name
    """,
        as_dict=True,
    )

    return members


@frappe.whitelist()
@high_security_api(operation_type=OperationType.ADMIN)
def get_dues_schedule_retry_queue_status():
    """
    DEPRECATED: Get status of the dues schedule retry queue for administrators

    This function is obsolete - retry queue no longer exists.
    Retry logic now uses frappe.enqueue() background jobs.
    """
    frappe.logger().warning(
        "[DEPRECATED] get_dues_schedule_retry_queue_status() is deprecated. "
        "Retry queue no longer exists - use RQ job status instead."
    )
    return {"queue_size": 0, "items": [], "message": "Retry queue no longer exists (deprecated)"}


@frappe.whitelist()
@critical_api(operation_type=OperationType.ADMIN)
def clear_dues_schedule_retry_queue(member_name: str = None):
    """
    DEPRECATED: Clear retry queue items (all or specific member) - admin only

    This function is obsolete - retry queue no longer exists.
    Retry logic now uses frappe.enqueue() background jobs.
    """
    frappe.logger().warning(
        "[DEPRECATED] clear_dues_schedule_retry_queue() is deprecated. " "Retry queue no longer exists."
    )
    return {"message": "Retry queue no longer exists (deprecated) - no action taken"}


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def manually_process_retry_queue():
    """
    DEPRECATED: Manually trigger retry queue processing - admin only

    This function is obsolete - retry queue no longer exists.
    Retry logic now uses frappe.enqueue() background jobs automatically.
    """
    frappe.logger().warning(
        "[DEPRECATED] manually_process_retry_queue() is deprecated. "
        "Retry queue no longer exists - retries happen automatically via background jobs."
    )
    return {
        "processed_count": 0,
        "created_count": 0,
        "error_count": 0,
        "successful_retries": [],
        "failed_retries": [],
        "message": "Retry queue no longer exists (deprecated) - retries happen automatically via background jobs",
    }


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def create_dues_schedules_for_members(members: str, send_emails: bool = False):
    """Create dues schedules for specific members"""
    if not frappe.has_permission("Membership Dues Schedule", "create"):
        frappe.throw("You don't have permission to create dues schedules")

    if isinstance(members, str):
        import json

        members = json.loads(members)

    result = {
        "total_members": len(members),
        "created_count": 0,
        "error_count": 0,
        "created_schedules": [],
        "not_created": [],
        "skipped": [],
        "errors": [],
    }

    for member_name in members:
        try:
            # Get member and membership details
            membership = frappe.db.get_value(
                "Membership",
                {"member": member_name, "status": "Active", "docstatus": 1},
                ["name", "membership_type"],
                as_dict=True,
            )

            if not membership:
                result["errors"].append(f"No active membership found for {member_name}")
                result["error_count"] += 1
                continue

            if membership_type_has_no_dues_schedule(membership.membership_type):
                # Not an error: a Lifetime membership has no schedule (#4450). Say so to the person.
                result["skipped"].append(
                    f"{member_name}: {no_dues_schedule_message(membership.membership_type)}"
                )
                continue

            # Get membership type details
            membership_type_doc = frappe.get_doc("Membership Type", membership.membership_type)

            terms = _new_schedule_terms(member_name, membership_type_doc)

            # Create dues schedule with new naming pattern
            from verenigingen.utils.schedule_naming_helper import generate_dues_schedule_name

            schedule_name = generate_dues_schedule_name(member_name, membership.membership_type)
            dues_schedule = frappe.get_doc(
                {
                    "doctype": "Membership Dues Schedule",
                    "schedule_name": schedule_name,
                    "member": member_name,
                    "membership": membership.name,
                    "membership_type": membership.membership_type,
                    "status": "Active",
                    "contribution_mode": "Fixed",  # Auto-created schedules use Fixed mode
                    "uses_custom_amount": 1,  # Mark as custom amount
                    "custom_amount_approved": 1,  # Auto-approve for system creation
                    "custom_amount_reason": terms.reason,
                    "custom_amount_approved_by": frappe.session.user,
                    "custom_amount_approved_date": frappe.utils.today(),
                    "auto_generate": 1,
                    "notes": "Auto-created by dues schedule creator",
                }
            )
            _apply_terms(dues_schedule, terms)

            # CORRECTED SECURE VERSION: Use proper secure operations with explicit permission validation
            operation_result = secure_document_operation(
                operation="insert",
                doc=dues_schedule,
                justification=f"Create dues schedule for member {member_name} with membership type {membership.membership_type} - selective member billing setup",
                required_permissions=["Membership Dues Schedule:create"],
            )

            if not operation_result.success:
                result["errors"].append(
                    f"Failed to create dues schedule for {member_name}: {'; '.join(operation_result.errors)}"
                )
                result["error_count"] += 1
                continue

            member_doc = frappe.get_doc("Member", member_name)
            result["created_schedules"].append(
                {
                    "member": member_name,
                    "member_name": member_doc.full_name,
                    "schedule_name": dues_schedule.name,
                    "dues_rate": dues_schedule.dues_rate,
                    "billing_frequency": dues_schedule.billing_frequency,
                }
            )
            result["created_count"] += 1

        except AgreedDuesUnclear as reason:
            full_name = frappe.db.get_value("Member", member_name, "full_name")
            _add_not_created(result, member_name, full_name, reason)
        except NON_RESUMABLE_DB_ERRORS as lock_error:
            # #4147: as in the auto-creator loop, fail this member and carry on
            _fail_member_on_lock_error(result, member_name, lock_error)
        except Exception as e:
            reraise_if_job_timeout(e)
            result["errors"].append(f"Error creating schedule for {member_name}: {str(e)}")
            result["error_count"] += 1

        # Per member: this runs in a web request, and a killed or timed-out request rolls back
        # everything uncommitted, so earlier members must already be committed and a re-run
        # resumes (#2446). Not in a `finally`, so on a timeout the in-flight member rolls back.
        frappe.db.commit()

    frappe.db.commit()

    # Send email if requested
    if send_emails and (result["created_count"] > 0 or _staff_do_not_know_yet(result)):
        try:
            result["email_sent"] = _send_summary_email(result)
        except NON_RESUMABLE_DB_ERRORS:
            # #3002: 1213/1205 are not resumable; let the transaction owner abandon the unit of work
            raise
        except Exception as e:
            result["errors"].append(f"Error sending email: {str(e)}")

    return result
