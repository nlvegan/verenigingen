import json

import frappe
from frappe import _

from verenigingen.utils.security.api_security_framework import standard_api
from verenigingen.utils.security.permission_aware_open_count import get_open_count as get_standard_open_count

DUES_SCHEDULE = "Membership Dues Schedule"
_GROUPS = (
    ("Donations", "Donation"),
    ("Periodic Donation Agreements", "Periodic Donation Agreement"),
    ("Membership Dues Schedules", DUES_SCHEDULE),
)
_GROUP_DOCTYPES = {doctype for _label, doctype in _GROUPS}


def get_data():
    # "Direct Debit Batch" (and "SEPA Payment Retry", "Sales Invoice") are
    # deliberately absent from `transactions` (#1261): none of the three has a
    # `sepa_mandate` field (the default `fieldname` below), and Frappe's dashboard
    # always filters on this document's `name` -- but the only mandate-referencing
    # field in this data model, `Direct Debit Batch Invoice.mandate_reference`,
    # stores the mandate's `mandate_id`, never its `name`
    # (see direct_debit_batch.py::validate_sequence_types). Mapping it via
    # non_standard_fieldnames would therefore filter on the wrong value and always
    # return zero -- not a real connection, just a silent one instead of a crashing
    # one. There is no field anywhere that holds a SEPA Mandate's docname on any of
    # these three doctypes, so the items are dropped rather than "fixed" with a
    # mapping that could never match.
    #
    # "Payment Entry" is absent for the same reason (#1318): it was mapped via
    # `remarks`, ERPNext's free-text narrative, which never holds a mandate name.
    # Payment Entry has no field that holds a SEPA Mandate; its only SEPA field,
    # `custom_sepa_batch`, links to a Direct Debit Batch, which reaches a mandate
    # only through the mandate_id on a child row.
    #
    # "Donation" is present (#2738, maintainer ruling 2026-11-19): `Donation.sepa_mandate`
    # is a real Link to SEPA Mandate holding the mandate's docname, and its name is this
    # dashboard's default `fieldname`, so no `non_standard_fieldnames` entry is needed.
    # The group is offered only to a viewer who can read Donation (maintainer ruling
    # 2026-11-19): Frappe counts connections with `frappe.get_all`, which ignores the
    # viewer's permissions, so a Staff user (may read SEPA Mandate, not Donation) would
    # otherwise see how many Donations a mandate has. This function runs per request.
    return {
        "fieldname": "sepa_mandate",
        "transactions": _connection_groups(),
        # Membership Dues Schedule has no field holding the mandate, so Frappe's own
        # counter cannot find it; our method looks it up through the mandate's member.
        "method": f"{__name__}.get_open_count",
        "non_standard_fieldnames": {DUES_SCHEDULE: "member"},
        "reports": [
            {
                "label": "Mandate Usage Report",
                "route": "query-report/Mandate Usage Report",
                "filters": {"sepa_mandate": "{name}"},
            }
        ],
    }


def _connection_groups():
    """The groups the session user may read, in display order. Fails closed per group."""
    groups = []
    for label, doctype in _GROUPS:
        if _can_read(doctype):
            groups.append({"label": label, "items": [doctype]})
    return groups


def _can_read(doctype):
    """Whether the session user may read `doctype`; a failing check withholds the group."""
    try:
        return bool(frappe.has_permission(doctype, "read"))
    except Exception:  # swallow-ok: best-effort (fail closed: False withholds the group; logged below)
        frappe.log_error(
            title=f"SEPA Mandate dashboard: {doctype} permission check failed",
            message=frappe.get_traceback(),
        )
        return False


@frappe.whitelist()
@standard_api()
def get_open_count(doctype: str, name: str, items=None):
    """Connection counts for a SEPA Mandate, Frappe's shape plus the dues schedules.

    The Desk form calls this instead of `frappe.desk.notifications.get_open_count`
    (dashboard `method`). Items are re-gated against the caller's read permission here,
    so a direct call cannot ask for a group the dashboard would have hidden."""
    if doctype != "SEPA Mandate":
        frappe.throw(_("Not permitted"), frappe.PermissionError)
    requested = json.loads(items) if isinstance(items, str) else list(items or [])
    allowed = [d for d in requested if d in _GROUP_DOCTYPES and _can_read(d)]
    standard = [d for d in allowed if d != DUES_SCHEDULE]
    result = get_standard_open_count(doctype, name, standard)
    if DUES_SCHEDULE in allowed:
        result["count"]["external_links_found"].append(_dues_schedule_connection(name))
    return result


def _dues_schedule_connection(mandate_name):
    """The mandate's member's schedules, listed by name so the badge opens exactly them.
    `get_list` applies the viewer's row-level permissions on top of the doctype gate."""
    member = frappe.db.get_value("SEPA Mandate", mandate_name, "member")
    names = (
        frappe.get_list(DUES_SCHEDULE, filters={"member": member}, pluck="name", limit=100) if member else []
    )
    return {
        "doctype": DUES_SCHEDULE,
        "fieldname": "member",
        "count": len(names),
        "open_count": 0,
        "names": names,
    }
