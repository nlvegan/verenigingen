# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule rows of the debug, self-test and one-off fix endpoints that were
deleted from the app.

Critical Operation Rule is excluded from the `fixtures` hook, so dropping the rows from the
fixture files does not prune sites that already imported them. The rule name equals the bare
function name (autoname `field:operation_name`); `fix_stuck_dues_schedule_diagnose_stuck_schedule`,
`api_diagnose_stuck_schedule` and the two `ponto_api_debug_*` names are the module-prefixed and
`api_`-prefixed variants the rate-limit engine also looks up.

Exact-name deletes only, no LIKE, so a live rule can never be matched. `validate_migration_data` is
deliberately NOT listed: the endpoint of that name in `eboekhouden_enhanced_migration` still exists
and still uses its rule.

No explicit commit: the patch runner commits, and a commit here would escape the test
transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    "api_diagnose_stuck_schedule",
    "classify_all_api_endpoints",
    "cleanup_orphaned_member_references",
    "cleanup_test_data",
    "debug_application_eligibility",
    "debug_breadcrumb_detailed",
    "debug_button_conditions",
    "debug_coverage_analysis",
    "debug_coverage_analysis_original",
    "debug_coverage_fields",
    "debug_duplicates",
    "debug_import",
    "debug_member_id_assignment",
    "debug_member_status",
    "debug_member_user_link",
    "debug_single_mutation",
    "debug_team_assignments",
    "debug_workspace_breadcrumb",
    "debug_workspace_doctype_mapping",
    "diagnose_stuck_schedule",
    "estimate_migration_chunks",
    "fix_account_groups",
    "fix_account_types",
    "fix_all_missing_assignment_history",
    "fix_bank_account_mappings",
    "fix_btw_installation",
    "fix_crediteuren_accounts",
    "fix_existing_employee_user_links",
    "fix_expense_approver_issues",
    "fix_missing_assignment_history",
    "fix_specific_member_sepa_mandate",
    "fix_stuck_dues_schedule_diagnose_stuck_schedule",
    "fix_workspace_order",
    "generate_migration_report",
    "get_implementation_code",
    "get_migration_audit_details",
    "get_migration_audit_summary",
    "get_migration_performance_report",
    "get_migration_recovery_report",
    "get_payment_link_details",
    "get_validation_schemas",
    "manual_cache_invalidation",
    "ponto_api_debug_get_payment_link_details",
    "ponto_api_debug_test_mtls_connection",
    "record_sepa_operation",
    "run_termination_diagnostics",
    "simulate_auto_creation",
    "simulate_execution",
    "test_address_formatting",
    "test_alert_system",
    "test_amendment_filtering",
    "test_auto_creation_conditions",
    "test_automatic_fee_history_update",
    "test_bank_details_debug",
    "test_batch_scheduler_config",
    "test_customer_eligibility",
    "test_dashboard_api",
    "test_document_links",
    "test_dues_schedule_query",
    "test_dutch_name_formatting",
    "test_email_template",
    "test_enhancements",
    "test_event_system",
    "test_fee_history_functionality",
    "test_group_mappings",
    "test_mandate_notification",
    "test_member_form_functionality",
    "test_member_history_refresh",
    "test_membership_application",
    "test_mtls_connection",
    "test_notification_system",
    "test_owl_theme_integration",
    "test_sepa_notification_system",
    "test_sepa_zabbix_integration",
    "test_stock_reconciliation",
    "test_team_member_access",
    "test_tegenrekening_mapping",
    "test_webhook_signature_verification",
    "validate_chapter_board_schema_fixes",
    "validate_data_with_schema",
    "warm_cache_manually",
]


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if frappe.db.exists("Critical Operation Rule", name):
            frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)
