"""Plain-text mail Subject headers (#2350).

Call sites escape typed text into a Notification Log subject because Frappe renders that subject as HTML
(bell, mail body). Frappe's ``send_notification_email`` also builds the mail's Subject HEADER from it with
``strip_html``, which does not decode entities, so a header read ``Jong &amp; Student``. A header is plain
text: decoding there is safe, and it is the only place we decode. The stored subject and the HTML body keep
the escaped text.
"""

import re

# Exactly what html.escape and frappe.utils.escape_html (Python ``&apos;``, JS ``&#39;`` ``&#x60;`` ``&#x3D;``)
# emit, so no other text is changed: ``AT&T``, ``&copy;`` and ``&lt`` stay. The JS twin is
# verenigingen.utils.escapeTextOnce (public/js/utils/operation-result-helpers.js): keep the sets equal.
_ESCAPE_HTML_ENTITIES = {
    "&amp;": "&",
    "&quot;": '"',
    "&apos;": "'",
    "&#39;": "'",
    "&#x27;": "'",
    "&#x60;": "`",
    "&#x3d;": "=",
    "&gt;": ">",
    "&lt;": "<",
}
_ENTITY = re.compile("|".join(_ESCAPE_HTML_ENTITIES), re.IGNORECASE)


def decode_escaped_entities(text):
    """One pass, so the typed text ``&amp;`` (escaped to ``&amp;amp;``) reads ``&amp;`` again."""
    return _ENTITY.sub(lambda match: _ESCAPE_HTML_ENTITIES[match.group().lower()], text)


def decode_subject_header(email_body):
    """``make_email_body_message`` hook: runs on every outgoing message after Frappe set its headers.

    Only the Subject header is rewritten (``set_header`` also strips newlines); the HTML and text parts
    were built before this hook and are not touched."""
    subject = email_body.subject
    if isinstance(subject, str) and "&" in subject:
        email_body.set_header("Subject", decode_escaped_entities(subject.strip()))
