"""API endpoints for dashboard charts"""

import traceback
from typing import Any, Dict

import frappe
from frappe import _
from frappe.utils import date_diff, today

from verenigingen.utils.member_read_scope import member_scope_sql
from verenigingen.utils.operation_result import OperationResult
from verenigingen.utils.security.api_security_framework import OperationType, standard_api


@frappe.whitelist()
@standard_api(operation_type=OperationType.REPORTING)
def get_member_age_distribution_chart() -> OperationResult[Dict[str, Any]]:
    """
    Get member age distribution data formatted for dashboard charts
    Can be called directly from JavaScript

    Returns:
        OperationResult with chart data containing labels, datasets, and type
    """
    try:
        # Query members with birth dates and status
        scope = member_scope_sql("`tabMember`.`name`")
        members = frappe.db.sql(
            f"""
            SELECT birth_date, status
            FROM `tabMember`
            WHERE birth_date IS NOT NULL
            AND status IN ('Active', 'Pending')
            {"AND " + scope if scope else ""}
        """,
            {},
            as_dict=True,
        )

        # Age group mapping with proper ordering
        age_groups_order = [
            "Under 18",
            "18-22",
            "23-27",
            "28-32",
            "33-37",
            "38-42",
            "43-47",
            "48-52",
            "53-57",
            "58-62",
            "63-67",
            "68+",
            "Unknown",
        ]

        age_groups = {group: 0 for group in age_groups_order}

        # Calculate age and group for each member
        for member in members:
            if not member.birth_date:
                age_groups["Unknown"] += 1
                continue

            try:
                from verenigingen.utils.validation_utilities import AgeValidator

                age = int(AgeValidator.calculate_age(member.birth_date))

                if age < 18:
                    age_groups["Under 18"] += 1
                elif age <= 22:
                    age_groups["18-22"] += 1
                elif age <= 27:
                    age_groups["23-27"] += 1
                elif age <= 32:
                    age_groups["28-32"] += 1
                elif age <= 37:
                    age_groups["33-37"] += 1
                elif age <= 42:
                    age_groups["38-42"] += 1
                elif age <= 47:
                    age_groups["43-47"] += 1
                elif age <= 52:
                    age_groups["48-52"] += 1
                elif age <= 57:
                    age_groups["53-57"] += 1
                elif age <= 62:
                    age_groups["58-62"] += 1
                elif age <= 67:
                    age_groups["63-67"] += 1
                else:
                    age_groups["68+"] += 1

            except (ValueError, TypeError):
                age_groups["Unknown"] += 1

        # Filter out empty groups and maintain order
        labels = []
        values = []

        for group in age_groups_order:
            if age_groups[group] > 0:
                labels.append(group)
                values.append(age_groups[group])

        chart_data = {"labels": labels, "datasets": [{"name": _("Members"), "values": values}], "type": "bar"}

        return OperationResult.ok(
            chart_data, message=_("Member age distribution chart data retrieved successfully")
        )

    except Exception as e:
        frappe.log_error(
            f"Error generating member age distribution chart: {str(e)}\n{traceback.format_exc()}",
            "Member Age Distribution Chart Failed",
        )
        return OperationResult.fail(
            _("Failed to generate member age distribution chart"),
            errors=[str(e)],
            context={"operation": "get_member_age_distribution_chart"},
        )
