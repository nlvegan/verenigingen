# Copyright (c) 2025, Vegan Netwerk Nederland and contributors
# For license information, please see license.txt

"""
Service User Helper

Resolves the configured service user (e.g. the webhook user). There is NO fallback:
a missing, unset, disabled or unreadable user means "no service user", never
Administrator (#1876).
"""

from contextlib import contextmanager
from functools import partial, wraps

import frappe


class ServiceUserUnavailable(Exception):
    """No usable service user is configured.

    Deliberately a plain Exception, not frappe.ValidationError: ``frappe.throw`` appends
    its message to ``message_log``, which the framework serialises into the
    ``_server_messages`` of an anonymous webhook caller's response. The reason goes to
    the Error Log only.
    """


def _lookup_service_user(settings_doctype: str, user_field: str) -> tuple[str | None, str]:
    """(user, "") when usable, else (None, why). Never raises."""
    messages_before = len(frappe.local.message_log or [])
    try:
        configured = frappe.db.get_single_value(settings_doctype, user_field)
        if not configured:
            return None, f"{user_field} is not set in {settings_doctype}"
        if configured == "Administrator":
            # The ruling is never Administrator, whether by fallback or by configuration.
            return None, f"{user_field} in {settings_doctype} names Administrator, which is never used"
        if frappe.db.get_value("User", configured, "enabled"):
            return configured, ""
        return None, f"'{configured}' is disabled or does not exist"
    except Exception as e:
        # a failed lookup may have frappe.throw()n on the way (a missing doctype does),
        # and that message would surface in an anonymous caller's _server_messages
        del (frappe.local.message_log or [])[messages_before:]
        return None, f"reading {user_field} from {settings_doctype} raised {type(e).__name__}: {e}"


def get_service_user(
    settings_doctype: str,
    user_field: str,
    service_name: str,
    fallback_user: str | None = None,
) -> str | None:
    """
    Get the configured service user, or None when there is no usable one.

    Reads a user from a settings DocType and validates it exists and is enabled. It never
    elevates: no Administrator fallback, whatever the reason (unset, disabled, deleted,
    or a lookup that raises). A setting that names Administrator counts as no user. Writes no Error Log row and does not raise; a caller that
    must refuse without a user uses ``require_service_user``.

    Args:
        settings_doctype: DocType to read settings from (e.g., "Verenigingen Payments Settings")
        user_field: Field name containing the user (e.g., "webhook_user")
        service_name: Human-readable service name (e.g., "Ponto Webhook"); only
            ``require_service_user`` uses it, kept so both share one call shape
        fallback_user: Kept for signature compatibility. Must be None: any other value
            (Administrator included) raises ValueError.

    Returns:
        str | None: Valid username, or None when no usable user is configured

    Raises:
        ValueError: If a fallback_user is passed

    Example - set the identity INSIDE the job, never via an enqueue kwarg:

        def my_job(some_arg):
            frappe.set_user(require_service_user(
                settings_doctype="Verenigingen Payments Settings",
                user_field="webhook_user",
                service_name="Ponto Webhook",
            ))
            ...

        frappe.enqueue("path.to.my_job", some_arg=x, queue="short")

    `frappe.enqueue(..., user=user)` does NOT work and is not a no-op: enqueue has no
    `user` parameter (frappe/utils/background_jobs.py:76-93), so it lands in **kwargs
    and execute_job passes it to the job function (`retval = method(**kwargs)`) - a
    TypeError in the worker, where the enqueuing request cannot see it. The worker's
    identity comes from `queue_args["user"] = frappe.session.user`, i.e. whoever
    enqueued, which for an allow_guest webhook is Guest. This example previously showed
    the broken form and it was copied to three call sites.
    """
    if fallback_user is not None:
        raise ValueError(f"{service_name}: get_service_user no longer supports a fallback user (#1876)")
    return _lookup_service_user(settings_doctype, user_field)[0]


def require_service_user(settings_doctype: str, user_field: str, service_name: str) -> str:
    """The service user, or fail closed.

    With no usable user this writes an Error Log row (the operator-visible signal, with
    the reason) and raises ``ServiceUserUnavailable``. The caller must not write anything
    and, for a webhook, must answer non-2xx so the gateway redelivers.
    """
    user, reason = _lookup_service_user(settings_doctype, user_field)
    if user:
        return user
    frappe.log_error(
        title=f"{service_name}: no usable service user",
        message=(
            f"{reason}. {service_name} refused to run: there is deliberately no Administrator "
            f"fallback. Set an enabled user in {settings_doctype}.{user_field} (migrate "
            f"re-creates the webhook user unless disable_webhook_user_autosetup is set)."
        ),
    )
    raise ServiceUserUnavailable(f"{service_name}: no usable {user_field}")


