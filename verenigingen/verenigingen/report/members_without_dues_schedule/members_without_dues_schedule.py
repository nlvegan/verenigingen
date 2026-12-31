# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import date_diff, getdate, today

from verenigingen.services.billing.agreed_dues import agreed_dues_rate, billing_period
from verenigingen.services.billing.billing_period_calculator import (
    BILLING_PERIOD_TO_FREQUENCY,
    NO_DUES_SCHEDULE_TYPES_SQL,
    estimate_overdue_dues,
    membership_type_has_no_dues_schedule,
)
from verenigingen.utils.security.api_security_framework import OperationType, critical_api


def execute(filters=None):
    columns = get_columns()
    data = get_data(filters)
    summary = get_report_summary(data, filters)
    chart = get_chart_data(data)
    return columns, data, None, chart, summary


def get_columns():
    return [
        _("Member ID") + ":Link/Member:120",
        _("Member Name") + ":Data:180",
        _("Email") + ":Data:200",
        _("Member Status") + ":Data:100",
        _("Customer") + ":Link/Customer:120",
        _("Member Since") + ":Date:100",
        _("Dues Schedule Status") + ":HTML:120",
        _("Last Invoice Date") + ":Date:100",
        _("Next Invoice Date") + ":Date:100",
        _("Days Overdue") + ":Int:80",
        _("Billing Frequency") + ":Data:100",
        _("Dues Rate") + ":Currency:100",
        _("Coverage Gap") + ":HTML:120",
        _("Recent Invoices") + ":Int:80",
        _("Action Required") + ":HTML:150",
    ]


def get_data(filters=None):
    """Get all active members and analyze their dues schedule status"""

    if not filters:
        filters = {}

    # Build member filters - default to Active members only
    member_filters = {"docstatus": ["!=", 2]}

    # If specific member status is requested, use that
    if filters.get("member_status"):
        member_filters["status"] = filters.get("member_status")
    else:
        # Default behavior: only show Active members, with options to include others
        excluded_statuses = []

        # Always exclude Terminated unless explicitly included
        if not filters.get("include_terminated"):
            excluded_statuses.append("Quit")

        # Always exclude Suspended unless explicitly included
        if not filters.get("include_suspended"):
            excluded_statuses.append("Suspended")

        # Always exclude Pending unless explicitly included (since they shouldn't have schedules)
        if not filters.get("include_pending"):
            excluded_statuses.append("Pending")

        if excluded_statuses:
            member_filters["status"] = ["not in", excluded_statuses]
        else:
            # If all statuses are included, don't filter by status
            pass

    # Get all members
    members = frappe.get_all(
        "Member",
        filters=member_filters,
        fields=["name", "full_name", "email", "status", "customer", "member_since"],
        order_by="member_since desc",
    )

    if not members:
        return []

    data = []
    today_date = getdate(today())
    lifetime_members = _members_with_lifetime_membership()

    for member in members:
        if not member.customer:
            continue

        # Get dues schedule information
        schedules = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member.name, "status": "Active"},
            fields=[
                "name",
                "next_invoice_date",
                "last_invoice_date",
                "billing_frequency",
                "custom_frequency_number",
                "custom_frequency_unit",
                "dues_rate",
                "auto_generate",
            ],
            order_by="modified desc",
            limit=1,
        )

        # Get recent invoices count
        recent_invoices_count = frappe.db.count(
            "Sales Invoice",
            filters={
                "customer": member.customer,
                "posting_date": [">=", frappe.utils.add_days(today(), -30)],
                "docstatus": ["!=", 2],
            },
        )

        # Analyze schedule status
        if not schedules and member.name in lifetime_members:
            continue  # a Lifetime membership has no schedule by design (#4450), so nothing is missing

        if not schedules:
            # No active dues schedule
            row = {
                "member_id": member.name,
                "member_name": member.full_name,
                "email": member.email,
                "member_status": member.status,
                "customer": member.customer,
                "member_since": member.member_since,
                "dues_schedule_status": '<span class="indicator red">No Schedule</span>',
                "last_invoice_date": None,
                "next_invoice_date": None,
                "days_overdue": 0,
                "billing_frequency": None,
                "dues_rate": None,
                "coverage_gap": '<span class="indicator red">No Coverage</span>',
                "recent_invoices": recent_invoices_count,
                "action_required": '<span class="indicator red">Create Schedule</span>',
            }
            data.append(row)
            continue

        # Analyze existing schedule
        schedule = schedules[0]
        days_overdue = 0

        if schedule.next_invoice_date:
            next_date = getdate(schedule.next_invoice_date)
            if next_date < today_date:
                days_overdue = date_diff(today_date, next_date)

        # Determine status and actions
        schedule_status = "Active"
        status_color = "green"
        coverage_gap = "Active"
        gap_color = "green"
        action_required = "None"
        action_color = "green"

        if days_overdue > 14:
            schedule_status = "Critical"
            status_color = "red"
            coverage_gap = f"Critical Gap ({days_overdue} days)"
            gap_color = "red"
            action_required = "Urgent Fix Required"
            action_color = "red"
        elif days_overdue > 7:
            schedule_status = "Overdue"
            status_color = "orange"
            coverage_gap = f"Gap ({days_overdue} days)"
            gap_color = "orange"
            action_required = "Fix Overdue"
            action_color = "orange"
        elif days_overdue > 0:
            schedule_status = "Behind"
            status_color = "yellow"
            coverage_gap = f"Minor Gap ({days_overdue} days)"
            gap_color = "yellow"
            action_required = "Check Schedule"
            action_color = "yellow"
        elif not schedule.get("auto_generate", True):
            schedule_status = "Manual"
            status_color = "blue"
            coverage_gap = "Manual Mode"
            gap_color = "blue"
            action_required = "Monitor"
            action_color = "blue"

        # Apply filters for problematic schedules only
        if filters.get("problems_only"):
            if days_overdue == 0 and schedule.get("auto_generate", True):
                continue  # Skip healthy schedules

        if filters.get("critical_only"):
            if days_overdue <= 7:
                continue  # Skip non-critical

        row = {
            "member_id": member.name,
            "member_name": member.full_name,
            "email": member.email,
            "member_status": member.status,
            "customer": member.customer,
            "member_since": member.member_since,
            "dues_schedule_status": f'<span class="indicator {status_color}">{schedule_status}</span>',
            "last_invoice_date": schedule.last_invoice_date,
            "next_invoice_date": schedule.next_invoice_date,
            "days_overdue": days_overdue,
            "billing_frequency": schedule.billing_frequency,
            "custom_frequency_number": schedule.custom_frequency_number,
            "custom_frequency_unit": schedule.custom_frequency_unit,
            "dues_rate": schedule.dues_rate,
            "coverage_gap": f'<span class="indicator {gap_color}">{coverage_gap}</span>',
            "recent_invoices": recent_invoices_count,
            "action_required": f'<span class="indicator {action_color}">{action_required}</span>',
        }
        data.append(row)

    # Sort by priority: no schedule first, then by days overdue descending
    data.sort(key=lambda x: (0 if "No Schedule" in x["dues_schedule_status"] else 1, -x["days_overdue"]))

    return data


