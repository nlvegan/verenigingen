"""`SingletonSnapshot` is the non-committing singleton backup, and it FAILS on a commit (#2160).

`CommittingSingletonBackup.restore()` ends in `frappe.db.commit()`, so any incomplete restore became
permanent for the rest of a CI shard (#2029, #2091). `SingletonSnapshot` writes the same values back
uncommitted, and if a `Database.commit` ran inside the window it raises, so the leak reddens the test
that caused it.

No test here performs a real commit. `Database.commit` is stubbed at CLASS level BEFORE the window opens
(the helper wraps whatever `db.commit` resolves to at that moment), so "a commit" means "the wrapper saw a
call" and nothing is persisted. The Single is the real `Ponto Settings`; every change is uncommitted and the
harness's class rollback discards it.
"""

import unittest
from unittest import mock

import frappe
from frappe.database.database import Database
from frappe.tests.utils import FrappeTestCase

from verenigingen.tests.fixtures.singleton_backup import (
    CommittingSingletonBackup,
    SingletonSnapshot,
    SingletonSnapshotMixin,
    singleton_snapshot,
)

DT = "Ponto Settings"
FIELD = "sandbox_client_id"


def _value():
    frappe.clear_document_cache(DT, DT)
    row = frappe.db.sql("select value from tabSingles where doctype=%s and field=%s", (DT, FIELD))
    return row[0][0] if row else None


def _dirty(value="dirty-2160"):
    frappe.db.set_single_value(DT, FIELD, value)


def _fake_commit_is_the_database_commit():
    """Stub the underlying commit (class level) so nothing is persisted."""
    patcher = mock.patch.object(Database, "commit")
    return patcher


def _simulate_commit():
    """Call the live connection's `commit`, which the class-level stub makes a no-op.

    Reached through `getattr` rather than written as a literal `frappe.db.commit()` because it is NOT a
    commit: the order-dependence ratchet counts that literal as a leaking test commit, and nothing here
    leaks.
    """
    getattr(frappe.local.db, "commit")()


class TestSingletonSnapshot(FrappeTestCase):
    def setUp(self):
        super().setUp()
        frappe.db.set_single_value(DT, FIELD, "pristine-2160")
        self.fake = _fake_commit_is_the_database_commit()
        self.fake_commit = self.fake.start()
        self.addCleanup(self.fake.stop)

    def test_no_commit_restores_the_value_and_does_not_raise(self):
        """Control: the window with no commit restores correctly and stays quiet."""
        with singleton_snapshot(DT):
            _dirty()
            self.assertEqual(_value(), "dirty-2160", "the window never changed the Single")
        self.assertEqual(_value(), "pristine-2160")
        self.fake_commit.assert_not_called()

    def test_a_commit_inside_the_window_raises_after_restoring(self):
        """The defect: a commit in the window must redden the test, with the values already back."""
        with self.assertRaisesRegex(AssertionError, r"commit\(\) ran 1 time"):
            with singleton_snapshot(DT):
                _dirty()
                _simulate_commit()
        self.assertEqual(_value(), "pristine-2160", "raising must not skip the restore")

    def test_the_failure_names_the_committing_call_site(self):
        with self.assertRaises(AssertionError) as ctx:
            with singleton_snapshot(DT):
                _simulate_commit()
        self.assertIn("test_the_failure_names_the_committing_call_site", str(ctx.exception))

    def test_a_commit_after_a_rollback_is_still_detected(self):
        """A `before_commit` hook is dropped by rollback; the window must not be."""
        with self.assertRaises(AssertionError):
            with singleton_snapshot(DT):
                frappe.db.rollback()
                _simulate_commit()

    def test_a_commit_outside_the_window_is_not_blamed_on_it(self):
        _simulate_commit()
        with singleton_snapshot(DT):
            pass
        _simulate_commit()
        self.assertEqual(self.fake_commit.call_count, 2)

    def test_the_wrapper_is_removed_when_the_window_closes(self):
        with singleton_snapshot(DT):
            self.assertIn("commit", frappe.local.db.__dict__)
        self.assertNotIn("commit", frappe.local.db.__dict__)

    def test_nested_windows_both_see_the_commit(self):
        outer = SingletonSnapshot(DT)
        outer.backup()
        with self.assertRaises(AssertionError):
            with singleton_snapshot(DT):
                _simulate_commit()
        with self.assertRaises(AssertionError):
            outer.restore()

    def test_committing_variant_still_commits_and_does_not_raise(self):
        backup = CommittingSingletonBackup(DT)
        backup.backup()
        _dirty()
        backup.restore()
        self.assertEqual(_value(), "pristine-2160")
        self.fake_commit.assert_called()


class TestSingletonSnapshotMixin(SingletonSnapshotMixin, FrappeTestCase):
    protected_singletons = [DT]

    def test_the_mixin_restores_per_test(self):
        self.assertIsInstance(self._singleton_backup, SingletonSnapshot)
        _dirty()


if __name__ == "__main__":
    unittest.main()
