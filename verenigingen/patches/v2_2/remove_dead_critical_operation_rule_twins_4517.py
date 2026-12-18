# Copyright (c) 2026, Vegan Netwerk Nederland
# License: MIT

"""
Remove the Critical Operation Rule twins that 12 shipped fixture rows left on sites (#4517).

Twelve fixture rows had a `name` (underscored) that differed from their `operation_name`
(dotted `verenigingen.*`). `bench migrate` imports a fixture row under its `name`
(frappe.utils.fixtures.sync_fixtures, in_import keeps the given name), while
`setup_critical_operation_rules()` (after_install) inserts it and autoname
`field:operation_name` renames it to the dotted form, and its exists-check on the fixture
NAME never sees that. A site that ran both holds two rows per operation.

Maintainer ruling on #4517 (option A):
  * 10 operations name functions that no longer exist: BOTH rows go (the fixture rows are
    removed in the same change, and the removal gate (#4523) wants both forms listed).
  * 2 operations are live (`get_metrics_for_zabbix`, `execute_safe_termination`): the dotted
    row is the one the rate-limit path reads (`rate_limit_engine._get_cor_config` filters on
    `operation_name`), so it stays and the fixture row is renamed to it. Each also keeps a
    bare-function-name row (name == operation_name), which the critical gate reads; those are
    separate shipped rules, not twins, and are NOT touched here. For `execute_safe_termination`
    the only twin is the underscore-named row. `get_metrics_for_zabbix` had no twin: its bare
    row was what sync_fixtures made of the shipped row, and a shipped bare row now keeps it.

Whether a deleted live twin carried different tuning than the kept dotted row is printed,
never silently dropped (the measurement on #4517 found them identical).

COR is excluded from the `fixtures` hook, so removing fixture rows prunes nothing on
existing sites; this patch does. No explicit commit: the patch runner commits, and a commit
here would escape the test transaction that exercises this module.
"""

import frappe

DEAD_RULES = [
    # Dead operations (function and module gone): both forms of each row.
    "verenigingen.utils.debug.cancel_orphaned_gl_entries.cancel_orphaned_gl_entries",
    "verenigingen_utils_debug_cancel_orphaned_gl_entries_cancel_orphaned_gl_entries",
    "verenigingen.utils.mollie_subscription_manager.cancel_mollie_subscription",
    "verenigingen_utils_mollie_subscription_manager_cancel_mollie_subscription",
    "verenigingen.utils.remove_test_members.bulk_delete_members",
    "verenigingen_utils_remove_test_members_bulk_delete_members",
    "verenigingen.utils.services.sepa_service.cancel_mandate_via_service",
    "verenigingen_utils_services_sepa_service_cancel_mandate_via_service",
    "verenigingen.api.simple_payment_history_check.fix_missing_payment_history",
    "verenigingen_api_simple_payment_history_check_fix_missing_payment_history",
    "verenigingen.utils.fix_missing_payment_history.fix_missing_payment_history",
    "verenigingen_utils_fix_missing_payment_history_fix_missing_payment_history",
    "verenigingen.utils.debug.test_payment_api_fix.test_payment_api_fix",
    "verenigingen_utils_debug_test_payment_api_fix_test_payment_api_fix",
    "verenigingen.e_boekhouden.utils.eboekhouden_gl_sync.cleanup_cancelled_payment_gl_entries",
    "verenigingen_e_boekhouden_utils_eboekhouden_gl_sync_cleanup_cancelled_payment_gl_entries",
    "verenigingen.utils.fix_sepa_database_issues.run_all_sepa_fixes",
    "verenigingen_utils_fix_sepa_database_issues_run_all_sepa_fixes",
    "verenigingen.utils.verenigingen_app_request.cancel_request",
    "verenigingen_utils_verenigingen_app_request_cancel_request",
    # Live operations: ONLY the twin that is not the kept dotted row.
    "verenigingen_api_termination_api_execute_safe_termination",
]

KEPT_DOTTED_ROWS = {
    "verenigingen_api_termination_api_execute_safe_termination": "verenigingen.api.termination_api.execute_safe_termination",
}

COMPARED_FIELDS = (
    "enabled",
    "security_level",
    "required_roles",
    "rate_limit_calls",
    "rate_limit_period_seconds",
    "rate_limit_scope",
)


def execute():
    if not frappe.db.exists("DocType", "Critical Operation Rule"):
        return

    for name in DEAD_RULES:
        if not frappe.db.exists("Critical Operation Rule", name):
            continue
        kept = KEPT_DOTTED_ROWS.get(name)
        if kept and not _tuning_check_allows_delete(name, kept):
            continue
        frappe.delete_doc("Critical Operation Rule", name, ignore_permissions=True, force=True)


def _tuning_check_allows_delete(twin_name, kept_name):
    """Print how the twin about to go compares with the dotted row that stays.

    False when there is no dotted row yet: the twin is then the site's only copy (it may
    carry tuning), so it is left in place and said so; sync_fixtures creates the dotted row
    right after the patches, which puts the site back where it was, not worse."""
    if not frappe.db.exists("Critical Operation Rule", kept_name):
        print(f"#4517: keeping {twin_name!r}; the dotted row {kept_name!r} does not exist on this site")
        return False
    twin = frappe.db.get_value("Critical Operation Rule", twin_name, list(COMPARED_FIELDS), as_dict=True)
    kept = frappe.db.get_value("Critical Operation Rule", kept_name, list(COMPARED_FIELDS), as_dict=True)
    differing = {f: (twin[f], kept[f]) for f in COMPARED_FIELDS if twin[f] != kept[f]}
    if differing:
        print(
            f"#4517: dropping {twin_name!r}; it differed from kept {kept_name!r} on (twin, kept): {differing}"
        )
    else:
        print(f"#4517: dropping {twin_name!r}; identical tuning to kept {kept_name!r}")
    return True
