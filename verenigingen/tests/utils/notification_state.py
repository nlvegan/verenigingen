"""Let a test own the notification state its "the email was sent" claim depends on (#2010).

``EmailService`` reports a send it did not make (key disabled or unseeded, recipient in
cooldown, recipient opted out) as ``success=True`` with ``data["skipped"]``. A test that asserts
only success therefore passes without a mail ever being built, on whichever site has no
Email Notification Type row for its key. Local sites carry none, CI's fresh installs carry all of
them (#1998), so the same test checks different things in the two places.

``own_notification_keys`` makes the state the test's own: it seeds exactly the keys it names
(enabled, cooldown 0, so Redis is never read), switches the master switch on, and restores the
child rows and the switch afterwards. ``singleton_backup`` restores child tables since #2091, but it
commits, so it would make a leak permanent; this helper restores uncommitted instead (#2029, #2159).

Caveat: the restore is uncommitted, like the seed, so the surrounding rollback undoes both. A
``frappe.db.commit()`` inside the test body (or in code it calls) makes the seed permanent for every
later class, and the uncommitted restore cannot undo it. The helper does not commit to work around
that; it notices the commit at cleanup and fails the test, so the leak is loud instead of silent.
"""

import os
import signal
import sys
import threading
import traceback
from contextlib import contextmanager

import frappe

DOCTYPE = "Verenigingen Email Configuration"
# The keys the payment-reminder API tests send through (#2053).
PAYMENT_REMINDER_KEYS = ("payment_reminder_friendly", "payment_reminder_urgent", "payment_failure")


def own_notification_keys(test, *keys, commits=False):
    """Enable ``keys`` with no cooldown for ``test``; undo it (rows, master switch) afterwards.

    ``commits=True`` is for a test whose code under test rolls back fully (so an uncommitted seed
    would vanish) and which therefore must commit: the commit check is skipped because the commit is
    declared. The test commits the seed itself and registers a commit cleanup BEFORE calling this
    (cleanups are LIFO, so it runs after the restore and makes it permanent) (#1330).
    """
    from verenigingen.notification_registry import NOTIFICATION_KEYS
    from verenigingen.setup.notification_registry_setup import _registry_row

    config = frappe.get_single(DOCTYPE)
    snapshot = snapshot_notification_rows()
    master = config.master_email_enabled
    committed = []
    frappe.db.before_commit.add(lambda: committed.append(True))  # runs on commit, dropped on rollback
    test.addCleanup(_restore_notification_rows, snapshot, master, () if commits else committed)

    config.set("notification_types", [r for r in config.notification_types if r.notification_key not in keys])
    for key in keys:
        row = _registry_row(key, NOTIFICATION_KEYS[key])
        row["cooldown_minutes"] = 0
        config.append("notification_types", row)
    config.master_email_enabled = 1
    config.save()


def snapshot_notification_rows():
    """Raw copy of the Email Notification Type rows, names and timestamps included."""
    return frappe.get_all(
        "Email Notification Type",
        filters=_row_filters(),
        fields=["*"],
        order_by="idx asc",
        limit_page_length=0,
    )


def restore_notification_rows(rows):
    """Put a ``snapshot_notification_rows`` copy back UNCOMMITTED, byte for byte (#2159).

    For a test whose own body does not commit (or whose commit is the harness's, at teardown): the
    surrounding rollback then undoes the edit and this restore leaves nothing behind. Re-saving the
    document instead (``config.set(...)`` + ``save()``) mints new row names and ``modified`` stamps,
    and the harness's drain commit made those permanent: the rows kept their content and lost their
    identity on every run. ``singleton_backup`` restores byte for byte too, but it COMMITS, which
    would also make permanent whatever else the test left uncommitted; use it where the test commits.
    """
    from verenigingen.tests.fixtures.enhanced_test_factory import suspend_insert_capture

    frappe.db.delete("Email Notification Type", _row_filters())
    if rows:
        frappe.db.delete("Email Notification Type", {"name": ("in", [r["name"] for r in rows])})
    with suspend_insert_capture():
        for row in rows:
            frappe.get_doc({**row, "doctype": "Email Notification Type"}).db_insert()
    frappe.clear_document_cache(DOCTYPE, DOCTYPE)


