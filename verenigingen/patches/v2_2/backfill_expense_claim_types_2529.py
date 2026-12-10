"""Give every pre-existing Expense Category its same-named Expense Claim Type (#2529).

New categories get a type on insert; categories created before that fix have none, so they
were not selectable on the desk Expense Claim until a portal submit created the type.
Idempotent: an existing type, hand-made or not, is left untouched. No explicit commit: the
patch runner commits.
"""

import frappe

from verenigingen.services.volunteer.volunteer_expense_setup import ensure_expense_claim_type_for_category


def execute():
    for category in frappe.get_all("Expense Category", pluck="name"):
        ensure_expense_claim_type_for_category(category)
