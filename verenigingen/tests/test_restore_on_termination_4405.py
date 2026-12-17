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
from verenigingen.tests.utils.notification_state import restore_on_termination

def restore():
    open(sys.argv[1], "w").write("restored")

with restore_on_termination(restore):
    os.kill(os.getpid(), getattr(signal, sys.argv[2]))
    open(sys.argv[1] + ".survived", "w").write("ran past the signal")
"""


class TestRestoreOnTermination4405(unittest.TestCase):
    def _run_child(self, signame):
        root = os.path.dirname(os.path.dirname(os.path.abspath(verenigingen.__file__)))
        marker = tempfile.mktemp(prefix="restore-4405-")
        self.addCleanup(lambda: [os.path.exists(f) and os.remove(f) for f in (marker, marker + ".survived")])
        env = {**os.environ, "PYTHONPATH": os.pathsep.join([root, os.environ.get("PYTHONPATH", "")])}
        proc = subprocess.run(
            [sys.executable, "-c", CHILD, marker, signame], env=env, capture_output=True, timeout=120
        )
        return proc, marker

    def test_sigterm_runs_the_restore_and_still_terminates_the_run(self):
        proc, marker = self._run_child("SIGTERM")
        self.assertTrue(os.path.exists(marker), proc.stderr.decode()[-800:])
        self.assertEqual(proc.returncode, -signal.SIGTERM, "the run must still die of SIGTERM")
        self.assertFalse(os.path.exists(marker + ".survived"), "control: nothing ran past the signal")

    def test_sigint_runs_the_restore_and_still_terminates_the_run(self):
        proc, marker = self._run_child("SIGINT")
        self.assertTrue(os.path.exists(marker), proc.stderr.decode()[-800:])
        self.assertEqual(proc.returncode, -signal.SIGINT)
