"""Shared once-per-day Error Log for MijnRood services (#3391, #3431)."""

import frappe
from frappe.utils import today


def log_error_once_per_day(title: str, message: str) -> None:
    """Error Log with this exact title unless one was already written today.

    Error Log is MyISAM, so the row survives a savepoint rollback, and its own rows are the dedup
    record. Deliberately NOT wrapped in try/except: if the Error Log write itself fails the caller
    aborts loudly rather than skipping silently.
    """
    if frappe.db.exists("Error Log", {"method": title, "creation": (">=", today())}):
        return
    frappe.log_error(title=title, message=message)
