"""Escape stored member text for HTML exactly once."""

from frappe.utils import cstr, escape_html

from verenigingen.utils.email_subject import decode_escaped_entities


def escape_text_once(value) -> str:
    """Stored text is either raw (application and desk writes) or already entity-encoded (self-service
    writes pass through html.escape). Decoding exactly the entities an escaper emits, once, and then
    escaping makes both read as the typed text, and neither can become markup. The JS twin is
    verenigingen.utils.escapeTextOnce."""
    return escape_html(decode_escaped_entities(cstr(value)))
