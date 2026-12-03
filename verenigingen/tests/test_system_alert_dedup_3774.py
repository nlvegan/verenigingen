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
import uuid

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

    def test_acknowledged_alert_is_not_refired(self):
        """Control: only Active is updated (ruling wording). Acknowledged stays as it was."""
        alert_type = _dedup_3774_type()
        first = SystemAlert.create_alert(alert_type, "HIGH", "m")
        first.acknowledge_alert()
        SystemAlert.create_alert(alert_type, "HIGH", "m")
        rows = _dedup_3774_rows(alert_type)
        self.assertEqual(sorted(r.status for r in rows), ["Acknowledged", "Active"])
        self.assertTrue(all(r.occurrence_count == 1 for r in rows))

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