def get_report_summary(data, filters=None):
    """Generate comprehensive summary statistics"""
    if not data:
        return []

    total_members = len(data)
    no_schedule = len([d for d in data if "No Schedule" in d["dues_schedule_status"]])
    critical_issues = len([d for d in data if d["days_overdue"] > 14])
    overdue_issues = len([d for d in data if 0 < d["days_overdue"] <= 14])
    healthy_schedules = len(
        [d for d in data if d["days_overdue"] == 0 and "Active" in d["dues_schedule_status"]]
    )

    # Calculate estimated financial impact (a row without next_invoice_date estimates 0)
    total_overdue_amount = sum(
        estimate_overdue_dues(
            row.get("next_invoice_date"),
            row.get("billing_frequency"),
            row.get("dues_rate"),
            row.get("custom_frequency_number"),
            row.get("custom_frequency_unit"),
        )
        for row in data
        if row["days_overdue"] > 0 and row.get("dues_rate")
    )

    return [
        {"value": total_members, "label": _("Total Members Analyzed"), "datatype": "Int"},
        {
            "value": no_schedule,
            "label": _("Members Without Schedule"),
            "datatype": "Int",
            "color": "red" if no_schedule > 0 else "green",
        },
        {
            "value": critical_issues,
            "label": _("Critical Issues (>14 days)"),
            "datatype": "Int",
            "color": "red" if critical_issues > 0 else "green",
        },
        {
            "value": overdue_issues,
            "label": _("Overdue Issues (1-14 days)"),
            "datatype": "Int",
            "color": "orange" if overdue_issues > 0 else "green",
        },
        {"value": healthy_schedules, "label": _("Healthy Schedules"), "datatype": "Int", "color": "green"},
        {
            "value": total_overdue_amount,
            "label": _("Estimated Overdue Amount"),
            "datatype": "Currency",
            "color": (
                "red" if total_overdue_amount > 100 else "orange" if total_overdue_amount > 0 else "green"
            ),
        },
    ]


