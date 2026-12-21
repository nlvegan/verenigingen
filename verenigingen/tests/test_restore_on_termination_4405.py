"""A test that commits a canary must put it back when the run is TERMINATED, not only when it finishes (#4405).

``test_notification_seed_leak_2053`` commits master switch 0 and cooldown 7777 on every registry row.
Its ``addCleanup`` never runs when ``timeout`` or a tool deadline sends SIGTERM, so test_site_23 was
left with every mail silently skipped. ``restore_on_termination`` runs the restore on SIGTERM/SIGINT.

The signal is delivered in a CHILD process (it would kill this runner) that opens the guard, writes a
marker from the restore, and signals itself. Nothing touches the database. The end-to-end effect on a
real site (master switch and cooldowns after a SIGTERM mid-run) is measured in the PR body.
"""

import os
import signal
import subprocess
import sys
import tempfile
import unittest

import verenigingen

CHILD = """
import os, signal, sys
from verenigingen.tests.utils import notification_state
from verenigingen.tests.utils.notification_state import restore_on_termination

notification_state._open_fresh_connection = lambda *a, **k: None  # no site in this child; the DB cases are below

def restore():
    open(sys.argv[1], "w").write("restored")

with restore_on_termination(restore):
    os.kill(os.getpid(), getattr(signal, sys.argv[2]))
    open(sys.argv[1] + ".survived", "w").write("ran past the signal")
"""

# The restore signals the process AGAIN while it runs, as a second `timeout`/Ctrl-C would.
REENTRANT_CHILD = CHILD.replace(
    'open(sys.argv[1], "w").write("restored")',
    'open(sys.argv[1], "a").write("x"); os.kill(os.getpid(), signal.SIGTERM)',
)


class TestRestoreOnTermination4405(unittest.TestCase):
    def _run_child(self, signame, child=CHILD):
        root = os.path.dirname(os.path.dirname(os.path.abspath(verenigingen.__file__)))
        # A private directory, not tempfile.mktemp (CodeQL py/insecure-temporary-file): the marker must
        # NOT exist until the child's restore writes it, so mkstemp's pre-created file would not do.
        tmpdir = tempfile.TemporaryDirectory(prefix="restore-4405-")
        self.addCleanup(tmpdir.cleanup)
        marker = os.path.join(tmpdir.name, "marker")
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([root, os.environ.get("PYTHONPATH", "")])}
        proc = subprocess.run(
            [sys.executable, "-c", child, marker, signame], env=env, capture_output=True, timeout=120
        )
        return proc, marker

    def test_sigterm_runs_the_restore_and_still_terminates_the_run(self):
        proc, marker = self._run_child("SIGTERM")
        self.assertTrue(os.path.exists(marker), proc.stderr.decode()[-800:])
        self.assertEqual(proc.returncode, -signal.SIGTERM, "the run must still die of SIGTERM")
        self.assertFalse(os.path.exists(marker + ".survived"), "control: nothing ran past the signal")

    def test_a_second_signal_during_the_restore_does_not_run_it_again(self):
        proc, marker = self._run_child("SIGTERM", child=REENTRANT_CHILD)
        self.assertEqual(open(marker).read(), "x", proc.stderr.decode()[-800:])

    def test_sigint_runs_the_restore_and_still_terminates_the_run(self):
        proc, marker = self._run_child("SIGINT")
        self.assertTrue(os.path.exists(marker), proc.stderr.decode()[-800:])
        self.assertEqual(proc.returncode, -signal.SIGINT)


class TestGuardRestoresHandlers4405(unittest.TestCase):
    """Entering and leaving the guard must leave this process's signal handlers as they were."""

    def _handlers(self):
        return signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)

    def test_handlers_are_put_back_after_a_normal_exit(self):
        from verenigingen.tests.utils.notification_state import restore_on_termination

        before = self._handlers()
        with restore_on_termination(lambda: None):
            self.assertNotEqual(self._handlers(), before, "control: the guard really installs handlers")
        self.assertEqual(self._handlers(), before)

    def test_handlers_are_put_back_after_a_raise(self):
        from verenigingen.tests.utils.notification_state import restore_on_termination

        before = self._handlers()
        with self.assertRaises(RuntimeError):
            with restore_on_termination(lambda: None):
                raise RuntimeError("boom")
        self.assertEqual(self._handlers(), before)


