"""One Error Log row per refused Mollie object with a missing or unparseable amount (#4212, #4273)."""

import frappe


def log_invalid_amount_once(title: str, subject: str, error: str, detail: str) -> None:
    """Log ``error`` under ``title`` unless a row for ``subject`` already exists.

    Read from the table itself (MyISAM, so it survives a rollback), so "once" holds across a cache
    expiry. ``subject`` (e.g. ``"transaction baltr_1"``) must appear in ``error``; the trailing space
    in the pattern keeps ``baltr_1`` from matching ``baltr_10``. The id comes from the authenticated
    Mollie API, not from a caller, so it is a safe dedupe key.
    """
    if frappe.db.exists("Error Log", {"method": title, "error": ["like", f"%{subject} %"]}):
        return
    frappe.log_error(title=title, message=f"{error} {detail}")
