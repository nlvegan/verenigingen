"""Explicit member consent to the SEPA mandate text (#2464).

A member signing a mandate sees the mandate text and ticks a consent box. The server
refuses without it, and records when, what text, and from which address.

Design choices worth knowing before changing this file:

* The text lives in ``Verenigingen Settings.sepa_mandate_consent_text``. It is PLAIN
  TEXT (rendered escaped, newlines kept) with no placeholders. An empty field falls
  back to ``DEFAULT_MANDATE_CONSENT_TEXT`` in code, because a Single's JSON default is
  never applied to an existing site's ``tabSingles`` and a migrate patch could not
  cover an admin clearing the field later.
* The snapshot is a copy of the string (``str``), never a reference to Settings.
* The client sends the hash of the text it displayed; if the Settings text changed in
  between, the server refuses rather than recording consent to text the member never saw.
* The IP comes from ``get_client_ip_or_none`` (trusted-proxy aware, #1769), never the
  leftmost X-Forwarded-For.
"""

import hashlib

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, get_datetime, getdate, now_datetime

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.client_ip import get_client_ip_or_none

CONSENT_FIELDS = ("consent_source", "consent_timestamp", "consent_text", "consent_ip")
SOURCE_MEMBER = "Member consent"
SOURCE_STAFF = "Staff entered"

# What a direct-debit collection reads, or what decides whether it runs (#3699). On an EXISTING
# mandate these change only through a lifecycle service or by someone with that authority
# (see enforce_money_field_authority). ``member`` is here so a mandate cannot be re-pointed at
# another member's account. ``notes``, ``bank_name``, ``bank_branch``, ``other_purpose_description``
# and the consent record (own guard above) are not.
MANDATE_MONEY_FIELDS = (
    "member",
    "mandate_id",
    "status",
    "is_active",
    "mandate_type",
    "scheme",
    "account_holder_name",
    "iban",
    "bic",
    "sign_date",
    "first_collection_date",
    "expiry_date",
    "cancelled_date",
    "cancellation_reason",
    "maximum_amount",
    "frequency",
    "used_for_memberships",
    "used_for_donations",
    "used_for_other",
)

# A service that changes MANDATE_MONEY_FIELDS in the session of a user who holds no authority over
# them (a member's self-service replacement cancelling the old mandate, member termination, the
# donation compensation under a non-staff system user) sets this on the mandate it is about to
# save. Only server code can: a client request never reaches ``doc.flags``. A writer that already
# saves with ``ignore_permissions=True`` needs nothing, and neither does one that only ever runs as
# Administrator or staff (the discrepancy sweep and its IBAN-change helpers): every flag widens
# the waiver, so none is set where it is not needed.
LIFECYCLE_WRITE_FLAG = "sepa_lifecycle_write"

DEFAULT_MANDATE_CONSENT_TEXT = (
    "By signing this mandate form, you authorise (A) the association to send instructions to "
    "your bank to debit your account and (B) your bank to debit your account in accordance with "
    "the instructions from the association.\n"
    "As part of your rights, you are entitled to a refund from your bank under the terms and "
    "conditions of your agreement with your bank. A refund must be claimed within 8 weeks "
    "starting from the date on which your account was debited.\n"
    "I have read the mandate text above and I agree to it."
)


def get_mandate_consent_text() -> str:
    """The text members agree to: the Settings value, or the shipped default when empty."""
    configured = frappe.db.get_single_value("Verenigingen Settings", "sepa_mandate_consent_text")
    configured = (configured or "").strip()
    return configured or DEFAULT_MANDATE_CONSENT_TEXT


def hash_consent_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_consent_given(value) -> bool:
    """Strict reading of a client-supplied consent flag. Anything but an explicit yes is no."""
    if value is True or value == 1:
        return True
    return isinstance(value, str) and value.strip().lower() in ("1", "true")


def consent_refusal() -> dict:
    """One response for every refusal reason, so missing and false are indistinguishable."""
    return {
        "success": False,
        "consent_required": True,
        "error": _("Please read the mandate text and tick the consent box to continue."),
    }


def stale_text_refusal() -> dict:
    return {
        "success": False,
        "consent_required": True,
        "error": _("The mandate text has changed. Please reload the page and read it again."),
    }


def check_member_consent(consent, consent_text_hash):
    """Return ``(text, None)`` when the member consented to the current text, else ``(None, refusal)``."""
    if not is_consent_given(consent):
        return None, consent_refusal()
    text = get_mandate_consent_text()
    if consent_text_hash != hash_consent_text(text):
        return None, stale_text_refusal()
    return text, None


def record_member_consent(mandate, text: str) -> None:
    """Stamp a not-yet-inserted mandate with the consent record and mark it server-verified."""
    mandate.consent_source = SOURCE_MEMBER
    mandate.consent_timestamp = now_datetime()
    mandate.consent_text = str(text)
    mandate.consent_ip = get_client_ip_or_none()
    mandate.flags.member_consent_verified = True
    # consent_ip / consent_text sit at permlevel 1 (#2480): a member holds permlevel 0 only, and
    # Frappe resets such a field to its default on insert, which would wipe the values just
    # stamped. The flag lives on this one not-yet-inserted instance, so it cannot reach an
    # UPDATE, where the standard reset must restore the stored values for non-readers.
    mandate.flags.ignore_permlevel_for_fields = ["consent_ip", "consent_text"]


def user_is_staff() -> bool:
    return bool(Roles.ADMIN_ROLES.intersection(frappe.get_roles()))


