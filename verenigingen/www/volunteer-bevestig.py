"""Confirm page of a dormant volunteer's re-application. A GET only renders a button; the POST confirms."""

import frappe
from frappe import _


def get_context(context):
    # No confirm logic and no DB write here: mail scanners and link previewers issue GETs.
    context.no_cache = 1
    context.show_sidebar = False
    context.title = _("Confirm your volunteer application")
    context.request_name = frappe.form_dict.get("request") or ""
    context.token = frappe.form_dict.get("token") or ""
    return context
