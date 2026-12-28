"""An error as staff may read it: plain text, without a complete IBAN (#4922)."""

import re

import frappe
from frappe.utils import strip_html

from verenigingen.utils.error_handling import mask_iban

# In one piece, or in groups of four.
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")


def mask_ibans(text) -> str:
    return _IBAN.sub(lambda found: mask_iban(found.group(0)), str(text or ""))


def mask_ibans_in_messages() -> None:
    """The messages that Frappe shows itself after this request."""
    for message in frappe.local.message_log or []:
        if isinstance(message.get("message"), str):
            message["message"] = mask_ibans(message["message"])


def staff_text(error, invoice=None) -> str:
    """``error`` is an exception or a text. ``invoice`` is put in front when the text does not name it."""
    text = mask_ibans(strip_html(str(error or "")).strip())
    return f"{invoice}: {text}" if invoice and invoice not in text else text
