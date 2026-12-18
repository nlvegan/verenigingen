"""Make the standard doc-file the content of the dashboards, charts and workspaces that
``fixtures/{dashboard,dashboard_chart,workspace}.json`` used to duplicate (#3601).

Maintainer ruling 2026-12-03: the doc-file wins. The fixture copies are gone, but every existing
site still holds the fixture copy's values (``is_standard=0``, the Workspace's ``module_onboarding``),
and an ordinary doc sync would leave them: it only re-imports a file whose hash or ``modified`` moved,
and the doc-files' stamps equal the fixtures'. So re-import the doc-files once, unconditionally.
Idempotent: a forced import of the same file writes the same row.
"""

import os

import frappe
from frappe.modules.import_file import import_file_by_path

# (module folder, doctype folder, record folder), relative to the app package
DOC_FILES = (
    ("verenigingen_payments", "verenigingen_payments_dashboard", "member_payment_development"),
    ("verenigingen", "dashboard_chart", "member_count_by_chapter"),
    ("verenigingen", "dashboard_chart", "member_count_trends"),
    ("verenigingen", "dashboard_chart", "members_with_outstanding_invoices"),
    ("verenigingen", "dashboard_chart", "member_pronoun_distribution"),
    ("verenigingen", "workspace", "verenigingen"),
    ("verenigingen_payments", "workspace", "verenigingen_payments"),
    ("e_boekhouden", "workspace", "e_boekhouden"),
)


def execute():
    app_dir = frappe.get_app_path("verenigingen")
    for module, kind, record in DOC_FILES:
        path = os.path.join(app_dir, module, kind, record, record + ".json")
        import_file_by_path(path, force=True)
