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
REACTIVATE = "reactivate"
LINK_MEMBER = "link_member"


def refusal() -> dict:
    """The one answer for every way a confirmation can fail."""
    return {"success": False, "message": _("This confirmation link is invalid or has expired.")}


def stage_reapplication(volunteer_name: str, stored_email: str, data: dict) -> str | None:
    """Park a dormant volunteer's application and mail the link to the volunteer's stored address. The
    caller's response must not depend on whether this happened, so it is not told. Returns the parked
    row's name (or None when the daily mail cap stopped it) for the caller's rollback check."""
    return _park_and_mail(
        volunteer_name,
        stored_email,
        {"purpose": REACTIVATE, "data": data},
        _("Confirm your volunteer application"),
        _(
            "<p>Someone, hopefully you, applied to volunteer again with this email address. Click the "
            "link below to confirm. The link is valid for 7 days.</p>"
            "<p><a href='{0}'>Confirm my volunteer application</a></p>"
            "<p>Was this not you? Then you can ignore this email; nothing changes.</p>"
        ),
    )


def stage_member_link(volunteer_name: str, data: dict) -> str | None:
    """A Guest filed a NEW volunteer application ticking "also become a member". If a Member is registered
    under the typed email, linking the Volunteer to it waits for proof of that email: park the link and
    mail the Member's stored address. No Member under the email: nothing is parked or mailed."""
    member_email = frappe.db.get_value("Member", {"email": data.get("email")}, "email")
    if not member_email:
        return None
    return _park_and_mail(
        volunteer_name,
        member_email,
        {"purpose": LINK_MEMBER, "data": data},
        _("Confirm your volunteer application"),
        _(
            "<p>Someone, hopefully you, filed a volunteer application with this email address and asked to "
            "link it to your membership. Click the link below to confirm. The link is valid for 7 days.</p>"
            "<p><a href='{0}'>Link my volunteer application to my membership</a></p>"
            "<p>Was this not you? Then you can ignore this email; nothing is linked.</p>"
        ),
    )


def _park_and_mail(volunteer_name, stored_email, payload, subject, message) -> str | None:
    from verenigingen.services.member.application.application_record import _within_daily_mail_cap

    if not _within_daily_mail_cap(stored_email.strip().lower()):
        return None  # same response as a sent mail: the cap says nothing about the address
    request = frappe.get_doc(
        {
            "doctype": REQUEST,
            "volunteer": volunteer_name,
            "email": stored_email,
            "payload": json.dumps(payload, default=str),
        }
    )
    request.flags.ignore_permissions = True  # Security: guest write limited to an inert row
    request.insert()
    link = get_url(f"{CONFIRM_PATH}?{urlencode({'request': request.name, 'token': _token(request.name)})}")
    frappe.sendmail(recipients=[stored_email], subject=subject, message=message.format(link))
    return request.name


def confirm_reapplication(request, token) -> dict:
    """Follow the emailed link. POST only; every refusal looks the same and writes nothing."""
    if getattr(frappe.request, "method", None) != "POST":
        return refusal()
    name = request if isinstance(request, str) else ""
    if not verify_guest_return_token(TOKEN_PURPOSE, name, token if isinstance(token, str) else ""):
        return refusal()
    row = _consume(name)
    payload = json.loads(row.payload) if row else {}
    if not row or not _apply(row.volunteer, payload):
        return refusal()
    frappe.db.commit()  # the link's one write must persist with its response, like the other guest confirms
    return {"success": True, "message": _confirmation_message(payload.get("purpose"))}


def _confirmation_message(purpose) -> str:
    if purpose == LINK_MEMBER:
        return _("Thank you! Your volunteer application is now linked to your membership")
    return _("Welcome back! Your volunteer application has been received")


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


def _apply(volunteer_name, payload) -> bool:
    if payload["purpose"] == LINK_MEMBER:
        return _apply_member_link(volunteer_name, payload["data"])
    return _apply_reactivation(volunteer_name, payload["data"])


def _apply_reactivation(volunteer_name, data) -> bool:
    from verenigingen.api.volunteer_application import _reactivate_volunteer, member_for_applicant
    from verenigingen.utils.secure_operations import get_system_user_for_operation

    row = frappe.db.get_value("Volunteer", volunteer_name, ["status", "member"], as_dict=True)
    if not row or row.status not in DORMANT_STATUSES:
        return False  # became active or vanished since the link was sent
    # The applicant's Member, never the Member of whoever follows the link: they may be logged in as
    # someone else, and "Guest" forces the typed-email lookup that this link has now proven.
    member_link = member_for_applicant(data, user="Guest")
    if member_link and row.member and row.member != member_link:
        return False  # #3026: not ours to repoint
    system_user = get_system_user_for_operation("volunteer_application_submission")
    _reactivate_volunteer(volunteer_name, data, member_link, system_user)
    return True


def _apply_member_link(volunteer_name, data) -> bool:
    """Link the new Volunteer to the Member registered under the now-proven email."""
    from verenigingen.api.volunteer_application import member_for_applicant
    from verenigingen.utils.secure_operations import get_system_user_for_operation, secure_user_context

    row = frappe.db.get_value("Volunteer", volunteer_name, ["member"], as_dict=True)
    member_link = member_for_applicant(data, user="Guest")
    if not row or row.member or not member_link:
        return False  # gone, already linked, or the Member went away
    system_user = get_system_user_for_operation("volunteer_application_submission")
    with secure_user_context(system_user, f"Link volunteer {volunteer_name} to its proven Member"):
        volunteer = frappe.get_doc("Volunteer", volunteer_name)
        volunteer.member = member_link
        volunteer.save()
    return True


def _token(name: str) -> str:
    return generate_guest_return_token(TOKEN_PURPOSE, name)
