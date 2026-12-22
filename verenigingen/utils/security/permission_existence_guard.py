"""Shared no-oracle wrapper for ``frappe.has_permission(doctype, ptype, name)``.

``frappe.has_permission(doctype, ptype, name)`` loads the named document
internally (``frappe.get_lazy_doc``) before consulting the permission tables,
whenever ``name`` is a raw string/int rather than an already-loaded Document
object. That load raises ``frappe.DoesNotExistError`` for an unknown name,
while the identical call returns plain ``False`` for a real-but-forbidden one
-- two different outcomes for the identical "can I access this id" question
(#1401, #1411).

``frappe.throw()`` (raised by the internal document load) also appends a
``"<DocType> <name> not found"`` entry to ``frappe.message_log`` BEFORE
raising, so catching the exception alone is not enough: that entry would
still ride along in ``_server_messages`` on an unknown id and not on a
foreign one, reopening the oracle in the response body even though the
exception itself is masked. A single ``frappe.clear_last_message()`` is not
sufficient either: ``frappe.has_permission``'s own internal message
composition (recomputing ``has_permission(doctype)`` with no ``doc``, to
decide whether to name the document in its own diagnostic) makes an
unrelated, unsuppressable recursive call that can queue its OWN message on
the SUCCESS/False path too, whenever the caller's role holds no blanket
doctype-level grant. So both branches are trimmed back to the
``message_log`` length captured before the call, discarding whatever
``frappe.has_permission`` queued on EITHER path.

This is the same pattern ``verenigingen.api.team_management.
_require_team_permission`` introduced for #1401 (PR #1416) and
``verenigingen.utils.security.core_client_permission_oracle`` applies (with
extra Administrator / DocType-existence re-raise handling of its own, needed
there because that module reproduces Frappe core's exact RPC contract) for
the equivalent core RPCs (#1430/#1436). Extracted here so every other
caller-supplied-name site in the app (#1411's census) shares one
implementation instead of a fourth copy of the same few lines.

KNOWN RESIDUAL (#1947, accepted as won't-fix by the maintainer 2026-12-04):
the number of SQL queries still differs between the two cases. An unknown
name stops at the existence lookup (1 query); a real forbidden name goes on
to load the document and run the permission tables plus the doctype's own
``has_permission`` hook (3 vs 1 for Chapter and Member on Frappe 16.63.1;
up to 5-6 vs 1 counted as MariaDB ``Questions`` for hook-heavy doctypes).
The gap is data- and caller-dependent, so padding cannot equalise it, and
the alternatives (synthetic empty doc, doctype-level check first) change the
allow/deny decision. It is about 1 ms, below HTTP jitter, and a caller with
blanket read learns nothing from it. The return value, the exception and
``message_log`` ARE equal. Pinned by
``tests/security/test_permission_existence_guard_query_residual_1947.py``.

Does NOT change behaviour for the literal "Administrator" user:
``frappe.permissions.has_permission`` short-circuits to ``True`` for
Administrator before ever touching the document, so it never raises here
regardless of ``name`` -- a subsequent ``frappe.get_doc`` still surfaces the
ordinary "not found" for a truly unknown id if the caller goes on to load it.
"""

import re

import frappe
from frappe import _


def permission_allowed_without_oracle(doctype: str, ptype: str, name) -> bool:
    """True/False, refusing IDENTICALLY for an unknown ``name`` and a
    real-but-forbidden one -- never raises ``frappe.DoesNotExistError``.

    Any OTHER exception (a deadlock/timeout, a hook error, ...) still
    propagates unchanged; only ``frappe.DoesNotExistError`` is folded into
    ``False``. Callers that need a distinguishable message for a refusal
    should build it themselves from ``doctype``/``ptype``/``name`` -- this
    helper only answers the yes/no question without leaking which branch
    produced it.
    """
    log_len = len(frappe.message_log)
    try:
        allowed = frappe.has_permission(doctype, ptype, name)
    except frappe.DoesNotExistError:
        allowed = False
    finally:
        del frappe.message_log[log_len:]
    return allowed


