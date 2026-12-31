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


# ---- server-side validation contexts ---------------------------------------------------------
#
# A validation shortcut (skip the fee permission check, take the back-dated start date as given,
# record a batch error instead of raising, ...) belongs to the server code that legitimately needs
# it. That code wraps its save in ``with server_context(<name>):`` and the validation reads
# ``in_server_context(<name>)``. The marker lives in ``frappe.flags`` only, so it is never a field
# or an attribute of the document and request data cannot set it (see ``flow_is_running``).
# Names are a closed set: a misspelt name raises instead of silently making a shortcut dead.

_CONTEXT_KEY = "validation_server_contexts"

MEMBER_SYSTEM_UPDATE = "member_system_update"  # fee permission/reason checks for system fee writes
MEMBER_CSV_IMPORT = "member_csv_import"  # same checks, plus the application-status default, for imports
MEMBER_TERMINATION_FINAL_STATUS = "member_termination_final_status"  # value: the status to end on
DUES_SCHEDULE_IGNORE_PERMISSIONS = "dues_schedule_ignore_permissions"
DUES_SCHEDULE_SKIP_MEMBERSHIP_VALIDATION = "dues_schedule_skip_membership_validation"
DUES_SCHEDULE_SKIP_MINIMUM_VALIDATION = "dues_schedule_skip_minimum_validation"
MEMBERSHIP_CSV_IMPORT = "membership_csv_import"  # back-dated start date keeps the renewal date current
MEMBERSHIP_ENDED_ON = "membership_ended_on"  # value: the day an imported Lifetime membership ended
AMENDMENT_FORCE_APPLY = "amendment_force_apply"
AUTOMATED_BATCH_PROCESSING = "automated_batch_processing"

SERVER_CONTEXT_NAMES = frozenset(
    {
        MEMBER_SYSTEM_UPDATE,
        MEMBER_CSV_IMPORT,
        MEMBER_TERMINATION_FINAL_STATUS,
        DUES_SCHEDULE_IGNORE_PERMISSIONS,
        DUES_SCHEDULE_SKIP_MEMBERSHIP_VALIDATION,
        DUES_SCHEDULE_SKIP_MINIMUM_VALIDATION,
        MEMBERSHIP_CSV_IMPORT,
        MEMBERSHIP_ENDED_ON,
        AMENDMENT_FORCE_APPLY,
        AUTOMATED_BATCH_PROCESSING,
    }
)


# Contexts that shortcut a check on ONE named document (a dues schedule being edited, a member being
# terminated). Entering one without a subject would silently cover every document saved inside the block, so
# ``server_context`` refuses it: pass the saved name, or ``ANY_DOCUMENT`` where covering every document is meant.
SUBJECT_REQUIRED_NAMES = frozenset(
    {
        MEMBER_TERMINATION_FINAL_STATUS,
        MEMBER_SYSTEM_UPDATE,
        MEMBER_CSV_IMPORT,
        MEMBERSHIP_CSV_IMPORT,
        MEMBERSHIP_ENDED_ON,
        DUES_SCHEDULE_IGNORE_PERMISSIONS,
        DUES_SCHEDULE_SKIP_MEMBERSHIP_VALIDATION,
        DUES_SCHEDULE_SKIP_MINIMUM_VALIDATION,
    }
)


class _AnyDocument:
    def __repr__(self):
        return "ANY_DOCUMENT"


ANY_DOCUMENT = (
    _AnyDocument()
)  # explicit "every document": the only way to enter a subject-required name globally


def _known_context(name):
    if name not in SERVER_CONTEXT_NAMES:
        raise ValueError(f"unknown server context {name!r}")
    return name


@contextmanager
def server_context(name, subject=None, value=True):
    """Mark validation context ``name`` active for the duration of the block (nestable).

    ``subject`` limits the context to the document with that name (an entry without a subject
    applies to every document saved inside the block); ``value`` is what ``server_context_value``
    returns. The previous state is restored on every exit, exceptions included.

    Names in ``SUBJECT_REQUIRED_NAMES`` refuse a missing subject (an unsaved document has no name yet, and
    ``None`` would silently make the context global); ``ANY_DOCUMENT`` says global on purpose.
    """
    _known_context(name)
    if name in SUBJECT_REQUIRED_NAMES and not subject:
        raise ValueError(
            f"server context {name!r} needs the name of the document it covers (or ANY_DOCUMENT)"
        )
    previous = frappe.flags.get(_CONTEXT_KEY) or ()
    frappe.flags[_CONTEXT_KEY] = (*previous, (name, subject, value))
    try:
        yield
    finally:
        frappe.flags[_CONTEXT_KEY] = previous


def server_context_value(name, subject=None, default=None):
    """The value of the innermost active ``name`` context that covers ``subject``, else ``default``.

    Reads ``frappe.flags`` alone, never the document or ``doc.flags``: both can carry values that
    arrived with the document being saved.
    """
    _known_context(name)
    for entry_name, entry_subject, value in reversed(frappe.flags.get(_CONTEXT_KEY) or ()):
        if entry_name == name and (entry_subject is ANY_DOCUMENT or entry_subject in (None, subject)):
            return value
    return default


def in_server_context(name, subject=None):
    """True only inside a server-side ``with server_context(name):`` block covering ``subject``."""
    return bool(server_context_value(name, subject, default=False))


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


def is_correction_by_hand(doc):
    """True when Administrator saves ``doc`` outside every status flow: no import, sync or termination."""
    return frappe.session.user == "Administrator" and not (
        frappe.flags.get(_FLAGS_KEY) or doc.flags.get(_FLAGS_KEY)
    )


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
