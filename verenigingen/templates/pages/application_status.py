"""Status page of a membership application (#1765).

An application is a Membership Application Submission until it is approved, so the page reads that
record and never a Member. It is a GUEST page, so it is an existence oracle: the HMAC return token
minted when the application was confirmed is checked before any database access, which makes a wrong
token, an unknown name and a token minted for another application cost and look the same.
"""

import frappe
from frappe import _
from frappe.utils import add_days, format_datetime, now_datetime

from verenigingen.utils.security.guest_return_tokens import verify_guest_return_token

SUBMISSION = "Membership Application Submission"

# Namespaces the token minted in the confirmation response (confirm_application) for the status link.
# Distinct from every other page's purpose so it cannot be replayed against another guest-return check.
APPLICATION_STATUS_TOKEN_PURPOSE = "application_status"

# The shared token carries no expiry of its own, so the page enforces one (#1205): once the application has
# been finally decided (Approved or Rejected) the link works this many days from the decision (`review_date`),
# never from the application. A pending application keeps working: the applicant still waits on the answer.
STATUS_LINK_DAYS_AFTER_DECISION = 90
FINAL_STATUSES = ("Approved", "Rejected")


def get_context(context):
    context.no_cache = 1
    context.show_sidebar = False
    context.title = _("Application Status")
    context.application = _application_for(frappe.form_dict.get("id"), frappe.form_dict.get("token"))
    return context


def _application_for(name, token):
    """The applicant-visible fields of the application, or None: refused, unknown and expired look the same.
    review_notes (the rejection reason included) and the reviewer are deliberately never read (#1205)."""
    name = name if isinstance(name, str) else ""
    token = token if isinstance(token, str) else ""
    if not verify_guest_return_token(APPLICATION_STATUS_TOKEN_PURPOSE, name, token):
        return None
    row = frappe.db.get_value(
        SUBMISSION,
        name,
        ["status", "application_id", "confirmed_on", "creation", "review_date", "modified"],
        as_dict=True,
    )
    if not row or _link_expired(row):
        return None
    return frappe._dict(
        status=row.status,
        application_id=row.application_id,
        applied_on=format_datetime(row.confirmed_on or row.creation),
    )


def _link_expired(row) -> bool:
    if row.status not in FINAL_STATUSES:
        return False
    # Every writer of a final status sets review_date; `modified` only guards a row that somehow has none.
    decided_on = row.review_date or row.modified
    return now_datetime() > add_days(decided_on, STATUS_LINK_DAYS_AFTER_DECISION)
