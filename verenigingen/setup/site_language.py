"""Make Dutch the site language (#3586): enable Language nl, and set System Settings.language to nl
unless an admin already chose a language other than en. One implementation shared by the
after_install hook (fresh sites) and the patch (existing sites). Idempotent."""

import frappe

LANGUAGE = "nl"


def set_site_language_nl():
    if not frappe.db.exists("Language", LANGUAGE):
        return

    frappe.db.set_value("Language", LANGUAGE, "enabled", 1, update_modified=False)

    if (frappe.db.get_single_value("System Settings", "language") or "en") == "en":
        frappe.db.set_single_value("System Settings", "language", LANGUAGE)

    frappe.clear_cache()
