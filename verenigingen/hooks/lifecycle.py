# verenigingen/hooks/lifecycle.py
"""Application lifecycle hooks: install, migrate, tests, auth.

These hooks are called at specific points in the application lifecycle:
- after_install: After app is first installed on a site
- after_migrate: After database migrations complete
- before_tests: Before running test suite
- on_logout: When user logs out
- on_startup: When the application starts
"""

# Run after app is first installed on a site
# Used to create initial reference data that shouldn't be overwritten by migrations
after_install = [
    "verenigingen.setup.execute_after_install",
    "verenigingen.setup.security_setup.setup_all_security",
    "verenigingen.setup.critical_operation_rules_setup.setup_critical_operation_rules",
    # Our grants on core DocTypes and Custom DocPerm hygiene -- see #1621/#1622. Replaces the
    # retired custom_docperm.json fixture, whose raw inserts hid every stock DocPerm row.
    "verenigingen.setup.custom_docperm_setup.apply_custom_permissions",
    # Raw-SQL SEPA operations tables (notification log/preferences, distributed
    # lock, rollback tracking) -- see #1510. Not DocTypes, so nothing else
    # creates them; a fresh site (every CI shard) never runs patches.txt or a
    # bare `bench migrate`, but does run after_install via `install-app`.
    "verenigingen.verenigingen_payments.utils.shared.sepa_ops_tables.ensure_sepa_ops_tables",
    # A notification key with no Email Configuration row counts as disabled, and a fresh site never
    # runs the per-key patches, so every alert would be skipped silently -- see #1959.
    "verenigingen.setup.notification_registry_setup.ensure_notification_registry_rows",
    # Dutch is the site language, so a fresh site's Guests get nl.csv too -- see #3586 (existing sites
    # get it from the set_site_language_nl_3586 patch).
    "verenigingen.setup.site_language.set_site_language_nl",
]

# Run at the end of `install-app`, AFTER sync_fixtures (frappe/installer.py: after_install hooks
# fire BEFORE the fixtures sync, after_sync after it). The webhook user's Role Profile ships as a
# fixture, so the after_install webhook-user step can never find it on a fresh site: the user is
# created with no roles and Verenigingen Payments Settings.webhook_user stays unset. That was
# harmless while get_service_user fell back to Administrator; #1876 removed the fallback, so every
# gateway webhook would refuse. `bench migrate` does not run after_sync (it has after_migrate), and a
# CI site is a fresh install that never migrates, so this is the only convergence point there for the
# membership types. The webhook user waits for the setup wizard on a fresh site (#4730): the
# setup_wizard_success hook creates it, and before_tests does on a CI site.
after_sync = [
    "verenigingen.setup.webhook_user_setup.ensure_webhook_user",
    # The default membership types need the `Verenigingen Member` Role Profile, also a fixture (#1956).
    "verenigingen.setup.ensure_default_membership_types",
]

# Run when the setup wizard finishes. On a fresh site the webhook user waits for it: an earlier
# System User makes Frappe skip the wizard's country page (#4730).
setup_wizard_success = [
    "verenigingen.setup.webhook_user_setup.ensure_webhook_user_after_wizard",
]

# Run before patches and schema sync. Records what our frozen DocTypes' JSON declares
# before sync_all replaces it, so after_migrate can tell a JSON revocation from an
# admin's grant (#1629).
before_migrate = [
    # sync_fixtures re-imports fixtures/critical_operation_rule*.json over tuned rows (#3782).
    "verenigingen.setup.critical_operation_rules_setup.snapshot_critical_operation_rules",
    "verenigingen.setup.custom_docperm_setup.snapshot_own_declared_permissions",
    # New post_model_sync patches are fragment files, not patches.txt lines (#2407). Frappe builds its
    # patch list after these hooks run, from get_patches_from_app, which this wraps.
    "verenigingen.setup.patch_fragments.install",
]

# Run at the start of `install-app`, before set_all_patches_as_completed() marks every patch done
# without running it: the patch fragments (#2407) must be in that list, or a fresh site would run
# them all on its first migrate.
before_install = [
    "verenigingen.setup.patch_fragments.install",
]

# `migrate --skip-failing` would otherwise log a failing patch as skipped and carry on. This one must
# stop the migrate: it keeps members who were never invoiced from being billed for the past (#4023),
# and a skipped run leaves the daily generation to bill them from their membership start.
never_skip_patches = [
    "verenigingen.patches.v2_2.anchor_uninvoiced_schedules_at_current_period_4023",
]

