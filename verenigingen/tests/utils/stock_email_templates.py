"""Put stock Email Templates back to what verenigingen/fixtures/email_template.json ships.

Tests that force-delete or overwrite fixture-shipped Email Templates must not leave
the table different for the next module in the shard (#1981, #1982): a missing row
gets recreated by setup code from a different body, and a test-authored row replaces
the shipped one. Restoring from the FIXTURE (not from a snapshot of the current DB)
means a site that is already polluted when the class starts is still healed.
"""

import json

import frappe

from verenigingen.tests.utils.paths import APP_ROOT

FIXTURE_PATH = APP_ROOT / "verenigingen" / "fixtures" / "email_template.json"
# Six stock rows are no longer fixtures (#1984: the fixture sync overwrote staff edits on every
# migrate); they are seeded create-only from this file. "Stock" still means both sources.
SEEDED_PATH = APP_ROOT / "verenigingen" / "setup" / "stock_email_templates.json"


def _load_fixture_rows():
    with open(FIXTURE_PATH, encoding="utf-8") as f:
        rows = {row["name"]: row for row in json.load(f)}
    with open(SEEDED_PATH, encoding="utf-8") as f:
        for row in json.load(f):
            rows[row["name"]] = {
                "doctype": "Email Template",
                "enabled": 1,
                "use_html": 1,
                "response": row["response_html"],
                **row,
            }
    return rows


def ensure_stock_email_template(name):
    """Insert the fixture's Email Template ``name`` unless one exists (uncommitted)."""
    if frappe.db.exists("Email Template", name):
        return
    row = {k: v for k, v in _load_fixture_rows()[name].items() if k != "modified"}
    doc = frappe.get_doc(row)
    doc.flags.ignore_links = True
    doc.insert()


def _cleanup_stock_email_templates(names):
    """For each name: delete whatever is there; re-create it from the fixture if the
    fixture ships it. Names the fixture does not ship are left deleted, so a
    test-created template cannot survive. Commits (the deletes it undoes were
    committed by the tests too, and a rollback would resurrect the pollution)."""
    fixture = _load_fixture_rows()
    for name in names:
        if frappe.db.exists("Email Template", name):
            frappe.delete_doc("Email Template", name, force=True)
        if name in fixture:
            row = {k: v for k, v in fixture[name].items() if k != "modified"}
            doc = frappe.get_doc(row)
            # Fixture import does not validate links either; some shipped rows point
            # reference_doctype at a name that is not a DocType here.
            doc.flags.ignore_links = True
            doc.insert()
    _recreate_install_seeded(names)
    frappe.db.commit()


# Rows the create-only install seeders own and no fixture ships: create_default_email_templates()
# (membership_rejection_*) and ensure_stock_email_templates() (anbi_tax_receipt, member_contact_request_received).
INSTALL_SEEDED_NAMES = frozenset(
    {
        "membership_rejection_incomplete",
        "membership_rejection_ineligible",
        "membership_rejection_duplicate",
        "anbi_tax_receipt",
        "member_contact_request_received",
    }
)


def _recreate_install_seeded(names):
    """Re-create, through the REAL install seeders, the requested rows neither source above ships.

    Those rows are seeded by install/migrate (create-only), not by a fixture, so restoring "from the
    fixture" left them deleted for the next module in the shard (#4546). The seeders only create what
    is missing, so running them is the step migrate takes and cannot overwrite a restored row. A name
    no seeder owns (a test-authored template) is left deleted and triggers nothing.
    """
    missing = [n for n in names if n in INSTALL_SEEDED_NAMES and not frappe.db.exists("Email Template", n)]
    if not missing:
        return
    from verenigingen.api.membership_email_templates import create_default_email_templates
    from verenigingen.setup.stock_email_templates_setup import ensure_stock_email_templates

    # create_default_email_templates sits behind a permission gate; the caller's session is not
    # ours to rely on (a class cleanup can run as Guest), so seed as Administrator and put it back.
    previous_user = frappe.session.user
    frappe.set_user("Administrator")
    try:
        create_default_email_templates()
        ensure_stock_email_templates()
    finally:
        frappe.set_user(previous_user)