# Doctypes whose own-record READ is settled ("a member sees their own records", #965 ruling): the
# Member itself, and the member-linked records a member sees on their own dashboard. Value = the
# field naming the owning Member (None: the record IS the Member). Deliberately a short allow-list:
# a member does NOT get this for termination requests or sync events, whose own rules are stricter.
_OWN_RECORD_MEMBER_FIELD = {
    "Member": None,
    "Membership": "member",
    "Membership Dues Schedule": "member",
    "Donor": "member",
}


def caller_owns_member_record(doctype: str, name, user: str | None = None) -> bool:
    """Is ``name`` (a ``doctype`` row) the session user's own Member, or that Member's own record?

    Identity is ``Member.user`` only (#2205, no email fallback). Needed because the Member DocPerm
    for the member role is ``if_owner``: Frappe refuses a member whose Member row was created by
    staff or the application flow (owner != user) before ``has_member_permission`` can grant, yet
    the settled rule is that a member sees their own records, and the list scoping already says so.
    Unknown names are simply "not the caller's own": no oracle.
    """
    if doctype not in _OWN_RECORD_MEMBER_FIELD or not name:
        return False
    from verenigingen.utils.member_utils import get_member_name_for_board_access

    own_member = get_member_name_for_board_access(user or frappe.session.user)
    if not own_member:
        return False
    field = _OWN_RECORD_MEMBER_FIELD[doctype]
    if field is None:
        return name == own_member
    return frappe.db.get_value(doctype, name, field) == own_member


def require_record_permission(doctype: str, name, ptype: str = "read", message: str | None = None) -> None:
    """Refuse unless the caller holds ``ptype`` on the one record ``name`` (#965).

    The security-tier decorators only ask what KIND of user the caller is. This asks whether the
    caller may touch THIS record, through ``frappe.has_permission(doctype, ptype, name)``: the form
    that reaches the row-level rules in ``permissions.py`` (own record, own chapter's board, staff).
    The doctype-level form without a name only asks for a blanket grant, which a board member of ANY
    chapter holds.

    READ also passes for the caller's own Member record (``caller_owns_member_record``), whatever
    ``owner`` says. Write never does.

    An unknown ``name`` and a forbidden one end in the same PermissionError, message and
    message_log, via ``permission_allowed_without_oracle``. The record is not loaded here, so a
    caller that goes on to load it keeps its own not-found handling for the one user who can get
    that far (Administrator, whom ``has_permission`` lets through unconditionally).
    """
    if not name:
        frappe.throw(message or _("You do not have permission to access this record"), frappe.PermissionError)
    if ptype == "read" and caller_owns_member_record(doctype, name):
        return
    if not permission_allowed_without_oracle(doctype, ptype, name):
        frappe.throw(message or _("You do not have permission to access this record"), frappe.PermissionError)


def scope_condition_for_alias(doctype: str, alias: str) -> str:
    """SQL fragment limiting a raw-SQL read of ``doctype`` to the rows the session user may read (#965).

    ``frappe.get_list`` applies ``permission_query_conditions``; ``frappe.db.sql`` never does. This runs
    the same hooks for the session user and re-points their ``tab<DocType>.col`` references at the alias
    the query gave that table. Returns "" for an unrestricted user (admin roles): callers append
    ``AND <fragment>`` only when it is non-empty. Fails closed: a hook that raises propagates, and a
    user the hook matches to no rows gets its ``1=0``.

    Quoting: the hooks build their literals with ``frappe.db.escape``, which already doubles a ``%``
    (measured: an e-mail ``a%b`` comes back ``'a%%b'``), i.e. the fragment is written for a query run
    WITH a params argument, as every caller here does except ``find_all_stuck_schedules``. Doubling
    again would turn ``a%b`` into ``a%%b`` after formatting and stop matching the own row, so this
    function does not touch the text.
    """
    table = re.escape(f"`tab{doctype}`")
    parts = []
    for method in frappe.get_hooks("permission_query_conditions", {}).get(doctype, []):
        condition = frappe.get_attr(method)(frappe.session.user)
        if condition:
            parts.append(re.sub(table + r"\.", f"`{alias}`.", condition))
    return " AND ".join(f"({part})" for part in parts)
