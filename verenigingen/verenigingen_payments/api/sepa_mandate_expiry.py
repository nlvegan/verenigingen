"""The confirmation that releases the brake on the daily job that expires mandates (#4905).

Used by the button on the SEPA Mandate list. Only for staff who may change mandates.
"""

from datetime import date

import frappe
from frappe import _
from frappe.utils import formatdate, getdate

from verenigingen.utils.constants import Roles
from verenigingen.utils.security.api_security_framework import OperationType, high_security_api
from verenigingen.verenigingen_payments.services import sepa_mandate_expiry_service as service


def _only_staff_who_may_change_mandates():
    # Members and board members have write permission too, on some mandates. This is not for them.
    if not Roles.ADMIN_ROLES.intersection(frappe.get_roles()):
        frappe.throw(_("Only staff may set ended SEPA mandates to Expired"), frappe.PermissionError)
    frappe.has_permission("SEPA Mandate", "write", throw=True)


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def get_mandates_to_expire():
    """The mandates past their end date that wait for a confirmation. Without IBAN."""
    _only_staff_who_may_change_mandates()
    mandates = [mandate for mandate in service.ended_mandates() if not mandate.confirmed]
    service.set_holder_names(mandates)
    service.set_missing_purposes(mandates)
    return {
        "mandates": [
            {
                "name": mandate.name,
                "mandate_id": mandate.mandate_id,
                "holder": mandate.holder,
                "expiry_date": mandate.expiry_date,
                "has_other": not mandate.missing,
            }
            for mandate in mandates
        ]
    }


@frappe.whitelist()
@high_security_api(operation_type=OperationType.FINANCIAL)
def confirm_mandates_to_expire(mandates: str | list):
    """Confirm the mandates that the user has seen, and start the job. Others keep waiting.

    `mandates` is a list of `{"name", "expiry_date"}` as shown to the user. A mandate that has changed since
    is not confirmed: it is in `left_out` with the reason (#4927).
    """
    _only_staff_who_may_change_mandates()
    seen = _dates_seen(frappe.parse_json(mandates))
    waiting = {mandate.name: mandate for mandate in service.ended_mandates(list(seen))}
    confirmed, left_out = 0, []
    for name, date_seen in seen.items():
        mandate = waiting.get(name)
        if not mandate:
            left_out.append({"name": name, "reason": service.reason_not_waiting(name)})
            continue
        frappe.has_permission("SEPA Mandate", "write", doc=name, throw=True)
        if getdate(mandate.expiry_date) != date_seen:
            reason = _("its end date was changed from {0} to {1}. Check that date and confirm again").format(
                formatdate(date_seen), formatdate(mandate.expiry_date)
            )
            left_out.append({"name": name, "reason": reason})
            if not mandate.held:
                service.hold(mandate)  # else the job could expire it with this date, which nobody saw
        elif mandate.confirmed:
            left_out.append({"name": name, "reason": _("it was already confirmed")})
        else:
            service.confirm(mandate)
            confirmed += 1
    if confirmed:
        frappe.enqueue(
            service.expire_ended_mandates,
            queue="long",
            job_id="expire_ended_sepa_mandates",
            deduplicate=True,
            enqueue_after_commit=True,
        )
    return {"confirmed": confirmed, "left_out": left_out}


def _dates_seen(mandates) -> dict:
    """`{name: end date}` of the request, or a refusal."""
    try:
        # Not getdate(): it reads an empty date as today, and fails on a very long one.
        seen = {row["name"]: date.fromisoformat(str(row["expiry_date"])) for row in mandates}
    except (TypeError, KeyError, ValueError):
        seen = {None: None}
    if not isinstance(mandates, list) or not all(isinstance(name, str) for name in seen):
        frappe.throw(_("Give a list of SEPA mandates, each with the end date that was shown"))
    return seen
