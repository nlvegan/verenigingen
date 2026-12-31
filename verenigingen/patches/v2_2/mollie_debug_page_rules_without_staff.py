"""The Mollie debug page is for administrators and the Treasurer: its Critical Operation Rules no longer name Staff.

`required_roles` on a rule is a description for the administrator, not a check (the page checks the roles itself),
and the fixture reaches a new site only. So this changes the text on existing sites and nothing else on the row,
which an operator may have tuned. Not in the list: rules whose name the Mollie payments page or the Member form
uses too. Idempotent.
"""

import frappe

from verenigingen.setup.critical_operation_rules_setup import carry_patched_values_into_snapshot

STAFF = "Verenigingen Staff"
RULES = (
    "admin_cancel_payment",
    "check_balance_transaction_status",
    "create_mandate",
    "create_test_payment",
    "debug_customer",
    "debug_mandate",
    "debug_payment",
    "debug_refund",
    "debug_subscription",
    "debug_webhook_delivery",
    "fetch_recent_for_search",
    "get_balance_info",
    "get_balance_processing_statistics",
    "list_chargebacks",
    "list_customers",
    "list_payments",
    "list_subscriptions",
    "mollie_payments_debug_get_balance_info",
    "mollie_payments_debug_get_balance_processing_statistics",
    "process_balance_date_range",
    "process_balance_historical_data",
    "process_recent_balance_transactions",
    "run_webhook_processing",
    "search_customers_by_name",
    "sync_membership_end_dates_from_mollie",
)


def execute():
    rules = frappe.get_all(
        "Critical Operation Rule", {"operation_name": ["in", RULES]}, ["name", "required_roles"]
    )
    for rule in rules:
        roles = (rule.required_roles or "").splitlines()
        if STAFF in roles:
            kept = "\n".join(role for role in roles if role != STAFF)
            frappe.db.set_value("Critical Operation Rule", rule.name, "required_roles", kept)
            # or the restore at the end of this same migrate puts the old text back
            carry_patched_values_into_snapshot(rule.name, {"required_roles": kept})