# Child process for the DB-backed cases: modes "race" (commit the canary, block in a long query, get
# SIGTERM from a timer), "lockrace" (the same, holding row locks), "killed" (commit the canary and die with no cleanup, like SIGKILL),
# "selftest" (run the real 2053 test with no callers) and "heal".
DB_CHILD = """
import os, signal, sys, threading
import frappe
mode, site, sites_path = sys.argv[1:4]
os.chdir(sites_path)
frappe.init(site, sites_path=sites_path)
frappe.connect()
from verenigingen.tests import test_notification_seed_leak_2053 as m
from verenigingen.tests.utils.notification_state import restore_on_termination
if mode == "race":
    master, rows = m.notification_state()
    m._create_canary_state()
    with restore_on_termination(lambda: m._cleanup_site_state(master, rows)):
        threading.Timer(1.0, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        frappe.db.sql("select sleep(30)")
elif mode == "lockrace":
    master, rows = m.notification_state()
    m._create_canary_state()
    with restore_on_termination(lambda: m._cleanup_site_state(master, rows)):
        # An uncommitted write holds row locks on the rows the restore must rewrite, as a nested caller's does.
        frappe.db.sql("update `tabEmail Notification Type` set cooldown_minutes = 1 where parent = %s", m.DOCTYPE)
        threading.Timer(1.0, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        frappe.db.sql("select sleep(30)")
elif mode == "killed":
    m._create_canary_state()
    os._exit(0)
elif mode == "selftest":
    import unittest
    m.CALLERS = []
    suite = unittest.TestLoader().loadTestsFromName(
        "test_no_caller_leaves_notification_state_behind", m.TestNotificationSeedLeak2053
    )
    sys.exit(0 if unittest.TextTestRunner(verbosity=0).run(suite).wasSuccessful() else 1)
elif mode == "heal":
    print("healed" if m.heal_leaked_canary() else "untouched")
"""


class TestCanaryOnARealSite4405(unittest.TestCase):
    """The race and the self-heal against the real database, in child processes (the parent never commits)."""

    def setUp(self):
        import frappe

        self.site = frappe.local.site
        self.sites_path = os.path.abspath(frappe.local.sites_path)
        self.addCleanup(self._child, "heal")  # a failing case must not leave the canary on the site
        self._child("heal")
        self.before = self._state()
        self.assertEqual(self.before[0], 1, "precondition: the site's master switch is on")

    def _child(self, mode):
        root = os.path.dirname(os.path.dirname(os.path.abspath(verenigingen.__file__)))
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([root, os.environ.get("PYTHONPATH", "")])}
        return subprocess.run(
            [sys.executable, "-c", DB_CHILD, mode, self.site, self.sites_path],
            env=env,
            capture_output=True,
            timeout=170,
            cwd=self.sites_path,
        )

    def _state(self):
        import frappe

        frappe.db.rollback()  # end this connection's snapshot so it reads what the child committed
        doctype = "Verenigingen Email Configuration"
        frappe.clear_document_cache(doctype, doctype)
        master = frappe.db.get_single_value(doctype, "master_email_enabled")
        rows = frappe.db.sql(
            "select name, cooldown_minutes from `tabEmail Notification Type` where parent = %s order by name",
            doctype,
        )
        return master, rows

    def test_sigterm_during_a_query_restores_the_committed_canary(self):
        proc = self._child("race")
        self.assertEqual(proc.returncode, -signal.SIGTERM, proc.stderr.decode()[-800:])
        self.assertEqual(self._state(), self.before, proc.stderr.decode()[-800:])

    def test_sigterm_while_the_dying_run_holds_row_locks_still_restores(self):
        proc = self._child("lockrace")
        self.assertEqual(proc.returncode, -signal.SIGTERM, proc.stderr.decode()[-800:])
        self.assertEqual(self._state(), self.before, proc.stderr.decode()[-800:])

    def test_a_killed_run_is_healed_and_a_sane_site_is_left_alone(self):
        self.assertEqual(self._child("heal").stdout.strip(), b"untouched", "control: a sane site")
        self._child("killed")
        self.assertEqual(self._state()[0], 0, "control: the canary really is committed")
        self.assertEqual(self._child("heal").stdout.strip(), b"healed")
        self.assertEqual(self._state()[0], 1)

    def test_the_2053_test_heals_before_it_snapshots(self):
        self._child("killed")
        proc = self._child("selftest")
        self.assertEqual(proc.returncode, 0, proc.stderr.decode()[-800:])
        self.assertEqual(self._state()[0], 1, "a canary recorded as the original would be restored as such")