def enforce_consent_provenance(mandate) -> None:
    """On insert: a mandate carries either a server-verified member consent or a staff marker.

    Closes the direct-insert bypass: a plain ``Verenigingen Member`` holds create permission
    on SEPA Mandate, so without this a member (or a donor reaching the payment hook) could
    insert a mandate over REST that never showed any text.
    """
    if not mandate.is_new():
        refuse_consent_record_change(mandate)
        return
    if mandate.flags.get("member_consent_verified"):
        return
    if not user_is_staff():
        frappe.throw(
            _("A SEPA mandate can only be created with the member's explicit consent."),
            frappe.PermissionError,
        )
    mandate.consent_source = SOURCE_STAFF
    mandate.consent_timestamp = None
    mandate.consent_text = None
    mandate.consent_ip = None


def _comparable_consent_value(fieldname: str, value):
    """Compare NULL and "" as equal, and a datetime however it was serialised."""
    if value in (None, ""):
        return None
    return get_datetime(value) if fieldname == "consent_timestamp" else value


def refuse_consent_record_change(mandate) -> None:
    """After insert: refuse ANY change to the consent record, for every caller, staff included.

    The record is evidence of what the member agreed to. ``read_only`` only hides the fields in
    the form; a member holds write on SEPA Mandate and could rewrite them with
    ``frappe.client.set_value`` or a REST PUT. Compared against the stored row (not the
    in-memory doc, which already carries the edit). Writers that leave these fields alone
    (status changes, cancel, re-import, ``db_set``) are unaffected.
    """
    stored = frappe.db.get_value("SEPA Mandate", mandate.name, list(CONSENT_FIELDS), as_dict=True)
    if not stored:
        return
    for fieldname in CONSENT_FIELDS:
        if _comparable_consent_value(fieldname, mandate.get(fieldname)) != _comparable_consent_value(
            fieldname, stored[fieldname]
        ):
            frappe.throw(
                _("The consent record of a SEPA mandate cannot be changed."),
                frappe.PermissionError,
            )


def enforce_money_field_authority(mandate) -> None:
    """On an existing mandate: refuse a change to MANDATE_MONEY_FIELDS by a caller with no authority (#3699).

    ``frappe.client.set_value`` / ``frappe.client.save`` reach this through ``validate``, so it
    covers every generic write. The value change is judged against the stored row
    (see ``_money_fields_changed``), so a client posting the whole document back with the locked fields
    untouched still saves. This runs BEFORE ``validate`` derives anything (status from dates,
    ``is_active`` from status, the IBAN's spacing), so only what the CALLER changed counts.

    Authority: the system (Administrator, ``ignore_permissions``, a service that sets
    LIFECYCLE_WRITE_FLAG), staff, or an Admin/Financial seat of a chapter the mandate's member
    belongs to (#1596, as ``has_member_permission``). A member, even on their own mandate, and a
    Basic seat have none: money fields change through the dedicated flows (#4266).

    A permlevel was not used (as #4478 did for Member): both seats hold the same role, so a
    permlevel cannot tell a Basic seat from an Admin seat, and it resets a rejected value silently
    instead of refusing.
    """
    if mandate.is_new():
        return
    if not _money_fields_changed(mandate):
        return
    if mandate.flags.get("ignore_permissions") or mandate.flags.get(LIFECYCLE_WRITE_FLAG):
        return
    if _caller_has_money_field_authority(mandate):
        return
    frappe.throw(
        _("This SEPA mandate's bank and collection details cannot be edited directly."),
        frappe.PermissionError,
    )


def _money_fields_changed(mandate) -> bool:
    """Did the caller change any locked field? Both sides are normalised by field type first.

    A client posts strings (``is_active "1"``, ``""`` for an empty date, ``"0.0"`` for a currency)
    that Frappe only casts AFTER ``validate`` has started, so comparing the raw values would refuse a
    save that changes nothing. A different value is still a change in any representation.
    """
    before = mandate.get_doc_before_save()
    if before is None:
        return True  # nothing to compare with: fail closed
    return any(
        _normalised_money_value(mandate, fieldname, mandate.get(fieldname))
        != _normalised_money_value(mandate, fieldname, before.get(fieldname))
        for fieldname in MANDATE_MONEY_FIELDS
    )


def _normalised_money_value(mandate, fieldname, value):
    """Reduce a value to what would be STORED, so "equal" means the stored value stays the same.

    Only a representation Frappe itself casts or the controller rewrites may be treated as equal:
    a Check/Int as an int, a Date as a date, a Currency/Float as an UNROUNDED float (the raw value
    is saved, so rounding the comparison would let 0.004 through), and an empty value as "". The
    IBAN alone is also compared de-spaced and upper-cased, because ``validate_iban`` rewrites the
    stored IBAN to that canonical form. Every other text field (mandate id, BIC, holder name, the
    Selects, the Link) is compared exactly: nothing re-normalises them before storage, so a trailing
    space or a changed case there IS a change.
    """
    fieldtype = mandate.meta.get_field(fieldname).fieldtype
    if fieldtype in ("Check", "Int"):
        return cint(value)
    if fieldtype in ("Currency", "Float", "Percent"):
        return flt(value)
    if fieldtype == "Date":
        return str(getdate(value)) if value not in (None, "") else None
    text = cstr(value)
    if fieldname == "iban":
        text = text.strip().replace(" ", "").upper()
    return text


def _caller_has_money_field_authority(mandate) -> bool:
    user = frappe.session.user
    if user == "Administrator" or user_is_staff():
        return True
    from verenigingen.permissions import _is_member_in_chapters, get_user_member_write_chapters_cached

    # The STORED member: the field is locked, so the caller's in-memory value cannot be trusted.
    stored_member = frappe.db.get_value("SEPA Mandate", mandate.name, "member")
    write_chapters = get_user_member_write_chapters_cached(user)
    return bool(stored_member and write_chapters and _is_member_in_chapters(stored_member, write_chapters))
