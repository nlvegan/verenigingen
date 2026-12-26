"""Checks and housekeeping around confirming a membership application.

The refusal answer, the locked-row and confirmation-window check and the submitted-template check. Staging,
confirming and the daily expire/purge job live in ``application_record``; confirming creates no Member.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, get_datetime, now_datetime

from verenigingen.utils.security.guest_return_tokens import verify_guest_return_token

SUBMISSION = "Membership Application Submission"
CONFIRM_TOKEN_PURPOSE = "application_email_confirmation"
# What Verenigingen Settings holds until staff change it (#4249); never read directly, see the functions below.
DEFAULT_EXPIRY_DAYS = 7
DEFAULT_PURGE_DAYS = 30


def confirmation_days() -> int:
    """Days an applicant has to confirm, from the creation or the last resend. One reader for the link
    check, the daily job and the confirmation mail, so the mail never states another window than the one
    enforced. A blank setting (never saved on this site) is the default."""
    value = cint(frappe.db.get_single_value("Verenigingen Settings", "application_confirmation_days"))
    return max(value, 1) if value else DEFAULT_EXPIRY_DAYS


def purge_days() -> int:
    """Days finished applications are kept (see PURGEABLE_STATUSES), counted from their last change."""
    value = cint(frappe.db.get_single_value("Verenigingen Settings", "application_purge_days"))
    return max(value, 1) if value else DEFAULT_PURGE_DAYS


def refusal() -> dict:
    """The one answer for every way a confirmation can fail."""
    return {"success": False, "message": _("This confirmation link is invalid or has expired.")}


def success() -> dict:
    return {"success": True, "message": _("Thank you, your application is received and will be reviewed.")}


def confirmable_submission(submission_name, token):
    """Return the locked, still-valid submission, or None. Token is always checked, on the supplied name."""
    name = submission_name if isinstance(submission_name, str) else ""
    token_ok = verify_guest_return_token(CONFIRM_TOKEN_PURPOSE, name, token if isinstance(token, str) else "")
    if not (token_ok and frappe.db.exists(SUBMISSION, name)):
        return None
    submission = frappe.get_doc(SUBMISSION, name, for_update=True)
    if submission.status != "Unconfirmed":
        return None
    # a staff resend restarts the window
    window_start = submission.confirmation_sent_on or submission.creation
    if get_datetime(window_start) < get_datetime(add_days(now_datetime(), -confirmation_days())):
        _set_status(name, "Expired")
        return None
    return submission


def submitted_template_still_valid(source, payload) -> bool:
    """The submitted template must still be a template of the type snapshotted at submit, and of
    the frequency the applicant chose. The full form carries no template: its type must still be
    active (a disabled one is treated like a vanished one: approval would refuse it, #2070)."""
    if source == "Full Form":
        chosen = payload.get("selected_membership_type")
        return not chosen or _type_is_active(chosen)
    if not _type_is_active(payload.get("membership_type")):
        return False
    template = payload.get("selected_dues_schedule")
    if not template:  # Housemate: no template, approval falls back to the type's own
        return True
    row = frappe.db.get_value(
        "Membership Dues Schedule",
        template,
        ["is_template", "membership_type", "billing_frequency"],
        as_dict=True,
    )
    return bool(
        row
        and row.is_template
        and row.membership_type == payload.get("membership_type")
        and row.billing_frequency == payload.get("frequency")
    )


def plan_removed_refusal() -> dict:
    """Only reachable once the token has validated, so it names the reason (#2131 ruling)."""
    return {
        "success": False,
        "message": _("The membership option you chose is no longer offered. Please apply again."),
    }


def chosen_plan_still_on_door(source, payload, door) -> bool:
    """The plan row the applicant chose must still be on the door (#2131: a removed option is refused;
    an edited one keeps the price the applicant saw). A payload without a plan (staged before #2127,
    Housemate, full form) has none to check. Existence only, not whether the plan is offerable now."""
    plan = payload.get("plan")
    if source == "Full Form" or not plan:
        return True
    return bool(
        isinstance(plan, str)
        and door
        and frappe.db.exists(
            "Membership Application Door Plan",
            {"name": plan, "parent": door, "parenttype": "Membership Application Door"},
        )
    )


def access_code_refusal() -> dict:
    """Only reachable once the token has validated, like the plan refusal: it names the reason."""
    return {
        "success": False,
        "message": _("The access code you used is no longer valid. Please apply again."),
    }


def access_code_still_enabled(payload, door) -> bool:
    """The code row the applicant used must still be an enabled row of the door (confirmation can come days
    after the submit). A payload without a code row (a door without codes, staged before #3452) has none."""
    row = payload.get("access_code_row")
    if not row:
        return True
    return bool(
        isinstance(row, str)
        and door
        and frappe.db.exists(
            "Membership Application Door Code",
            {"name": row, "parent": door, "parenttype": "Membership Application Door", "enabled": 1},
        )
    )


def _type_is_active(name) -> bool:
    """One lookup for "exists and is_active": a missing or non-string name reads as not active."""
    return isinstance(name, str) and bool(frappe.db.get_value("Membership Type", name, "is_active"))


def expire(name):
    _set_status(name, "Expired")


def _set_status(name, status):
    frappe.db.set_value(SUBMISSION, name, "status", status, update_modified=False)


def to_helper_payload(cleaned: dict, door) -> dict:
    """Map the cleaned short payload onto the keys the old application helpers read."""
    street = " ".join(
        part
        for part in (
            cleaned.get("address_line1"),
            cleaned.get("house_number"),
            cleaned.get("house_number_addition"),
        )
        if part
    )
    data = {
        "selected_membership_type": cleaned["membership_type"],  # the submit-time snapshot (R15)
        "application_source": door.slug,
        "email": cleaned["email"],
        "first_name": cleaned["first_name"],
        "tussenvoegsel": cleaned.get("tussenvoegsel", ""),
        "last_name": cleaned["last_name"],
        "contact_number": cleaned.get("mobile_no", ""),
        "address_line1": street,
        "postal_code": cleaned.get("postal_code"),
        "city": cleaned.get("city"),
        "country": cleaned.get("country"),
    }
    if cleaned.get("amount"):  # Housemates carry none: approval falls back to the type's template
        iban = cleaned.get("iban") or ""
        data.update(
            selected_dues_schedule=cleaned.get("selected_dues_schedule"),
            custom_contribution_fee=cleaned["amount"],
            uses_custom_amount=cleaned.get("amount_picked", 1),
            custom_amount_reason=f"Bedrag gekozen bij aanmelding ({door.title})",  # stored text, not UI
            payment_method="sepa_direct_debit" if iban else "bank_transfer",
            iban=iban,
            bank_account_name=cleaned.get("bank_account_name", ""),
        )
    return data