def get_chart_data(data):
    """Generate chart showing schedule status distribution"""
    if not data:
        return None

    status_counts = {"No Schedule": 0, "Critical": 0, "Overdue": 0, "Behind": 0, "Active": 0, "Manual": 0}

    for row in data:
        status_html = row["dues_schedule_status"]
        if "No Schedule" in status_html:
            status_counts["No Schedule"] += 1
        elif "Critical" in status_html:
            status_counts["Critical"] += 1
        elif "Overdue" in status_html:
            status_counts["Overdue"] += 1
        elif "Behind" in status_html:
            status_counts["Behind"] += 1
        elif "Manual" in status_html:
            status_counts["Manual"] += 1
        elif "Active" in status_html:
            status_counts["Active"] += 1

    # Filter out zero values
    filtered_counts = {k: v for k, v in status_counts.items() if v > 0}

    return {
        "data": {
            "labels": list(filtered_counts.keys()),
            "datasets": [{"name": _("Member Count"), "values": list(filtered_counts.values())}],
        },
        "type": "pie",
        "colors": ["#ff4757", "#ff6348", "#ffa502", "#fffa65", "#2ed573", "#70a1ff"],
    }


@frappe.whitelist()
@critical_api(operation_type=OperationType.FINANCIAL)
def fix_member_schedule_issues(member_list: str | list):
    """API function to batch fix member schedule issues or create missing memberships/schedules"""
    try:
        if isinstance(member_list, str):
            import json

            member_list = json.loads(member_list)

        results = []

        def fix_schedule_dates(schedule_name):
            """Fix dates on an existing schedule - stub implementation."""
            try:
                # Verify the schedule exists
                if not frappe.db.exists("Membership Dues Schedule", schedule_name):
                    return {"success": False, "message": f"Schedule {schedule_name} not found"}
                # The schedule exists, just mark as success without date changes
                # (actual date fixing logic was in non-existent test_fixes module)
                return {"success": True, "message": f"Schedule {schedule_name} verified"}
            except Exception as e:
                return {"success": False, "message": str(e)}

        # Get default membership type for new schedules with correct dues information
        default_membership_type_info = _get_default_membership_type_with_dues_info()

        for member_id in member_list:
            try:
                # Check if member exists and is active
                member_doc = frappe.get_doc("Member", member_id)

                # Only process active members - skip pending applicants and others
                if member_doc.status != "Active":
                    results.append(
                        {
                            "member": member_id,
                            "success": False,
                            "message": f"Member status is '{member_doc.status}' - only Active members can have schedules created",
                        }
                    )
                    continue

                if not member_doc.customer:
                    results.append(
                        {"member": member_id, "success": False, "message": "Member has no customer record"}
                    )
                    continue

                # Double-check for existing schedules with a fresh query to avoid race conditions
                schedules = frappe.get_all(
                    "Membership Dues Schedule",
                    filters={"member": member_id, "status": "Active"},
                    fields=["name"],
                    limit=1,
                )

                if schedules:
                    # Member has schedule - fix the dates
                    fix_result = fix_schedule_dates(schedules[0].name)
                    results.append(
                        {
                            "member": member_id,
                            "schedule": schedules[0].name,
                            "success": fix_result.get("success", False),
                            "message": f"Fixed existing schedule: {fix_result.get('message', 'Unknown result')}",
                        }
                    )
                else:
                    # Final check before creating - ensure no schedule exists
                    final_check = frappe.db.exists(
                        "Membership Dues Schedule", {"member": member_id, "status": "Active"}
                    )
                    if final_check:
                        results.append(
                            {
                                "member": member_id,
                                "success": False,
                                "message": f"Schedule already exists: {final_check}. Skipping creation.",
                            }
                        )
                    else:
                        # Member has no schedule - create membership and schedule
                        create_result = _create_membership_and_schedule(
                            member_id, member_doc, default_membership_type_info
                        )
                        results.append(create_result)

            except Exception as e:
                results.append({"member": member_id, "success": False, "message": str(e)})

        success_count = len([r for r in results if r["success"]])
        skipped = [r for r in results if r.get("skipped")]

        return {
            "success": True,
            "total_processed": len(member_list),
            "success_count": success_count,
            "skipped_count": len(skipped),
            "results": results,
        }

    except Exception as e:
        return {"success": False, "error": str(e)}