def _stored_login(session_obj):
    """The stored data of this login as JSON text; None when the login has ended.

    Read from the database: a login that is not in Redis may still be valid (Redis was emptied)."""
    # sid_hash: newer Frappe versions store a hash instead of the sid
    stored_as = getattr(session_obj, "sid_hash", session_obj.sid)
    rows = frappe.db.sql("select sessiondata from tabSessions where sid=%s", stored_as)
    return (rows[0][0] or "{}") if rows else None


def _check_login_after_response(session_obj):
    """Compare the session with what is stored now, just before Frappe's own ``Session.update``.

    During the request that cannot be done well: the transaction does not see what other requests changed,
    and ``update()`` commits while the caller may still roll back.
    """
    # Runs after Session.update, which frappe.app put in the queue when the request was done
    frappe.local.request.after_response.add(partial(_forget_ended_login, session_obj))
    if frappe.local.session_obj is not session_obj or frappe.local.session.sid != session_obj.sid:
        return  # somebody logged in or out later in this request, or the user was switched again

    frappe.db.commit()  # to see what other requests changed; the request itself is done
    stored, data = _stored_login(session_obj), frappe.local.session.data
    if stored is None:
        frappe.local.session.data = frappe._dict()
        return
    stored_token = frappe.parse_json(stored).get("csrf_token")
    if stored_token != data.get("csrf_token"):
        # A secured endpoint called in the block stored its own token. The open page has the caller's token,
        # so store the caller's session again.
        data.csrf_token = data.get("csrf_token") or stored_token
        session_obj.update(force=True)


def _forget_ended_login(session_obj):
    """Removes the cached copy when the login no longer exists."""
    if _stored_login(session_obj) is None:
        frappe.cache.hdel("session", getattr(session_obj, "sid_hash", session_obj.sid))


def _put_session_back(session_obj, user, sid, data, lang):
    """The last step of ``restoring_session_user``."""
    current = getattr(frappe.local, "session_obj", None)
    if current is not None and current is not session_obj:
        # Somebody logged in or out in the block: that session counts. Only undo a switch made after it.
        if frappe.local.session.user != current.user:
            frappe.set_user(current.user)
            frappe.local.session.sid = current.sid
        return

    session = frappe.local.session
    # set_user also clears the caches of roles and permissions, but it wipes form_dict and jenv too, so
    # only call it when the block switched user (it then left another user, or other data)
    if session.user != user or session.data is not data:
        frappe.set_user(user)
    session.sid, frappe.local.lang = sid, lang

    # A job, an API key and a Guest have no login: their sid is not the one of session_obj, or is "Guest"
    if session_obj is not None and sid == session_obj.sid != "Guest":
        after_response = getattr(getattr(frappe.local, "request", None), "after_response", None)
        check = (after_response, session_obj)
        if after_response is not None and getattr(frappe.local, "login_check_added", None) != check:
            frappe.local.login_check_added = check  # once per request, however often it switches user
            after_response.add(partial(_check_login_after_response, session_obj))
        if _stored_login(session_obj) is None:  # ended in the block
            session.data = frappe._dict()
            return
    session.data = data


@contextmanager
def restoring_session_user():
    """Put the request's own user, sid, session data and language back when the block ends.

    ``frappe.set_user`` rewrites the live session, resets ``session.sid`` to the username and
    empties ``session.data``, which holds the CSRF token, so all of them are restored, in a
    ``finally`` (#2275, #2515, #4942). The block may switch user as often as it likes and keep that
    user for as long as it runs. A login or logout in the block counts, and is not undone.
    """
    session = frappe.local.session
    original = (session.user, session.sid, session.data, frappe.local.lang)
    session_obj = getattr(frappe.local, "session_obj", None)
    try:
        yield
    finally:
        _put_session_back(session_obj, *original)


def restores_session_user(fn):
    """Decorator form of ``restoring_session_user`` for a handler that authenticates by
    ``set_user`` and must keep that user while it works (the Mollie and ING Checkout webhooks).

    Apply it INNERMOST, directly on the function and below the whitelist/security decorators,
    so they still see the caller's own session and whitelisting is untouched.
    """

    @wraps(fn)
    def wrapper(*args, **kwargs):
        with restoring_session_user():
            return fn(*args, **kwargs)

    return wrapper


@contextmanager
def acting_as_service_user(service_user: str | None):
    """Run a block as ``service_user`` and put the request's own session back afterwards.

    For an allow_guest request handler. ``frappe.set_user`` rewrites the live session, and
    ``frappe/app.py::sync_database`` queues ``Session.update`` after the response; that writes
    the CURRENT user's ``last_active``/``last_ip`` and returns early only for Guest. A handler
    that left the service user in place therefore recorded each anonymous visitor's address on
    the service account (#2275). ``set_user`` also resets ``session.sid`` to the username and
    empties ``session.data``, so those are restored too, not just the user.

    ``None`` runs the block unchanged (no usable service user, nothing to switch to).
    """
    if not service_user:
        yield
        return
    with restoring_session_user():
        frappe.set_user(service_user)
        yield
