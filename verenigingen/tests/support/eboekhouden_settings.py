"""Own the `E-Boekhouden Settings` connection fields for one test class (#4753).

Several classes planted a dummy token of their own. Two never removed it, two put back "" and left the
`***` placeholder that `if settings.api_token` reads, and one deleted whatever token the site had. With a
token stored, every later test that does not stub its fetch logs in at the real provider.

The rows are saved and put back as they are, not through `save()` or `get_password()`: token and company
are mandatory, so a save cannot restore an empty one, and a token this site cannot decrypt must survive.
"""

import frappe
from frappe.utils.password import set_encrypted_password

SETTINGS = "E-Boekhouden Settings"
_FIELDS = ("api_token", "api_url", "default_company", "source_application")
_SINGLES = "doctype=%(dt)s and field in %(fields)s"
_AUTH = "doctype=%(dt)s and name=%(dt)s and fieldname='api_token'"


def restore_eboekhouden_settings(test_class) -> None:
    """For a class whose tests write the settings themselves: the class cleanup puts back what was there."""
    args = {"dt": SETTINGS, "fields": _FIELDS}
    singles = frappe.db.sql(f"select field, value from tabSingles where {_SINGLES}", args)
    auth = frappe.db.sql(f"select password, encrypted from `__Auth` where {_AUTH}", args)
    test_class.addClassCleanup(_cleanup_eboekhouden_settings, singles, auth)


def own_eboekhouden_settings(test_class, company: str, token: str, api_url: str | None = None) -> None:
    """Pin the settings from `setUpClass`; the class cleanup puts back what was there."""
    restore_eboekhouden_settings(test_class)

    values = {"default_company": company, "api_token": "*" * len(token)}
    if api_url:
        values["api_url"] = api_url
    _create_eboekhouden_settings(values, token)


def _create_eboekhouden_settings(values, token) -> None:
    frappe.db.set_single_value(SETTINGS, values)
    set_encrypted_password(SETTINGS, SETTINGS, token, "api_token")
    # The importer under test commits and rolls back; an uncommitted pin would not survive that.
    frappe.db.commit()


def _cleanup_eboekhouden_settings(singles, auth) -> None:
    # First discard what the class left uncommitted, or the commit below keeps it (#4381).
    frappe.db.rollback()
    args = {"dt": SETTINGS, "fields": _FIELDS}
    frappe.db.sql(f"delete from tabSingles where {_SINGLES}", args)
    frappe.db.sql(f"delete from `__Auth` where {_AUTH}", args)
    for field, value in singles:
        # Another suite may have deleted the company since; a dangling link makes every later save fail.
        if field == "default_company" and value and not frappe.db.exists("Company", value):
            value = None
        frappe.db.sql(
            "insert into tabSingles (doctype, field, value) values (%s, %s, %s)", (SETTINGS, field, value)
        )
    for password, encrypted in auth:
        frappe.db.sql(
            "insert into `__Auth` (doctype, name, fieldname, password, encrypted)"
            " values (%s, %s, 'api_token', %s, %s)",
            (SETTINGS, SETTINGS, password, encrypted),
        )
    frappe.clear_document_cache(SETTINGS, SETTINGS)
    frappe.db.commit()
