# Copyright (c) 2025, Verenigingen and contributors
# For license information, please see license.txt

import frappe

# (upper bound inclusive, label); ages above the last bound fall into "68+".
AGE_BANDS = (
    (17, "Under 18"),
    (22, "18-22"),
    (27, "23-27"),
    (32, "28-32"),
    (37, "33-37"),
    (42, "38-42"),
    (47, "43-47"),
    (52, "48-52"),
    (57, "53-57"),
    (62, "58-62"),
    (67, "63-67"),
)
TOP_BAND = "68+"
UNKNOWN_BAND = "Unknown"


def execute(filters=None):
    from verenigingen.utils.validation_utilities import QueryBuilder

    columns = [
        {"fieldname": "age_group", "label": "Age Group", "fieldtype": "Data", "width": 120},
        {"fieldname": "count", "label": "Count", "fieldtype": "Int", "width": 100},
    ]

    # Get standardized status filtering for active members
    status_config = QueryBuilder.DOCTYPE_STATUS_CONFIG.get("Member", {})
    active_values = status_config.get("active_values", ["Active"])

    # Bucket from birth_date, not the denormalised Member.age column: that column
    # is refreshed only on save and lags by a year for about half the members (#658).
    # One query; the arithmetic is the canonical owner's, on the site clock (#672).
    birth_dates = frappe.get_all("Member", filters={"status": ["in", active_values]}, pluck="birth_date")

    counts = {}
    for birth_date in birth_dates:
        band = _age_band(birth_date)
        counts[band] = counts.get(band, 0) + 1

    order = [label for _, label in AGE_BANDS] + [TOP_BAND, UNKNOWN_BAND]
    data = [{"age_group": band, "count": counts[band]} for band in order if band in counts]

    return columns, data


def _age_band(birth_date):
    from verenigingen.services.member.utils.member_age_service import calculate_member_age

    age = calculate_member_age(birth_date) if birth_date else None
    if age is None or age < 0:
        return UNKNOWN_BAND
    for upper_bound, label in AGE_BANDS:
        if age <= upper_bound:
            return label
    return TOP_BAND
