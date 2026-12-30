# verenigingen/hooks/__init__.py
"""Verenigingen application hooks configuration.

This package organizes hooks by concern into focused submodules:
- apps_screen.py: Tile on the desk's Apps screen
- assets.py: CSS/JS includes
- doctypes.py: DocType JS mappings
- doc_events.py: Document event handlers
- scheduler.py: Scheduled tasks
- permissions.py: Permission queries
- fixtures.py: Fixture definitions
- portal.py: Portal configuration
- lifecycle.py: Install/migrate hooks
- whitelisted_methods.py: Overrides for whitelisted RPCs

This structure makes the configuration easier to navigate, maintain,
and test compared to a monolithic hooks.py file.
"""

# =============================================================================
# IMPORTS FROM SUBMODULES
# =============================================================================
from verenigingen.hooks.apps_screen import add_to_apps_screen
from verenigingen.hooks.assets import (
    app_include_css,
    app_include_js,
    email_css,
    web_include_css,
    web_include_js,
)
from verenigingen.hooks.doc_events import doc_events
from verenigingen.hooks.doctypes import doctype_js
from verenigingen.hooks.fixtures import fixtures
from verenigingen.hooks.lifecycle import (
    after_install,
    after_migrate,
    after_sync,
    auth_hooks,
    before_install,
    before_job,
    before_migrate,
    before_tests,
    boot_session,
    never_skip_patches,
    on_login,
    on_logout,
    on_startup,
    setup_wizard_success,
)
from verenigingen.hooks.permissions import has_permission, permission_query_conditions
from verenigingen.hooks.portal import page_renderer, update_website_context, website_route_rules
from verenigingen.hooks.scheduler import scheduler_events
from verenigingen.hooks.whitelisted_methods import override_whitelisted_methods

# =============================================================================
# APP METADATA
# =============================================================================
app_name = "verenigingen"
app_title = "Verenigingen"
app_publisher = "Verenigingen"
app_description = "Association Management"
app_icon = "octicon octicon-organization"
app_color = "blue"
app_email = "info@verenigingen.org"
app_license = "AGPL-3"

# Home page
home_page = "verenigingen"

# =============================================================================
# JINJA CONFIGURATION
# =============================================================================
jinja = {
    "methods": ["verenigingen.utils.jinja_methods"],
    "filters": ["verenigingen.utils.jinja_safe_url"],
}

# =============================================================================
# DOCTYPE CLASS OVERRIDES
# =============================================================================
override_doctype_class = {
    "Payment Entry": "verenigingen.overrides.payment_entry.PaymentEntry",
    "File": "verenigingen.overrides.file.File",
}

# =============================================================================
# CACHE KEYS THAT SURVIVE frappe.clear_cache()
# =============================================================================
# The once-a-week staff-alert claim of the department approver sync (#2663). A seat change's own
# writes (role grant, Employee/Department save) clear the whole site cache, which would
# otherwise delete the claim between two seat changes and re-alert every time.
persistent_cache_keys = ["department_approver_sync_skipped:*"]

# =============================================================================
# OUTGOING MAIL
# =============================================================================
# Decode the escaped entities in a plain-text Subject header (#2350); see the module.
make_email_body_message = ["verenigingen.utils.email_subject.decode_subject_header"]

# =============================================================================
# CLI COMMANDS
# =============================================================================
commands = [
    "verenigingen.commands.workspace.workspace",
    "verenigingen.commands.workspace_health.workspace_health",
    "verenigingen.commands.workspace_maintenance.workspace_maintenance",
]
