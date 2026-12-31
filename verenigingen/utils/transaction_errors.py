"""Database errors that must never be logged-and-swallowed.

A handler that catches one of these, writes an Error Log row and carries on is not
degrading gracefully -- it is continuing against state the server has already thrown
away, and the write it performs to record the failure is itself issued on that broken
transaction.

The two members differ in how much they destroy, which is why the name is
"non-resumable" rather than "rolls everything back":

* ``QueryDeadlockError`` (MariaDB 1213) -- the server picks a victim and rolls the
  ENTIRE transaction back, savepoints included. Nothing the caller wrote earlier in
  the request survives, and ``rollback(save_point=...)`` afterwards raises 1305.
* ``QueryTimeoutError`` (MariaDB 1205) -- with ``innodb_rollback_on_timeout=OFF``
  (the default; confirmed on this deployment) only the failed statement is rolled
  back. The transaction is still live, but the unit of work is now half-applied,
  which is not a state any caller here is written to reason about.

So: neither is safe to resume from, and both must propagate to whoever owns the
transaction boundary. Retrying in place is not an option for 1213 -- the savepoints
are gone -- so the only correct response is to abandon the unit of work and let the
caller restart it.

This is deliberately a superset of ``retry_utilities.is_deadlock_error()``, which
answers a different question ("may I retry this statement?") and matches on 1213
only, partly by string.

A third condition belongs in this same "must propagate" family but cannot join the
``NON_RESUMABLE_DB_ERRORS`` tuple above, because it has no type to join it with:

* MariaDB **1969** (``max_statement_time`` exceeded) -- frappe's dispatch
  (``frappe/database/database.py``) wraps 1213 and 1205 into
  ``QueryDeadlockError``/``QueryTimeoutError`` but does not do the same for 1969; it
  stays a raw driver ``OperationalError``, the same class as many ordinary,
  resumable errors. So no ``except`` clause can single it out by type, and
  ``is_statement_timeout`` below checks the error code instead. Measured on
  test_site_8 (10.11.14-MariaDB): unlike 1213, a 1969 does NOT roll back the whole
  transaction -- ``ROLLBACK TO SAVEPOINT`` after one still succeeds, and a plain
  ``SELECT 1`` on the same connection immediately afterward still works. It behaves
  like 1205: the killed statement's own effects are undone, the transaction and its
  savepoints are still live, and the caller is the only frame that can decide
  whether to retry or abort. #1352.
"""

import re
from contextlib import contextmanager

import frappe
import pymysql

NON_RESUMABLE_DB_ERRORS = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)

# Base class(es) of every SQL error the driver raises. frappe picks the driver at runtime
# (mysqlclient by default, and in CI; PyMySQL otherwise) and ``frappe.db.OperationalError`` /
# ``ProgrammingError`` ... are the ACTIVE driver's classes. The two drivers' hierarchies are
# unrelated (measured: a MySQLdb error is not a ``pymysql.err.DatabaseError``), so both bases
# are listed. ``frappe.db`` and ``frappe`` expose NO ``DatabaseError`` of their own, so
# ``except frappe.db.DatabaseError`` raises AttributeError (#2700). The tuple does NOT cover
# ``NON_RESUMABLE_DB_ERRORS``: frappe's dispatch converts 1213/1205 into those, and both derive
# from plain ``Exception`` (measured), so a handler that wants them to escape must still not
# sit behind a broader ``except Exception``.
DATABASE_ERROR = (pymysql.err.DatabaseError,)
try:
    import MySQLdb

    DATABASE_ERROR = (MySQLdb.DatabaseError, *DATABASE_ERROR)
except ImportError:  # PyMySQL-only install
    pass

# MariaDB "SAVEPOINT <name> does not exist". Canonical home: financial_history_batch_processor
# had the only correct copy and now imports these from here.
SAVEPOINT_DOES_NOT_EXIST = 1305

# MariaDB "max_statement_time exceeded". See the module docstring for why this is a
# code check, not a member of NON_RESUMABLE_DB_ERRORS.
STATEMENT_TIMEOUT = 1969


# CR_SERVER_GONE_ERROR / CR_SERVER_LOST -- MySQL client-side codes for a lost connection (#731).
# Neither driver wraps them into QueryDeadlockError/QueryTimeoutError: they surface as a plain
# OperationalError, so like 1969 below this is a code check and not a member of
# NON_RESUMABLE_DB_ERRORS (widening that tuple needs a sweep of every site that catches it).
CONNECTION_LOST_ERROR_CODES = (2006, 2013)


def mysql_error_code(exc):
    """First positional arg of a MySQLdb-style error, or None."""
    args = getattr(exc, "args", None)
    return args[0] if args else None


def is_connection_lost(exc) -> bool:
    """True for a lost MySQL connection (2006/2013) on either driver backend.

    The isinstance check matters: matching on args[0] alone would also fire on
    e.g. a KeyError(2006) from an id-keyed dict -- an unrelated bug that happens
    to share a first arg with the driver code, not a connection loss.
    frappe.db.OperationalError resolves to the configured backend's real class
    (MySQLdb.OperationalError or pymysql.OperationalError), so this stays
    driver-agnostic.
    """
    return (
        isinstance(exc, frappe.db.OperationalError) and mysql_error_code(exc) in CONNECTION_LOST_ERROR_CODES
    )