# Run after database migrations complete
# Used for schema updates, index creation, and data backfills
after_migrate = [
    # Puts tuned Critical Operation Rule rows back after sync_fixtures overwrote them (#3782).
    "verenigingen.setup.critical_operation_rules_setup.restore_site_critical_operation_rules",
    # Ensure required payment modes exist (needed for membership applications)
    "verenigingen.setup.ensure_required_payment_modes",
    # Verenigingen Settings need a Company, which a fresh install lacks (#1647): create them
    # on the first migrate after one exists. No-op once the Single is saved.
    "verenigingen.setup.ensure_default_verenigingen_settings",
    # Brand settings initialization
    "verenigingen.verenigingen.doctype.brand_settings.brand_settings.create_default_brand_settings",
    # (No membership-application workflow setup here. The native Frappe Workflow that
    # used to govern Member.application_status was removed in
    # patches/v2_2/remove_membership_application_workflow.py -- a global role list
    # cannot express "board member of THIS chapter", which is the actual approval rule.
    # Authorization lives in chapter_security.validate_application_permission_or_throw.)
    # Security framework
    "verenigingen.utils.security.setup_all_security",
    # Install-time setup skips the password policy when System Settings has no language/time zone
    # yet; this applies it on the next migrate. Idempotent, never lowers a stricter score.
    "verenigingen.setup.security_setup.setup_password_policy",
    # Database indexes
    "verenigingen.patches.v1_0.add_coverage_duplicate_check_indexes.execute",
    # Performance optimization
    "verenigingen.verenigingen.doctype.performance_optimization_setup.performance_optimization_setup.run_performance_optimization",
    # Data backfills
    "verenigingen.patches.v2_1.add_chapter_dashboard_performance_indexes.execute",
    # Sync document category options from Settings into DocField meta
    "verenigingen.utils.document_categories.sync_category_options_to_doctypes",
    # Webhook service user. Also in after_install, but that only ever fires once:
    # a site installed before this existed (or one where the install step failed --
    # execute_after_install swallows the error and prints a warning) could never
    # converge, leaving Verenigingen Payments Settings.webhook_user unset and every
    # gateway webhook refusing to run (get_service_user() has no Administrator fallback, #1876).
    # Safe to run repeatedly only because generate_webhook_user_email() is now
    # deterministic; it previously returned a deliberately-unused address, so this
    # would have minted a new user on every migrate.
    "verenigingen.setup.webhook_user_setup.ensure_webhook_user",
    # The public document creator is only ever impersonated in-process and must hold no
    # password / API key / session (#1670). Sites that created it earlier still carry them.
    "verenigingen.setup.public_document_creator_setup.harden_public_document_creator",
    # Likewise the webhook user: gateways only impersonate it in-process (#1680).
    "verenigingen.setup.webhook_user_setup.harden_webhook_user",
    # Raw-SQL SEPA operations tables -- see #1510 and the after_install entry
    # above. Also here (idempotent, IF NOT EXISTS) so an existing site that
    # was installed before this hook existed converges on the next migrate.
    "verenigingen.verenigingen_payments.utils.shared.sepa_ops_tables.ensure_sepa_ops_tables",
    # Re-derive Custom DocPerm state on every migrate: repairs sets truncated by the retired
    # fixture and makes our own DocTypes' JSON permissions win over frozen Custom DocPerm
    # rows (#1621/#1622). Last, so every role it grants to already exists.
    "verenigingen.setup.custom_docperm_setup.apply_custom_permissions",
    # A key added after a site's install has no Email Configuration row, so it counts as disabled
    # and its alerts are skipped silently (#2037, maintainer ruling 2026-11-03). Only ADDS rows:
    # existing ones, disabled included, are never touched. No save when nothing is missing.
    # (When a key IS missing the Single is saved, so a pre-existing invalid row, e.g. a bad email
    # or duplicate key, would fail that save and so the migrate; the v2_2 patch shares the risk.)
    "verenigingen.setup.notification_registry_setup.ensure_notification_registry_rows",
    # The stock Email Templates are no longer fixtures (the fixture sync overwrote staff edits on
    # every migrate, #1984); create the missing ones here. Create-only: existing rows are left alone.
    "verenigingen.setup.stock_email_templates_setup.ensure_stock_email_templates",
    # Patches rewrite config rows with raw SQL and frappe clears the cache only BEFORE them, so a
    # worker may have re-cached the pre-patch config; drop it so routing/cooldowns are not stale
    # for the 3600 s TTL (#4306). Last, so it also follows the hooks above that may save the Single.
    "verenigingen.setup.migrate_cache_setup.clear_patched_config_caches",
]

# Run before test suite executes
# Ensures ERPNext test fixtures (Company, etc.) are created before our tests run
before_tests = "verenigingen.tests.setup.before_tests"

# Run when user logs out
on_logout = "verenigingen.auth_hooks.on_logout"

# The public document creator account can never authenticate (#1670): `on_login` covers
# password / social / OTP logins, `auth_hooks` covers every request (cookie session, API key,
# bearer token).
# The webhook service user likewise (#1680).
on_login = [
    "verenigingen.setup.public_document_creator_setup.refuse_public_creator_authentication",
    "verenigingen.setup.webhook_user_setup.refuse_webhook_user_authentication",
]
auth_hooks = [
    "verenigingen.setup.public_document_creator_setup.refuse_public_creator_authentication",
    "verenigingen.setup.webhook_user_setup.refuse_webhook_user_authentication",
    # runs after the user is known; Frappe 16.61 run_doc_method 404s an unknown name (#2562 oracle)
    "verenigingen.permissions.refuse_unknown_run_doc_method_target",
]

# Run at the start of every background job (after frappe.local.job is set). Keeps a job whose
# user was deleted from recursing in _() (#1970).
before_job = ["verenigingen.utils.job_language.mark_language_resolved_for_vanished_user"]

# Run when the application starts
# Used for startup verification of critical infrastructure
on_startup = [
    "verenigingen.startup_checks.run_all_startup_checks",
]

# Boot session hooks - run when user session starts
# Note: Original hooks.py had two declarations that overwrote each other.
# Consolidated here to include both handlers.
boot_session = [
    "verenigingen.boot.boot_session",
    "verenigingen.setup.document_links.setup_custom_document_links",
]

# Note: The following hooks are DISABLED due to issues:
#
# on_session_creation: the handler was deleted (#2253). It interfered with session
# resumption and resolved the Member leniently; do not re-add it.
#
# before_request: Disabled because it was causing "User None is disabled" errors
# by interfering with Frappe's core session initialization process.
# before_request = "verenigingen.auth_hooks.validate_session_before_request"
