"""Server-side validation of the short membership application form (/word-lid).

The client mirrors these rules for UX only; this module is the authority.
"""

import hmac
import math

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, now_datetime, nowdate, validate_email_address

from verenigingen.services.member.application.door_plans import check_amount, find_plan
from verenigingen.utils.validation.iban_validator import normalize_iban, validate_sepa_iban

CONSENT_TEXT_VERSION = "2026-10-30"

MIN_ACCESS_CODE_LENGTH = 8
MAX_JOIN_REASONS = 5
MAX_BIRTH_AGE = 120
DELIVERY_CHOICES = ("Digitaal", "Papier", "Beide", "Geen")
POSTAL_CHOICES = ("Papier", "Beide")
REQUIRED_FIELDS = {
    "first_name": "First name",
    "last_name": "Last name",
    "email": "Email",
    "address_line1": "Street",
    "postal_code": "Postal code",
    "city": "City",
    "country": "Country",
}
TEXT_FIELDS = (
    "first_name",
    "tussenvoegsel",
    "last_name",
    "address_line1",
    "postal_code",
    "house_number",
    "house_number_addition",
    "city",
    "country",
    "mobile_no",
    "join_reason_other",
    "referral_source_other",
)
# Each optional question owns the extra free-text field that goes with it.
QUESTION_FIELDS = {
    "mobile_no": ("mobile_no",),
    "birth_year": ("birth_year",),
    "join_reasons": ("join_reasons", "join_reason_other"),
    "referral_source": ("referral_source", "referral_source_other"),
    "magazine_delivery": ("magazine_delivery",),
    "starter_guide_delivery": ("starter_guide_delivery",),
}


def validate_short_application(door, data: dict) -> dict:
    """Return the cleaned payload for ``data`` or raise ``frappe.ValidationError``."""
    access_row = require_access_code(door, data.get("access_code"))  # before anything else is validated
    hidden = door.hidden()
    cleaned = _clean_identity(data)
    _record_access_code(cleaned, access_row)
    # Snapshot: confirm creates the Member with the type the applicant saw, even if the door changes.
    cleaned["membership_type"] = door.membership_type
    _check_email_field(cleaned)
    cleaned.update(_clean_optional_questions(data, hidden, cleaned, door))
    _apply_preset_referral_source(door, cleaned)
    postal = _clean_delivery(door, data, hidden, cleaned)
    if door.form_shape == "Housemate":
        _clean_housemate(data, cleaned)
    else:
        _clean_regular(door, data, cleaned, postal)
    return cleaned


def require_access_code(door, submitted):
    """The matching enabled code row of a door that asks for a code, None for a door without codes.

    Raises ONE refusal for a wrong, disabled, missing or malformed code, so the answer says nothing about
    which codes exist. A door with any code row asks for a code, so disabling its last code closes the door
    instead of opening it. Callers run this before every other check: the refusal must not depend on what
    else is wrong with the form.
    """
    rows = door.access_codes or []
    if not rows:
        return None
    match = None
    wanted = _normalise_code(submitted)
    for row in rows:  # no early exit: the time taken does not say which row matched
        if cint(row.enabled) and hmac.compare_digest(_normalise_code(row.code), wanted) and match is None:
            match = row
    if match is None or not wanted:
        frappe.throw(_("This access code is not valid."))
    return match


def _normalise_code(value) -> bytes:
    text = value.strip().casefold() if isinstance(value, str) else ""
    return text.encode("utf-8")


def _record_access_code(cleaned, row):
    """The payload keeps the row's name (never the code: payloads outlive the code, up to the purge age) and its label."""
    if row:
        cleaned["access_code_row"] = row.name
        cleaned["application_access_code_label"] = row.label or ""


def _text(data, key) -> str:
    value = data.get(key)
    return "" if value is None else str(value).strip()


def _clean_identity(data) -> dict:
    cleaned = {key: _text(data, key) for key in TEXT_FIELDS}
    cleaned["email"] = _text(data, "email").lower()
    for key, label in REQUIRED_FIELDS.items():
        if not cleaned[key]:
            frappe.throw(_("{0} is required.").format(_(label)))
    if not frappe.db.exists("Country", cleaned["country"]):
        frappe.throw(_("Unknown country."))
    return cleaned


def _check_email_field(cleaned):
    if not validate_email_address(cleaned["email"]):
        frappe.throw(_("Enter a valid email address."))


def _clean_optional_questions(data, hidden, cleaned, door) -> dict:
    """Optional block. Hidden questions are dropped, not validated."""
    result = {}
    for question, keys in QUESTION_FIELDS.items():
        if question in hidden:
            for key in keys:
                cleaned.pop(key, None)
    if "birth_year" not in hidden:
        year = _clean_birth_year(data.get("birth_year"))
        if year:
            result["birth_year"] = year
    if "join_reasons" not in hidden:
        result["join_reasons"] = _clean_join_reasons(data.get("join_reasons"))
    if "referral_source" not in hidden:
        source = _text(data, "referral_source")
        if door.preset_referral_source:
            source = ""  # the preset overwrites it; a stale or forged value is dropped, not refused (#3465)
        elif source and not frappe.db.get_value("Membership Referral Source", {"name": source, "enabled": 1}):
            frappe.throw(_("Unknown referral source."))
        result["referral_source"] = source
    return result


