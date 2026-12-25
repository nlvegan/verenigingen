"""One shared guard: a status that other code treats as proof moves only through its owning flow.

A status change for which an action flow (service, endpoint, button) exists must go through that
flow. A flow marks itself with ``with status_flow("<name>"):`` (or ``mark_doc_in_status_flow`` on
the one document it is writing); the guard, called from a doctype's ``validate``, admits a change
only when the matching flow is marked or the user is Administrator. Modelled on Chapter Join
Request ``validate_status_change`` (flag set by the owning methods), deliberately NOT request-scoped:
a board member's API call and a plain ``doc.save`` must both be refused.

``db_set`` / ``frappe.db.set_value`` bypass ``validate`` and therefore the guard; they are trusted
server code, not the boundary this protects.
"""

import contextlib
import functools
from contextlib import contextmanager

import frappe
from frappe import _

_FLAGS_KEY = "status_flows"

# Member transition table, built from the action flows that exist. Key: flow name. Value:
# {field: {(from, to), ...}}; "*" matches any state. A change not listed under a marked flow is refused.
MEMBER_STATUS_FLOWS = {
    # api.membership_application_review.approve_application (approval core)
    "member_application_approval": {
        "status": {("Pending", "Active")},
        "application_status": {
            ("Pending", "Approved"),
            ("Under Review", "Approved"),
            ("Payment Pending", "Approved"),
        },
    },
    # application_materialiser: (re)application puts the member back to Pending
    "member_application_submission": {
        "status": {("*", "Pending")},
        "application_status": {("*", "Pending")},
    },
    # termination_integration.suspend_member_safe / unsuspend_member_safe
    "member_suspension": {"status": {("Active", "Suspended"), ("Suspended", "*")}},
    # termination_integration terminate path and Member.terminate_membership
    "member_termination": {
        "status": {("*", "Quit"), ("*", "Banned"), ("*", "Deceased"), ("*", "Expired"), ("*", "Suspended")},
    },
    # services.csv_import.member_import_service.update_member_fields: CSV import and MijnRood
    # apply_changed_member, which set the status the import's STATUS_MAP names (never Pending/Expired)
    "member_import": {
        "status": {
            ("*", "Active"),
            ("*", "Deceased"),
            ("*", "Quit"),
            ("*", "Banned"),
            ("*", "Rejected"),
            ("*", "Suspended"),
        },
    },
}

TERMINATION_REQUEST_PROTECTED = {
    "Executed": "termination_execution",
    "Approved": "termination_approval",
}
AMENDMENT_PROTECTED = ("Approved", "Applied", "Failed", "Cancelled")
AMENDMENT_FLOW = "contribution_amendment"


@contextmanager
def status_flow(name):
    """Mark `name` as the running owning flow for the duration of the block (nestable)."""
    previous = frappe.flags.get(_FLAGS_KEY) or ()
    frappe.flags[_FLAGS_KEY] = (*previous, name)
    try:
        yield
    finally:
        frappe.flags[_FLAGS_KEY] = previous


def mark_doc_in_status_flow(doc, name):
    """Mark the single document `doc` as written by flow `name` (e.g. set during before_insert)."""
    doc.flags[_FLAGS_KEY] = (*(doc.flags.get(_FLAGS_KEY) or ()), name)


def flow_is_running(name):
    """True only inside a server-side ``with status_flow(name):`` block.

    Reads ``frappe.flags`` alone, never the document: ``frappe.get_doc(dict)`` and ``doc.update()``
    put any key a request sends (underscore keys, ``flags``) on the document, so a document
    attribute or ``doc.flags`` entry can be forged by a caller. ``frappe.flags`` is assigned only
    by code; the request layer sets fixed keys and never copies the payload into it.
    """
    return name in (frappe.flags.get(_FLAGS_KEY) or ())


def _in_flow(doc, name):
    return name in (frappe.flags.get(_FLAGS_KEY) or ()) or name in (doc.flags.get(_FLAGS_KEY) or ())


def _refuse(value):
    # Same generic message for every caller: it names the value, never who or why.
    frappe.throw(
        _("The status {0} can only be set by its own action.").format(_(value)), frappe.PermissionError
    )


def refuse_unowned_status_change(doc, field, protected_values, flow):
    """Refuse `doc.<field>` changing INTO one of `protected_values` unless `flow` is marked.

    `protected_values` may be a collection (all owned by `flow`) or a {value: flow} dict.
    Insert counts as a change. Administrator is exempt.
    """
    if frappe.session.user == "Administrator":
        return
    value = doc.get(field)
    if value not in protected_values:
        return
    if not doc.is_new() and not doc.has_value_changed(field):
        return
    owner = protected_values[value] if isinstance(protected_values, dict) else flow
    if not _in_flow(doc, owner):
        _refuse(value)


def refuse_unowned_member_status_change(doc):
    """Member.status / application_status may change only along a marked flow's table entry.

    Updates only (an empty old value is the Select auto-default / legacy backfill, not a
    transition). Insert is not covered: Member insert goes through the application, import and
    staff-creation flows, which this guard does not model.
    """
    if frappe.session.user == "Administrator" or doc.is_new():
        return
    before = doc.get_doc_before_save()
    if not before:
        return
    for field in ("status", "application_status"):
        old, new = before.get(field), doc.get(field)
        if not old or old == new:
            continue
        if not _member_transition_owned(doc, field, old, new):
            _refuse(new)


def _member_transition_owned(doc, field, old, new):
    for flow, table in MEMBER_STATUS_FLOWS.items():
        if not _in_flow(doc, flow):
            continue
        allowed = table.get(field, ())
        if any(f in (old, "*") and t in (new, "*") for f, t in allowed):
            return True
    return False


def owned_by_status_flow(*names):
    """Decorator: run the function with the named flows marked (innermost, under whitelist/security)."""

    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with contextlib.ExitStack() as stack:
                for name in names:
                    stack.enter_context(status_flow(name))
                return fn(*args, **kwargs)

        return wrapper

    return decorate
