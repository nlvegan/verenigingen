"""The scoped sleep patches keep a stray thread's ``time.sleep`` out of the recorder (#2156).

Each test runs a REAL second thread that calls ``time.sleep(1.0)`` while the patch is active
(and checks it did, so the claim is not vacuous), with a control showing the old global patch
does record it.
"""

import threading
import time
import unittest
from unittest.mock import patch

from verenigingen.tests.utils.scoped_sleep import (
    patch_module_sleep,
    patch_thread_sleep,
    stray_thread_sleeping,
    thread_sleep_mock,
)


class _Module:
    """Stand-in for a module under test that holds its own ``time`` reference."""

    time = time

    @classmethod
    def nap(cls, seconds):
        cls.time.sleep(seconds)


def _stray_thread_sleeps_once(seconds):
    """Sleep ``seconds`` on another thread and wait for it; return whether it ran."""
    ran = threading.Event()

    def stray():
        time.sleep(seconds)
        ran.set()

    thread = threading.Thread(target=stray, daemon=True)
    thread.start()
    thread.join(10)
    return ran.is_set()


_BYSTANDER_SECONDS = 1  # equal to the control's stray 1.0 under mock call equality
_STRAY_SECONDS = 0.731  # unique: no other thread in a merge group sleeps this long


def _start_bystander_sleeper():
    """Another thread that sleeps with a different argument, inside the patched window."""

    def bystander():
        time.sleep(_BYSTANDER_SECONDS)

    thread = threading.Thread(target=bystander, daemon=True)
    thread.start()
    return thread


class TestScopedSleep(unittest.TestCase):
    def test_control_global_patch_records_the_stray_thread(self):
        """The old shape: patching ``<module>.time.sleep`` is the global ``time.sleep``.

        A bystander thread also sleeps inside the window (a CI merge group has such threads), so
        the control counts only the stray thread's OWN argument, not the global call count (#4559).
        """
        with patch.object(_Module.time, "sleep") as slept:
            bystander = _start_bystander_sleeper()
            self.assertTrue(_stray_thread_sleeps_once(_STRAY_SECONDS))
            bystander.join(10)
        self.assertEqual(
            slept.call_args_list.count(unittest.mock.call(_STRAY_SECONDS)),
            1,
            "control: the stray thread's sleep must land here",
        )
        self.assertIn(unittest.mock.call(_BYSTANDER_SECONDS), slept.call_args_list)

    def test_module_patch_records_only_the_module(self):
        with patch_module_sleep(_Module) as fake_time:
            _Module.nap(1.0)
            stray_ran = _stray_thread_sleeps_once(0.01)  # real sleep on the other thread
        self.assertTrue(stray_ran)
        self.assertEqual(fake_time.sleep.call_args_list, [unittest.mock.call(1.0)])

    def test_module_patch_restores_and_delegates_other_attributes(self):
        original = _Module.time
        with patch_module_sleep(_Module) as fake_time:
            self.assertAlmostEqual(fake_time.time(), time.time(), delta=5)
        self.assertIs(_Module.time, original)

    def test_module_patch_by_dotted_path_and_custom_recorder(self):
        recorded = []
        with patch_module_sleep(f"{__name__}._Module", recorded.append):
            _Module.nap(2.0)
            stray_ran = _stray_thread_sleeps_once(0.01)
        self.assertTrue(stray_ran)
        self.assertEqual(recorded, [2.0])

    def test_thread_patch_records_only_the_calling_thread(self):
        recorded = []
        with patch_thread_sleep(recorded.append):
            time.sleep(3)  # this thread: recorded, not slept
            stray_ran = _stray_thread_sleeps_once(0.01)  # other thread: real sleep
        self.assertTrue(stray_ran)
        self.assertEqual(recorded, [3])

    def test_thread_sleep_mock_counts_only_the_calling_thread_under_a_stray_sleeper(self):
        with stray_thread_sleeping(), thread_sleep_mock() as slept:
            time.sleep(0.5)  # this thread: recorded, not slept
            time.sleep(0.25)
        self.assertEqual([c.args for c in slept.call_args_list], [(0.5,), (0.25,)])

    def test_control_global_patch_is_flooded_by_the_stray_sleeper(self):
        """The stray sleeper really sleeps through the global patch (so the helper is not vacuous)."""
        with stray_thread_sleeping(), patch("time.sleep") as slept:
            time.sleep(0.5)
            for _ in range(200):
                if slept.call_count > 1:
                    break
                threading.Event().wait(0.005)
        self.assertGreater(slept.call_count, 1)