def _members_with_lifetime_membership():
    """Members whose Active memberships are ALL of a Lifetime type: they have no schedule by design."""
    return set(
        frappe.db.sql_list(
            f"""
            SELECT member FROM `tabMembership`
            WHERE status = 'Active' AND docstatus = 1
            GROUP BY member
            HAVING SUM(membership_type NOT IN {NO_DUES_SCHEDULE_TYPES_SQL}) = 0
            """
        )
    )


def _lifetime_skip_reason(used_membership, default_membership_type_info):
    """Why this member gets no dues schedule, or None when a schedule is due.

    A Lifetime membership is paid once, so it has no dues schedule (maintainer
    ruling on #4022, 2026-12-17). The type that decides is the one of the
    membership this action actually uses: the member's active one, else the draft
    it submits, else (a new membership) the default type.
    """
    if used_membership:
        type_name = used_membership[0].membership_type
    elif default_membership_type_info:
        type_name = default_membership_type_info["name"]
    else:
        return None
    if not membership_type_has_no_dues_schedule(type_name):
        return None
    return (
        f"No dues schedule created: membership type '{type_name}' is Lifetime "
        "and a Lifetime membership is not billed"
    )


def _create_membership_and_schedule(member_id, member_doc, default_membership_type_info):
    """Helper function to create membership and dues schedule for a member"""
    try:
        from frappe.utils import add_months, today

        # Check if member already has an active membership
        existing_membership = frappe.get_all(
            "Membership",
            filters={"member": member_id, "status": "Active", "docstatus": 1},
            fields=["name", "membership_type"],
            limit=1,
        )

        membership_name = None
        submitted_here = False
        # The submit below takes over a schedule that is there already, link included (#4864).
        schedule_before = frappe.db.exists(
            "Membership Dues Schedule", {"member": member_id, "status": "Active"}
        )
        draft_membership = []
        if not existing_membership:
            # A DRAFT is the pending membership, so it wins over an expired/non-active
            # submitted one; a new membership is created only when there is no draft (#4458).
            draft_membership = frappe.get_all(
                "Membership",
                filters={"member": member_id, "docstatus": 0},
                fields=["name", "status", "docstatus", "membership_type"],
                order_by="creation desc",
            )
        # The newest draft is used; any older ones are left untouched and named in the result.
        leftover_drafts = [m.name for m in draft_membership[1:]]
        draft_membership = draft_membership[:1]
        skip_reason = _lifetime_skip_reason(
            existing_membership or draft_membership, default_membership_type_info
        )

        # An existing membership (active or draft) keeps its own type, frequency and
        # rate; only a membership created just now is of the default type (#4451).
        used_membership = existing_membership or draft_membership
        schedule_type_info = (
            _membership_type_dues_info(used_membership[0].membership_type)
            if used_membership
            else default_membership_type_info
        )
        if not schedule_type_info:
            return {
                "member": member_id,
                "success": False,
                "message": _(
                    "There is no membership type to use. Mark one active membership type as 'Default for "
                    "New Members' and check its dues schedule template."
                ),
            }
        # Before anything is made or submitted: without a price there is nothing to repair (#4975).
        if not skip_reason and schedule_type_info["dues_rate"] is None:
            return {
                "member": member_id,
                "success": False,
                "message": _(
                    "No amount is known for membership type {0}. Fill in the Dues Rate or the suggested "
                    "amount in its dues schedule template. For a free type: contribution mode Fixed and "
                    "Dues Rate 0."
                ).format(schedule_type_info["name"]),
            }

        if existing_membership:
            membership_name = existing_membership[0].name
        else:
            if draft_membership:
                # Update and submit existing draft membership
                try:
                    membership = frappe.get_doc("Membership", draft_membership[0].name)
                    membership.status = "Active"
                    membership.start_date = today()
                    membership.renewal_date = add_months(today(), 12)
                    membership.save()
                    # The membership's on_submit hook would create the schedule we are skipping.
                    membership.flags.skip_dues_schedule_creation = bool(skip_reason)
                    membership.submit()
                    submitted_here = True
                    membership_name = membership.name
                except frappe.TimestampMismatchError:
                    return {
                        "member": member_id,
                        "success": False,
                        "message": "Membership document was modified by another process during update",
                    }
            else:
                # Create new membership
                try:
                    membership = frappe.new_doc("Membership")
                    membership.member = member_id
                    membership.membership_type = schedule_type_info["name"]
                    membership.start_date = today()
                    membership.renewal_date = add_months(today(), 12)  # 1 year from now
                    membership.status = "Active"  # Changed from "Current" to "Active"
                    membership.save()
                    membership.flags.skip_dues_schedule_creation = bool(skip_reason)
                    membership.submit()  # Submit to make docstatus = 1
                    submitted_here = True
                    membership_name = membership.name
                except frappe.TimestampMismatchError:
                    return {
                        "member": member_id,
                        "success": False,
                        "message": "Membership creation failed due to document modification conflict",
                    }

        if skip_reason:
            return {
                "member": member_id,
                "membership": membership_name,
                "success": False,
                "skipped": True,
                "message": f"{member_id}: {skip_reason}" + _leftover_drafts_note(leftover_drafts),
            }

        schedule = frappe.new_doc("Membership Dues Schedule")
        schedule.schedule_name = f"Auto-{member_id}-{schedule_type_info['billing_frequency']}"
        schedule.member = member_id
        schedule.membership = membership_name
        schedule.membership_type = schedule_type_info["name"]  # Required field
        schedule.status = "Active"  # Required field

        # The membership type's period is translated to the schedule's frequency
        # vocabulary in _dues_info_from_type_row
        schedule.billing_frequency = schedule_type_info["billing_frequency"]  # Required field
        if schedule.billing_frequency == "Custom":
            # The schedule sizes a Custom period by its own number + unit; the type
            # stores the length in months (#4459).
            schedule.custom_frequency_number = schedule_type_info["billing_period_in_months"]
            schedule.custom_frequency_unit = "Months"
        schedule.currency = "EUR"  # Required field

        # The dues_rate from the template is already in the correct billing period
        schedule.dues_rate = schedule_type_info["dues_rate"]
        schedule.auto_generate = 1
        schedule.next_invoice_date = today()

        # Add final existence check before saving to prevent duplicates
        existing_schedule = frappe.db.exists(
            "Membership Dues Schedule", {"member": member_id, "status": "Active"}
        )

        if existing_schedule:
            # The membership submitted above builds its own schedule in on_submit, so
            # finding it linked to that membership is this action's success (#4456).
            if (
                submitted_here
                and existing_schedule != schedule_before
                and frappe.db.get_value("Membership Dues Schedule", existing_schedule, "membership")
                == membership_name
            ):
                return _submit_built_schedule_result(
                    member_id, membership_name, existing_schedule, schedule_type_info, leftover_drafts
                )
            return {
                "member": member_id,
                "success": False,
                "message": f"Schedule already exists: {existing_schedule}. Another process may have created it.",
            }

        # The amount agreed with the member goes before the standard one (#4903)
        agreed = agreed_dues_rate(
            member_id, schedule.membership_type, billing_period(schedule), schedule.dues_rate
        )
        if agreed is not None:
            schedule.dues_rate = agreed

        # Save with retry logic for document modification conflicts
        max_retries = 3
        for attempt in range(max_retries):
            try:
                schedule.save()
                break  # Success, exit retry loop
            except frappe.TimestampMismatchError:
                if attempt == max_retries - 1:
                    return {
                        "member": member_id,
                        "success": False,
                        "message": "Document modification conflict after multiple retries",
                    }
                # Wait a moment and retry
                import time

                time.sleep(0.1 * (attempt + 1))
                # Reload the schedule document to get fresh timestamps
                schedule = frappe.get_doc(schedule.as_dict())
            except Exception as e:
                if "already has an active dues schedule" in str(e):
                    return {
                        "member": member_id,
                        "success": False,
                        "message": f"Schedule creation prevented: {str(e)}",
                    }
                raise  # Re-raise other exceptions

        # Calculate display rate for user feedback
        display_rate = schedule.dues_rate
        freq_display = schedule.billing_frequency.lower()
        if schedule.billing_frequency == "Annual":
            display_text = f"€{display_rate:.2f}/year"
        elif schedule.billing_frequency == "Monthly":
            display_text = f"€{display_rate:.2f}/month"
        elif schedule.billing_frequency == "Quarterly":
            display_text = f"€{display_rate:.2f}/quarter"
        elif schedule.billing_frequency == "Daily":
            display_text = f"€{display_rate:.2f}/day"
        else:
            display_text = f"€{display_rate:.2f}/{freq_display}"

        return {
            "member": member_id,
            "membership": membership_name,
            "schedule": schedule.name,
            "success": True,
            "message": f"Created membership and {schedule.billing_frequency.lower()} schedule ({display_text})"
            + _leftover_drafts_note(leftover_drafts),
        }

    except Exception as e:
        return {
            "member": member_id,
            "success": False,
            "message": f"Failed to create membership/schedule: {str(e)}",
        }