def _row_filters():
    return {"parent": DOCTYPE, "parenttype": DOCTYPE, "parentfield": "notification_types"}


def queued_mail_count(recipient):
    """Email Queue rows addressed to ``recipient``: what a real send leaves behind."""
    return frappe.db.count("Email Queue Recipient", {"recipient": recipient})


def _restore_notification_rows(snapshot, master, committed=()):
    restore_notification_rows(snapshot)  # byte for byte: names and stamps too (#2159)
    frappe.db.set_single_value(DOCTYPE, "master_email_enabled", master)
    if committed:
        raise AssertionError(
            "frappe.db.commit() ran while own_notification_keys was active, so the seeded "
            "notification rows and master switch are now permanent for later tests; remove the "
            "commit from the test (or the code it calls) rather than from this check"
        )


LOCK_WAIT_SECONDS = 5


def _connection_id():
    """Server-side id of the current ``frappe.db`` connection, or None when there is none."""
    try:
        return frappe.db.sql("select connection_id()")[0][0]
    except Exception:
        return None


def _open_fresh_connection(abandon_id=None):
    """Point ``frappe.db`` at a new connection with a short lock wait and drop the old one.

    ``abandon_id`` is the old connection's server id. Its open transaction may hold the very row
    locks the restore needs (a nested caller's uncommitted write), and it cannot be rolled back
    from the handler without touching it, so the new connection KILLs it: the server rolls the
    transaction back and the locks go. The process is about to die, so nothing needs that connection.
    """
    frappe.connect(set_admin_as_user=False)
    frappe.db.sql(f"set session innodb_lock_wait_timeout = {LOCK_WAIT_SECONDS}")
    if abandon_id:
        try:
            frappe.db.sql(f"kill {int(abandon_id)}")
        except Exception:
            traceback.print_exc(file=sys.stderr)  # not fatal: the restore may still get its locks


@contextmanager
def restore_on_termination(restore):
    """Run ``restore`` if the process is told to stop (SIGTERM, SIGINT) while the block is open (#4405).

    For a test that COMMITS a canary state: ``addCleanup`` never runs when a ``timeout`` or a tool
    deadline terminates the run, so the committed canary (master switch 0, every cooldown 7777)
    stays on the site and every later run there sees mails silently skipped. Measured on
    test_site_23: SIGTERM during ``test_notification_seed_leak_2053`` left the master switch at 0
    and 112 of 114 cooldowns at 7777.

    The handler fires while the main connection may be in the middle of a query, so it must not
    use it (a restore on that connection raised and was swallowed; reviewer-measured, random kill
    63 s into a real run). It ignores further SIGTERM/SIGINT (a second signal must not re-run the
    restore), opens a FRESH connection (``frappe.connect`` replaces ``frappe.local.db``; the old
    one is KILLed by id so its open transaction cannot hold the locks the restore needs), sets
    ``innodb_lock_wait_timeout`` to ``LOCK_WAIT_SECONDS``, runs ``restore`` (which must commit) on
    it, and prints any failure to stderr. It then re-delivers the signal with its default action (unittest swallows
    ``SystemExit``), so the run still dies as the sender asked.

    Residual windows, not covered here: SIGKILL (uncatchable); a restore that cannot get the row
    locks another process holds within ``LOCK_WAIT_SECONDS`` (it times out, the error is printed, the
    canary stays). Measured without the KILL: a nested caller's uncommitted write made the restore
    time out 5 s after the signal and master stayed 0 (kill at 45 s into a real run). Both are
    healed by the NEXT run of the owning test (``heal_leaked_canary`` in ``test_notification_seed_leak_2053``). Off the main thread signals
    cannot be hooked, so the block runs unguarded there.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    main_connection_id = _connection_id()  # read now: the handler must not touch this connection

    def _restore_then_die(signum, frame):
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, signal.SIG_IGN)
        try:
            _open_fresh_connection(main_connection_id)
            restore()
        except BaseException:
            traceback.print_exc(file=sys.stderr)
            print("restore_on_termination: the restore FAILED, the site keeps the canary state", file=sys.stderr)
        finally:
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)

    previous = {sig: signal.signal(sig, _restore_then_die) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