def _apply_preset_referral_source(door, cleaned):
    """A door that presets the source stores it and drops whatever the form posted, as a hidden question
    drops its values. The preset wins over a hidden "referral_source" question: the door knows the answer."""
    if door.preset_referral_source:
        cleaned.pop("referral_source_other", None)
        cleaned["referral_source"] = door.preset_referral_source


def _clean_birth_year(raw):
    if raw in (None, ""):
        return None
    try:
        year = int(str(raw).strip())
    except ValueError:
        frappe.throw(_("Enter a valid birth year."))
    this_year = getdate(nowdate()).year
    if not this_year - MAX_BIRTH_AGE <= year <= this_year:
        frappe.throw(_("Enter a valid birth year."))
    return year


def _clean_join_reasons(raw) -> list:
    if isinstance(raw, str):
        raw = [raw]
    reasons = [str(r).strip() for r in (raw or []) if str(r).strip()]
    if len(reasons) > MAX_JOIN_REASONS:
        frappe.throw(_("Choose at most {0} reasons.").format(MAX_JOIN_REASONS))
    for reason in reasons:
        if not frappe.db.get_value("Membership Join Reason", {"name": reason, "enabled": 1}):
            frappe.throw(_("Unknown reason for joining."))
    return reasons


def _clean_delivery(door, data, hidden, cleaned) -> bool:
    """Validate delivery choices; return whether either one is postal.

    Only a question the form renders has an answer. The form renders them on a Regular door only, and not
    when hidden; anything else records nothing and counts as not postal. A rendered question must be
    answered: a guessed value overwrote a reapplying Member's delivery at approval and set the fee
    minimum for a choice nobody made (#1968).
    """
    if door.form_shape != "Regular":
        return False
    postal = False
    for question in ("magazine_delivery", "starter_guide_delivery"):
        if question in hidden:
            continue
        choice = _text(data, question)
        if not choice:
            frappe.throw(_("Choose a delivery option for the magazine and the starter guide."))
        if choice not in DELIVERY_CHOICES:
            frappe.throw(_("Choose a valid delivery option."))
        if choice in POSTAL_CHOICES:
            _require_home_country_for_paper(cleaned["country"])
            postal = True
        cleaned[question] = choice
    return postal


def get_home_country() -> str:
    """The association's own country (Verenigingen Settings); empty when none is configured (#3438)."""
    return frappe.db.get_single_value("Verenigingen Settings", "home_country") or ""


def _require_home_country_for_paper(country):
    """Paper delivery is only offered to addresses in the home country; with none configured it is refused
    for everyone (fail closed), never defaulted to a country."""
    home_country = get_home_country()
    if not home_country:
        frappe.throw(
            _("Paper delivery is not available: no home country is configured. Choose digital delivery.")
        )
    if country != home_country:
        frappe.throw(_("Paper delivery is only available for addresses in {0}.").format(_(home_country)))


def _clean_housemate(data, cleaned):
    name = _text(data, "housemate_of_name")
    if not name:
        frappe.throw(_("Enter the name of the paying member at your address."))
    if not cint(data.get("housemate_confirmed")):
        frappe.throw(_("Confirm that a paying member lives at your address."))
    cleaned["housemate_of_name"] = name
    cleaned["housemate_confirmed"] = 1


def _clean_regular(door, data, cleaned, postal):
    # The plan is looked up among this door's offered plans only: another door's plan, a removed one
    # and one that never existed are refused alike, and the plan (not the form) names the template and
    # the billing period the chosen amount is billed on.
    plan = find_plan(door, _text(data, "plan"), _text(data, "frequency"))
    if not plan:
        frappe.throw(_("This payment plan is not available."))
    amount = _parse_amount(data.get("amount"))
    check_amount(plan, amount, postal)
    frequency = plan["frequency"]
    cleaned["iban"] = _clean_iban(data, frequency, cint(door.require_iban))
    cleaned["bank_account_name"] = _text(data, "bank_account_name")
    if not cint(data.get("consent")):
        frappe.throw(_("You must accept the terms to apply."))
    cleaned.update(
        plan=plan["id"],
        frequency=frequency,
        amount=amount,
        amount_picked=int(plan["mode"] != "Fixed"),  # a Fixed plan only shows its amount (#4908)
        selected_dues_schedule=plan["template"],
        consent_given_at=str(now_datetime()),
        consent_text_version=CONSENT_TEXT_VERSION,
    )


def _parse_amount(raw) -> float:
    text = _text({"a": raw}, "a").replace(",", ".")
    try:
        amount = float(text)
    except ValueError:
        frappe.throw(_("Enter a valid amount."))
    if not math.isfinite(amount) or amount <= 0:
        frappe.throw(_("Enter a valid amount."))
    return flt(amount)


def _clean_iban(data, frequency, require_iban=0) -> str:
    iban = normalize_iban(_text(data, "iban"))
    if not iban:
        if require_iban:
            frappe.throw(_("An IBAN is required for direct debit."))
        if frequency == "Monthly":
            frappe.throw(_("Monthly payment requires an IBAN for direct debit."))
        return ""
    result = validate_sepa_iban(iban)
    if not result["valid"]:
        frappe.throw(result["message"])
    return iban