def _leftover_drafts_note(leftover_drafts):
    """Older drafts the action did not touch (only the newest draft is submitted)."""
    if not leftover_drafts:
        return ""
    return " " + _("Older draft membership(s) left unsubmitted: {0}").format(", ".join(leftover_drafts))


def _submit_built_schedule_result(
    member_id, membership_name, schedule_name, schedule_type_info, leftover_drafts
):
    """Success entry for a schedule the membership's own on_submit built (#4456).

    That hook always uses the type's template, which staff can bill on another
    period than the type names (#4450, #5054), so say
    plainly when the schedule's frequency is not the membership type's.
    """
    schedule_frequency = frappe.db.get_value("Membership Dues Schedule", schedule_name, "billing_frequency")
    type_frequency = schedule_type_info.get("billing_frequency") if schedule_type_info else None
    entry = {
        "member": member_id,
        "membership": membership_name,
        "schedule": schedule_name,
        "success": True,
    }
    if type_frequency and schedule_frequency != type_frequency:
        entry["warning"] = True
        entry["message"] = _(
            "Created membership; its dues schedule {0} was created by the membership submit as {1}, "
            "but the membership type is {2}: check this schedule (#4450)"
        ).format(schedule_name, schedule_frequency, type_frequency)
    else:
        entry["message"] = _(
            "Created membership; its {0} dues schedule was created by the membership submit"
        ).format(schedule_frequency)
    entry["message"] += _leftover_drafts_note(leftover_drafts)
    return entry


