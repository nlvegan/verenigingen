"""The confirmation that releases the brake on the daily job that expires mandates (#4905).

Used by the button on the SEPA Mandate list. Only for staff who may change mandates.
"""

import frappe
from frappe import _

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
def confirm_mandates_to_expire(names: str | list):
    """Confirm the mandates that the user has seen, and start the job. Others keep waiting."""
    _only_staff_who_may_change_mandates()
    names = frappe.parse_json(names)
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        frappe.throw(_("Give a list of SEPA mandates"))
    confirmed = 0
    for mandate in service.ended_mandates(names):
        if mandate.confirmed:
            continue
        doc = frappe.get_doc("SEPA Mandate", mandate.name)
        doc.check_permission("write")
        doc.add_comment("Info", service.CONFIRMED_NOTE.format(end_date=mandate.expiry_date))
        confirmed += 1
    if confirmed:
        frappe.enqueue(
            service.expire_ended_mandates,
            queue="long",
            job_id="expire_ended_sepa_mandates",
            deduplicate=True,
            enqueue_after_commit=True,
        )
    return {"confirmed": confirmed}
