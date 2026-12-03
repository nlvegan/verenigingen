"""A persisting condition re-fires its Active System Alert instead of adding a row per hour (#3774).

Maintainer ruling 2026-12-03: when an Active System Alert of the same type exists, update it
(last_seen + occurrence_count); insert a new row only once the earlier alert is resolved. "Same
type" is alert_type alone (create_alert is never given a source). Rows are real; alerts are fired
through SystemAlert.create_alert, the call AlertManager.send_alert makes. Resolution goes through
the real resolve_alert. The lock test uses a second real DB connection in a thread.

Run:
    bench --site test_site_23 run-tests --app verenigingen --module verenigingen.tests.test_system_alert_dedup_3774
"""

import threading
import time
import uuid

from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, get_datetime, now, now_datetime

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.system_alert import system_alert as system_alert_module
from verenigingen.verenigingen.doctype.system_alert.system_alert import SystemAlert


def _dedup_3774_type():
    return f"DEDUP_3774_{uuid.uuid4().hex[:8]}"


def _dedup_3774_rows(alert_type):
    return frappe.get_all(
        "System Alert",
        filters={"alert_type": alert_type},
        fields=["name", "status", "occurrence_count", "last_seen", "message"],
        order_by="creation asc",
    )


class TestSystemAlertDedup3774(EnhancedTestCase):
    def test_firing_twice_updates_one_row(self):
        alert_type = _dedup_3774_type()
        first = SystemAlert.create_alert(alert_type, "HIGH", "first", {"n": 1})
        frappe.db.set_value("System Alert", first.name, "last_seen", add_to_date(now(), hours=-1))
        second = SystemAlert.create_alert(alert_type, "CRITICAL", "second", {"n": 2})

        rows = _dedup_3774_rows(alert_type)
        self.assertEqual(len(rows), 1)
        self.assertEqual(second.name, first.name)
        self.assertEqual(rows[0].occurrence_count, 2)
        self.assertGreater(get_datetime(rows[0].last_seen), add_to_date(now_datetime(), minutes=-5))
        self.assertEqual(rows[0].message, "second")
        self.assertEqual(frappe.db.get_value("System Alert", first.name, "severity"), "CRITICAL")

    def test_third_fire_counts_three(self):
        alert_type = _dedup_3774_type()
        for _ in range(3):
            SystemAlert.create_alert(alert_type, "HIGH", "m")
        rows = _dedup_3774_rows(alert_type)
        self.assertEqual([r.occurrence_count for r in rows], [3])

    def test_fire_after_resolve_inserts_new_row(self):
        alert_type = _dedup_3774_type()
        first = SystemAlert.create_alert(alert_type, "HIGH", "m")
        first.resolve_alert()
        second = SystemAlert.create_alert(alert_type, "HIGH", "m")

        rows = _dedup_3774_rows(alert_type)
        self.assertEqual(len(rows), 2)
        self.assertNotEqual(second.name, first.name)
        by_name = {r.name: r for r in rows}
        self.assertEqual(by_name[first.name].status, "Resolved")
        self.assertEqual(by_name[first.name].occurrence_count, 1)
        self.assertEqual(by_name[second.name].status, "Active")

    def test_different_type_gets_its_own_row(self):
        type_a, type_b = _dedup_3774_type(), _dedup_3774_type()
        SystemAlert.create_alert(type_a, "HIGH", "a")
        SystemAlert.create_alert(type_b, "HIGH", "b")
        self.assertEqual([r.occurrence_count for r in _dedup_3774_rows(type_a)], [1])
        self.assertEqual([r.occurrence_count for r in _dedup_3774_rows(type_b)], [1])

    def test_acknowledged_alert_is_refired_and_stays_acknowledged(self):
        """Maintainer ruling 2026-12-04 (replaces the round-1 test
        ``test_acknowledged_alert_is_not_refired``, which encoded the literal reading "Active
        only"): an unresolved Acknowledged alert is re-fired, keeps its status, and only a
        Resolved alert gets a new row. Control: test_fire_after_resolve_inserts_new_row."""
        alert_type = _dedup_3774_type()
        first = SystemAlert.create_alert(alert_type, "HIGH", "m")
        first.acknowledge_alert()
        SystemAlert.create_alert(alert_type, "HIGH", "m")
        rows = _dedup_3774_rows(alert_type)
        self.assertEqual([(r.status, r.occurrence_count) for r in rows], [("Acknowledged", 2)])

    def test_refire_never_downgrades_severity(self):
        alert_type = _dedup_3774_type()
        first = SystemAlert.create_alert(alert_type, "CRITICAL", "m")
        SystemAlert.create_alert(alert_type, "LOW", "m")
        self.assertEqual(frappe.db.get_value("System Alert", first.name, "severity"), "CRITICAL")

    def test_two_concurrent_creators_make_one_row(self):
        """Two real sessions (own threads, own DB connections) fire the same type on an empty table.

        Timing injection: the first lookup is paused AFTER it found nothing (a wrapper around
        _lock_active_alert), so worker B starts while A is mid-create. With the advisory lock B
        waits, then re-fires A's committed row. Without it both saw "no Active alert": B's insert
        collides with A's gap lock (deadlock error) or both insert. Measured: FOR UPDATE alone does
        NOT make this safe. Rows are committed by the workers and deleted in _cleanup_ below."""
        alert_type = _dedup_3774_type()
        site, sites_path = frappe.local.site, frappe.local.sites_path
        a_looked, a_may_continue = threading.Event(), threading.Event()
        calls, errors = [], []
        real_lookup = system_alert_module._lock_active_alert

        def paused_lookup(alert_type_arg):
            found = real_lookup(alert_type_arg)
            calls.append(1)
            if len(calls) == 1:
                a_looked.set()
                a_may_continue.wait(30)
            return found

        def _create_alert_in_own_session():
            try:
                frappe.init(site=site, sites_path=sites_path)
                frappe.connect()
                frappe.set_user("Administrator")
                SystemAlert.create_alert(alert_type, "HIGH", "m")
                frappe.db.commit()  # load-bearing: a real second session must see this row
            except Exception as e:
                errors.append(repr(e))
            finally:
                frappe.destroy()

        thread_a = threading.Thread(target=_create_alert_in_own_session)
        thread_b = threading.Thread(target=_create_alert_in_own_session)
        try:
            with patch.object(system_alert_module, "_lock_active_alert", paused_lookup):
                thread_a.start()
                self.assertTrue(a_looked.wait(30))
                thread_b.start()
                time.sleep(2)  # B is now blocked on the lock, or has run its own lookup
                a_may_continue.set()
                thread_a.join(30)
                thread_b.join(30)
            frappe.db.rollback()  # drop this session's snapshot so it sees the workers' commits
            rows = _dedup_3774_rows(alert_type)
            self.assertEqual((errors, [r.occurrence_count for r in rows]), ([], [2]))
        finally:
            a_may_continue.set()
            self._cleanup_committed_dedup_3774_rows(alert_type)

    def _cleanup_committed_dedup_3774_rows(self, alert_type):
        frappe.db.delete("System Alert", {"alert_type": alert_type})
        frappe.db.commit()

    def test_lock_is_held_by_another_session_and_released_after_commit_or_rollback(self):
        """A second worker holding the type's lock blocks create_alert (no row, no duplicate);
        and our own lock is released when the transaction ends."""
        alert_type = _dedup_3774_type()
        lock_name = system_alert_module._alert_lock_name(alert_type)
        held, release, done = threading.Event(), threading.Event(), threading.Event()
        site, sites_path = frappe.local.site, frappe.local.sites_path

        def other_worker():
            frappe.init(site=site, sites_path=sites_path)
            frappe.connect()
            try:
                frappe.db.sql("SELECT GET_LOCK(%s, 5)", (lock_name,))
                held.set()
                release.wait(30)
                frappe.db.sql("SELECT RELEASE_LOCK(%s)", (lock_name,))
            finally:
                frappe.destroy()
                done.set()

        thread = threading.Thread(target=other_worker)
        thread.start()
        old_timeout = system_alert_module.ALERT_LOCK_TIMEOUT
        try:
            self.assertTrue(held.wait(30))
            system_alert_module.ALERT_LOCK_TIMEOUT = 1
            self.expectErrorLog("Failed to create system alert")
            self.assertIsNone(SystemAlert.create_alert(alert_type, "HIGH", "m"))
            self.assertEqual(_dedup_3774_rows(alert_type), [])
        finally:
            system_alert_module.ALERT_LOCK_TIMEOUT = old_timeout
            release.set()
            thread.join(30)
        self.assertTrue(done.is_set())

        self.assertIsNotNone(SystemAlert.create_alert(alert_type, "HIGH", "m"))
        self.assertTrue(frappe.db.sql("SELECT IS_USED_LOCK(%s)", (lock_name,))[0][0])
        frappe.db.rollback()
        self.assertIsNone(frappe.db.sql("SELECT IS_USED_LOCK(%s)", (lock_name,))[0][0])