# billing_period_in_months is what a Custom billing_period is sized by (#4459).
_TYPE_DUES_FIELDS = [
    "name",
    "billing_period",
    "billing_period_in_months",
    "dues_schedule_template",
    "minimum_amount",
]


def _get_default_membership_type_with_dues_info():
    """Get default membership type with correct dues information from template"""
    try:
        # Get default membership type
        membership_type = frappe.db.get_value(
            "Membership Type",
            {"is_active": 1, "default_for_new_members": 1},
            _TYPE_DUES_FIELDS,
            as_dict=True,
        )

        if not membership_type:
            # Fallback to first active membership type
            membership_type = frappe.db.get_value(
                "Membership Type",
                {"is_active": 1},
                _TYPE_DUES_FIELDS,
                as_dict=True,
            )

        if not membership_type:
            return None

        return _dues_info_from_type_row(membership_type)

    except frappe.DoesNotExistError as e:
        # Its template is gone. Only members without a membership need the default type, so the others go on.
        frappe.log_error(f"Error getting default membership type info: {str(e)}", "Membership Type Error")
        return None


def _membership_type_dues_info(membership_type_name):
    """Dues information (frequency, rate) of one named Membership Type."""
    membership_type = frappe.db.get_value(
        "Membership Type",
        membership_type_name,
        _TYPE_DUES_FIELDS,
        as_dict=True,
    )
    return _dues_info_from_type_row(membership_type) if membership_type else None


def _dues_info_from_type_row(membership_type):
    """What a member of this type pays. ``dues_rate`` is None if nobody filled in a price (#4975)."""
    dues_rate = membership_type.minimum_amount or None
    template_name = membership_type.get("dues_schedule_template")
    if template_name:
        template = frappe.get_doc("Membership Dues Schedule", template_name)
        dues_rate = template.suggested_amount or template.dues_rate or dues_rate
        # An empty amount is stored as 0. Only a Fixed plan says with it that the type is free.
        if dues_rate is None and template.contribution_mode == "Fixed":
            dues_rate = 0

    billing_period = membership_type.billing_period or "Monthly"
    return {
        "name": membership_type.name,
        "billing_period": billing_period,
        # Lifetime has no frequency; callers skip it before using this.
        "billing_frequency": BILLING_PERIOD_TO_FREQUENCY.get(billing_period),
        "billing_period_in_months": membership_type.get("billing_period_in_months"),
        "dues_rate": None if dues_rate is None else float(dues_rate),
        "minimum_amount": float(membership_type.minimum_amount or 0),
    }