def reraise_if_connection_lost(exc):
    """Re-raise ``exc`` unchanged when the connection is gone. Call inside ``except``."""
    if is_connection_lost(exc):
        raise exc


def is_statement_timeout(exc) -> bool:
    """True if *exc* is a MariaDB 1969 (``max_statement_time`` exceeded).

    Checks ``exc.args`` directly rather than calling
    ``frappe.db.is_statement_timeout`` (which does the same thing for the MariaDB
    backend), for the same reason ``mysql_error_code`` and ``SAVEPOINT_DOES_NOT_EXIST``
    above do: a pure error-code predicate has no ``frappe.db`` dependency at all, so it
    needs no live connection and cannot be affected by whatever state that connection
    is in.
    """
    return mysql_error_code(exc) == STATEMENT_TIMEOUT


def release_savepoint_if_present(save_point):
    """``RELEASE SAVEPOINT`` on the success path, tolerating a savepoint a commit took.

    The mirror of rollback_to_savepoint for the other exit: a nested commit clears the
    savepoint stack, so an otherwise-successful unit of work can find its savepoint gone at
    release time. Failing there would fail an import whose rows are already persisted.

    Unlike the rollback case there is no exception in flight to protect, so this is purely
    about not inventing a failure. Returns True if the release happened.
    """
    try:
        frappe.db.release_savepoint(save_point)
        return True
    except Exception as release_error:  # non-resumable-ok: this IS the canonical copy
        if mysql_error_code(release_error) != SAVEPOINT_DOES_NOT_EXIST:
            raise
        frappe.logger().info(
            f"Savepoint {save_point} was already released by a nested commit; "
            "the work it covered is already persisted."
        )
        return False


def safe_savepoint_name(prefix: str, identifier=None) -> str:
    """Build a MariaDB-safe savepoint identifier from a prefix and a document/gateway id.

    ``frappe.db.savepoint()`` interpolates the name unquoted into ``SAVEPOINT <name>``, so a
    hyphenated doc name (``ICT-1261``, ``PONTO-PAY-6206``, Pay.nl ``EX-1234-5678``) is a
    MariaDB 1064. Every non-alphanumeric character becomes an underscore (#1898).
    """
    ident = "unknown" if identifier is None else str(identifier)
    return re.sub(r"[^0-9A-Za-z_]", "_", f"{prefix}_{ident}")


def rollback_to_savepoint(save_point):
    """``ROLLBACK TO SAVEPOINT`` from inside an ``except``, without replacing the error.

    A raise from inside an ``except`` block replaces the exception being handled, and this
    statement has two ways to raise 1305 for reasons that have nothing to do with the
    failure being handled:

    * **a 1213 deadlock** -- the server rolls the whole transaction back and discards every
      savepoint in it. Measured on test_site_1 with two contending connections: the
      victim's savepoint is gone, a non-victim control's survives, so the loss is the
      deadlock's doing and not "savepoints do not work here";
    * **a nested commit** -- any commit clears the savepoint stack, so a helper that commits
      internally takes its caller's savepoint with it. Not hypothetical: mt940_import hit
      it and hand-wrote this function twice.

    In both cases the 1305 masks the real error, and every guard keyed on the real error's
    TYPE then evaluates False -- which is how #481's guard could be correctly placed on 50
    endpoints and still never fire for the one class it exists to catch (#561).

    Returns True if the rollback happened, False if the savepoint was already gone.
    Anything other than a missing savepoint still propagates: this hides one specific,
    diagnosed condition, not savepoint bugs in general.
    """
    try:
        frappe.db.rollback(save_point=save_point)
        return True
    except Exception as rollback_error:  # non-resumable-ok: this IS the canonical copy
        # Matched on the error CODE, never on "does not exist" in the message: frappe's own
        # DoesNotExistError says exactly that, and swallowing one here would hide the very
        # kind of failure this function exists to preserve. Measured on test_site_1 -- the
        # driver raises OperationalError with args (1305, 'SAVEPOINT x does not exist'), so
        # the code is always present and a message fallback would be dead code.
        if mysql_error_code(rollback_error) != SAVEPOINT_DOES_NOT_EXIST:
            raise
        # All 22 callers discard the return value, so without this the fact that the
        # rollback did NOT happen is recorded nowhere -- and at the sites that swallow and
        # report a structured failure ("import failed and rolled back") that sentence is
        # then untrue. Error Log is MyISAM, so this lands whatever the transaction is doing.
        frappe.log_error(
            message=f"Savepoint {save_point} was already gone, so nothing was rolled back.",
            title="Savepoint rollback skipped",
        )
        return False


