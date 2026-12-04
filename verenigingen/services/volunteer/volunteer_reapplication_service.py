"""Email-verified re-application of a dormant (Inactive/Retired) volunteer (#3067).

A Guest who names a dormant volunteer's email must prove they own it before anything is written: the
reactivation runs as the system user, so without proof anyone could overwrite another person's volunteer
record. The submitted application is parked in a Volunteer Reapplication Request, a one-time link is mailed to the
volunteer's STORED address, and the record changes only when that link is followed (POST).

Reuses the mechanism of the short membership application's confirmation link (#1765): a parked row, an HMAC
``generate_guest_return_token`` over its name, a POST-only confirm, a 7 day lifetime and one refusal for every
failure. The parked row is a DocType, not a cache key: a cache clear (deploy, migrate) would silently kill
every outstanding link, which measured as a deletion within a second of mailing on a worker-run site.
"""

import json
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.utils import add_days, get_datetime, get_url, now_datetime

from verenigingen.utils.security.guest_return_tokens import (
    generate_guest_return_token,
    verify_guest_return_token,
)

REQUEST = "Volunteer Reapplication Request"
TOKEN_PURPOSE = "volunteer_reapplication_confirmation"
CONFIRM_PATH = "/volunteer-bevestig"
EXPIRY_DAYS = 7
DORMANT_STATUSES = ("Inactive", "Retired")


def refusal() -> dict:
    """The one answer for every way a confirmation can fail."""
    return {"success": False, "message": _("This confirmation link is invalid or has expired.")}


def stage_reapplication(volunteer_name: str, stored_email: str, data: dict) -> str | None:
    """Park the application and mail the link to the volunteer's stored address. The caller's response
    must not depend on whether this happened, so it is not told. Returns the parked row's name (or None
    when the daily mail cap stopped it) for the caller's rollback check."""
    from verenigingen.services.member.application.application_record import _within_daily_mail_cap

    if not _within_daily_mail_cap(stored_email.strip().lower()):
        return None  # same response as a sent mail: the cap says nothing about the address
    request = frappe.get_doc(
        {
            "doctype": REQUEST,
            "volunteer": volunteer_name,
            "email": stored_email,
            "payload": json.dumps(data, default=str),
        }
    )
    request.flags.ignore_permissions = True  # Security: guest write limited to an inert row
    request.insert()
    link = get_url(f"{CONFIRM_PATH}?{urlencode({'request': request.name, 'token': _token(request.name)})}")
    frappe.sendmail(
        recipients=[stored_email],
        subject=_("Confirm your volunteer application"),
        message=_(
            "<p>Someone, hopefully you, applied to volunteer again with this email address. Click the "
            "link below to confirm. The link is valid for 7 days.</p>"
            "<p><a href='{0}'>Confirm my volunteer application</a></p>"
            "<p>Was this not you? Then you can ignore this email; nothing changes.</p>"
        ).format(link),
    )
    return request.name


def confirm_reapplication(request, token) -> dict:
    """Follow the emailed link. POST only; every refusal looks the same and writes nothing."""
    if getattr(frappe.request, "method", None) != "POST":
        return refusal()
    name = request if isinstance(request, str) else ""
    if not verify_guest_return_token(TOKEN_PURPOSE, name, token if isinstance(token, str) else ""):
        return refusal()
    row = _consume(name)
    if not row or not _apply_reactivation(row.volunteer, json.loads(row.payload)):
        return refusal()
    frappe.db.commit()  # the link's one write must persist with its response, like the other guest confirms
    return {"success": True, "message": _("Welcome back! Your volunteer application has been received")}


def purge_expired_requests() -> int:
    """Daily job: a link older than EXPIRY_DAYS is dead, so its parked application (guest text) goes too."""
    return _delete_created_before(add_days(now_datetime(), -EXPIRY_DAYS))


def _consume(name):
    """The locked, still-valid row, deleted so the link works once; None when there is none. Deleted with
    a plain delete, not delete_doc: that would copy the guest's text into a Deleted Document row."""
    if not frappe.db.exists(REQUEST, name):
        return None
    row = frappe.db.get_value(
        REQUEST, name, ["volunteer", "payload", "creation"], as_dict=True, for_update=True
    )
    if not row:
        return None
    frappe.db.delete(REQUEST, {"name": name})
    if get_datetime(row.creation) < get_datetime(add_days(now_datetime(), -EXPIRY_DAYS)):
        return None
    return row


def _delete_created_before(cutoff) -> int:
    names = frappe.get_all(REQUEST, {"creation": ["<", cutoff]}, pluck="name")
    if names:
        frappe.db.delete(REQUEST, {"name": ["in", names]})
    return len(names)


def _apply_reactivation(volunteer_name, data) -> bool:
    from verenigingen.api.volunteer_application import _reactivate_volunteer, member_for_applicant
    from verenigingen.utils.secure_operations import get_system_user_for_operation

    row = frappe.db.get_value("Volunteer", volunteer_name, ["status", "member"], as_dict=True)
    if not row or row.status not in DORMANT_STATUSES:
        return False  # became active or vanished since the link was sent
    member_link = member_for_applicant(data)
    if member_link and row.member and row.member != member_link:
        return False  # #3026: not ours to repoint
    system_user = get_system_user_for_operation("volunteer_application_submission")
    _reactivate_volunteer(volunteer_name, data, member_link, system_user)
    return True


def _token(name: str) -> str:
    return generate_guest_return_token(TOKEN_PURPOSE, name)
