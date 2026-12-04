"""Make Dutch the site language so Guests on /word-lid get nl.csv (#3586, maintainer ruling 2026-12-04).

Frappe ships Dutch disabled (`nl,Nederlands,0`) and System Settings.language is `en`, so a Guest's
get_language() (form _lang -> preferred_language cookie -> Accept-Language among ENABLED languages ->
System Settings.language) always resolved to `en`: the Dutch rows were unreachable.

This enables the `nl` Language row and sets System Settings.language to `nl`. The desk default for users
without their own language becomes Dutch too (accepted in the ruling). A site whose language an admin
already set to something other than `en` is left alone. Idempotent.
"""

import frappe

LANGUAGE = "nl"


def execute():
    if frappe.db.exists("Language", LANGUAGE):
        frappe.db.set_value("Language", LANGUAGE, "enabled", 1, update_modified=False)
    else:
        return

    if (frappe.db.get_single_value("System Settings", "language") or "en") == "en":
        frappe.db.set_single_value("System Settings", "language", LANGUAGE)

    frappe.clear_cache()