def insert_and_submit_atomically(doc, reload_before_submit=False):
    """Insert and submit as one unit: a failed submit must leave no draft behind.

    A submit precondition can only answer "may this user submit this DOCTYPE?", which
    is the only question askable before the document exists. It cannot see the
    document-level reasons a submit throws - a frozen account, a closed accounting
    period, a Company User Permission, an ERPNext validation that only runs on submit.
    Those fail BETWEEN insert() and submit(), and insert() has already written the row.

    Frappe offers no protection here: Document._save() calls set_docstatus() ->
    db_update() and only then run_post_save_methods(), and there is no savepoint
    anywhere in Document.save/submit. So a throw inside on_submit leaves docstatus=1
    written with no GL entries, and PaymentEntry.on_submit runs update_payment_requests()
    and update_payment_schedule() BEFORE make_gl_entries(), so those land too. Callers
    that swallow the exception then leave that row behind permanently - and a
    docstatus=1-without-GL row satisfies the very dedup guards meant to trigger a retry.

    The exception is re-raised rather than swallowed: the caller must still record the
    operation as failed. Frappe's own ``savepoint`` context manager is not usable here
    because it swallows what it catches, which would let a caller report success naming
    a document that no longer exists.

    ``reload_before_submit`` keeps the ``insert(); reload(); submit()`` shape of callers that
    reload to dodge #609 (whole-second ``modified`` -> TimestampMismatchError on submit); the
    reload runs inside the same savepoint.

    Extracted from BankTransactionReconciliationManager._insert_and_submit, which was
    the only correct implementation in the codebase while every gateway path went
    without one.
    """
    if reload_before_submit:
        _atomically(doc.insert, doc.reload, doc.submit)
    else:
        _atomically(doc.insert, doc.submit)


def submit_atomically(doc):
    """Submit inside a savepoint, so a failed submit leaves the DRAFT intact.

    For callers that treat an unsubmitted draft as a legitimate outcome (graceful
    degradation on a missing submit permission). Without this a throw inside on_submit
    leaves docstatus=1 with no GL entries, which is not a draft and not a submitted
    entry - it is a row that satisfies dedup guards while having posted nothing.
    """
    _atomically(doc.submit)


@contextmanager
def atomic_status_transition(savepoint_prefix: str):
    """Scope an arbitrary block -- typically a status mutation plus a side effect
    it triggers, such as Payment Entry creation -- as one savepoint-protected unit.

    The context-manager sibling of ``_atomically``/``insert_and_submit_atomically``
    below: those take callables to run in sequence (``doc.insert``, ``doc.submit``),
    this wraps an arbitrary ``with`` block, which is what a caller needs when the
    atomic unit spans more than one document (e.g. this doc's own ``self.save()``
    plus a Payment Entry it creates as a side effect).

    On any failure inside the block, rolls back to the savepoint taken at entry and
    re-raises, so the caller sees the failure and any status mutation made inside
    the block is undone -- rather than a status write (e.g. "Executed") committing
    while the side effect it implies (e.g. a Payment Entry) silently did not happen.
    On success, releases the savepoint.

    Extracted from PontoPaymentRequest._atomic_status_transition() (#1323) when
    PontoPaymentLink needed the identical mechanism (#1362) -- two per-doctype
    copies of this exact body would have been the class of bug this file's other
    helpers already exist to prevent. Callers keep their own doctype-specific
    docstring explaining WHY the transition matters for them; only the savepoint
    mechanics live here.
    """
    savepoint = f"{savepoint_prefix}_{frappe.generate_hash(length=10)}"
    frappe.db.savepoint(savepoint)
    logged = len(frappe.local.message_log)
    try:
        yield
    except NON_RESUMABLE_DB_ERRORS:
        # A 1213/1205 has already destroyed (1213) or half-applied (1205) the
        # transaction server-side; ROLLBACK TO SAVEPOINT here would raise 1305 and
        # replace this error instead of propagating it.
        raise
    except Exception:
        rollback_to_savepoint(savepoint)
        # Success toasts (msgprint alert=1, e.g. ERPNext's "Item Price added for ...") announce
        # writes this rollback just undid (#4213). Dialogs and thrown errors stay: they are
        # what the caller's own failure handling may still want the user to see.
        # (A frappe.clear_messages() inside the block would make `logged` stale: harmless, cosmetic.)
        frappe.local.message_log[logged:] = [
            m for m in frappe.local.message_log[logged:] if not (isinstance(m, dict) and m.get("alert"))
        ]
        raise
    else:
        frappe.db.release_savepoint(savepoint)


def _atomically(*operations):
    savepoint = f"atomic_{frappe.generate_hash(length=8)}"
    frappe.db.savepoint(savepoint)
    try:
        for operation in operations:
            operation()
    except NON_RESUMABLE_DB_ERRORS:
        # A 1213 has already rolled the entire transaction back, savepoints included,
        # so rolling back to this one would raise 1305 on top of the real error and
        # hide it. There is nothing left to undo.
        raise
    except Exception:
        rollback_to_savepoint(savepoint)
        raise
    else:
        frappe.db.release_savepoint(savepoint)
