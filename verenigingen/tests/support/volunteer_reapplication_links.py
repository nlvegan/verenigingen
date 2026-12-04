"""Read the one-time re-application link of a dormant volunteer out of the Email Queue and follow it (#3067).

Outgoing mail is not delivered on test sites; the queued message is the observable. The link is followed
through ``confirm_reapplication`` as a POST (the confirm endpoint itself is driven by the WSGI test).
"""

import re
from email import message_from_string
from urllib.parse import parse_qs, urlparse

import frappe

from verenigingen.services.volunteer.volunteer_reapplication_service import confirm_reapplication

LINK_PATTERN = r"https?://[^'\"\s<>)]*/volunteer-bevestig\?[^'\"\s<>)]+"


def links_mailed_to(address):
    queues = frappe.get_all("Email Queue Recipient", {"recipient": address}, pluck="parent")
    rows = frappe.get_all("Email Queue", {"name": ["in", queues or [""]]}, pluck="message")
    links = []
    for raw in rows:
        for part in message_from_string(raw or "").walk():
            body = part.get_payload(decode=True) if not part.is_multipart() else None
            text = body.decode(part.get_content_charset() or "utf-8", "replace") if body else ""
            links += re.findall(LINK_PATTERN, text)
    # One mail carries the link twice: in the HTML part (with "&amp;") and in the plain-text part, which frappe
    # now builds from the HTML as "[label](url)" (hence ")" is not part of a link). Unescape, then de-duplicate.
    return list(dict.fromkeys(link.replace("&amp;", "&") for link in links))


def confirm_as_guest(request_name, token, method="POST", user="Guest"):
    had_request = hasattr(frappe.local, "request")
    previous_request = getattr(frappe.local, "request", None)
    frappe.local.request = frappe._dict(method=method)
    previous_user = frappe.session.user
    frappe.set_user(user)
    try:
        return confirm_reapplication(request_name, token)
    finally:
        frappe.set_user(previous_user)
        if had_request:
            frappe.local.request = previous_request
        else:
            del frappe.local.request


def follow_link(link, method="POST", user="Guest"):
    query = parse_qs(urlparse(link).query)
    return confirm_as_guest(query["request"][0], query["token"][0], method, user)
