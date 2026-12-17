"""#4329: alert writes swallow a 1205 (deliberately, logged); a 1213 RE-RAISES.

Maintainer ruling 2026-12-17 (thread of #4329, revised): ``create_system_notification``,
``staff_alert_events.begin_event`` and ``finish_event`` swallow 1205 on purpose and record it in the Error
Log. That is the ONLY exception to the #3002 uniform re-raise. A 1213 re-raises: MariaDB has already rolled
back the caller's whole transaction, and swallowing it let the caller commit later writes without earlier ones.

Fault injection: a real driver-level 1213/1205 raised at the MySQLdb cursor (``db_fault_below``), BELOW
frappe.db.sql, on the first write issued while the function under test is on the stack. The injector raises
BEFORE the statement runs, so it does not reproduce MariaDB's server-side rollback of the whole transaction
on a 1213. These tests prove the contract (1205: no raise, a visible log, the loop carries on; 1213: raises,
nothing claims the alert was swallowed). The half-state a swallowed 1213 produced was reproduced by the
reviewer with a real two-connection deadlock, not here.

Ordinary-error control (code 1264) is injected at the same statement: it is swallowed (that is what
develop does) but logged under the ORDINARY title, so a "lock" log that fires for everything is caught.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.services.event_application._db_fault_3758 import db_fault_below
from verenigingen.utils.notification_helpers import create_system_notification
from verenigingen.utils.staff_alert_events import begin_event, finish_event

BEGIN_LOCK_TITLE_4329 = "Staff Alert Event could not be recorded (begin, lock error, alert dropped, best-effort)"
ORDINARY_CODE_4329 = 1264
LOCK_TITLE_4329 = "Notification Creation Error (lock error, alert dropped, best-effort)"
ORDINARY_TITLE_4329 = "Notification Creation Error"


def _error_rows_4329(title):
    return frappe.get_all("Error Log", filters={"method": title}, fields=["name", "error"], order_by="creation")


class TestAlertWritesAreBestEffort4329(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        suffix = frappe.generate_hash(length=8)
        self.users_4329 = []
        for label in ("a", "b"):
            email = f"alert4329-{label}-{suffix}@example.org".lower()
            self.create_test_user(email, roles=["System Manager"])
            self.users_4329.append(email)

    def _caller_row_4329(self):
        todo = frappe.get_doc({"doctype": "ToDo", "description": f"caller work 4329 {frappe.generate_hash(length=6)}"})
        todo.insert()
        self.addCleanup(frappe.delete_doc, "ToDo", todo.name, force=True)
        return todo.name

    def test_1205_on_a_notification_write_is_swallowed_logged_and_the_loop_carries_on(self):
        subject = f"best-effort 4329 {frappe.generate_hash(length=6)}"
        caller_row = self._caller_row_4329()
        before = len(_error_rows_4329(LOCK_TITLE_4329))
        with db_fault_below({"create_system_notification"}, code=1205) as fired:
            result = create_system_notification(self.users_4329, subject, "m")
        self.assertTrue(fired, "control: the fault really fired")
        rows = _error_rows_4329(LOCK_TITLE_4329)
        self.assertEqual(len(rows), before + 1, "the dropped alert is visible in the Error Log")
        self.assertTrue(any(u in rows[-1].error for u in self.users_4329), rows[-1].error)
        self.assertEqual(result["notifications_created"], 1, "the other recipient still gets theirs")
        self.assertTrue(result["errors"] and "Failed to create notification" in result["errors"][0])
        self.assertTrue(frappe.db.exists("ToDo", caller_row), "caller's earlier row (a 1205 undoes one statement)")
        self.assertEqual(frappe.db.count("Notification Log", {"subject": subject}), 1)

    def test_1213_on_a_notification_write_reraises_and_nothing_claims_it_was_swallowed(self):
        subject = f"deadlock 4329 {frappe.generate_hash(length=6)}"
        before = len(_error_rows_4329(LOCK_TITLE_4329))
        with db_fault_below({"create_system_notification"}, code=1213) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                create_system_notification(self.users_4329, subject, "m")
        self.assertTrue(fired, "control: the fault really fired")
        self.assertEqual(len(_error_rows_4329(LOCK_TITLE_4329)), before)
        self.assertEqual(frappe.db.count("Notification Log", {"subject": subject}), 0, "loop stopped")

    def test_an_ordinary_error_is_swallowed_as_before_but_not_logged_as_a_lock_drop(self):
        subject = f"ordinary 4329 {frappe.generate_hash(length=6)}"
        lock_before = len(_error_rows_4329(LOCK_TITLE_4329))
        ordinary_before = len(_error_rows_4329(ORDINARY_TITLE_4329))
        with db_fault_below({"create_system_notification"}, code=ORDINARY_CODE_4329) as fired:
            result = create_system_notification(self.users_4329, subject, "m")
        self.assertTrue(fired)
        self.assertEqual(result["notifications_created"], 1)
        self.assertEqual(len(_error_rows_4329(LOCK_TITLE_4329)), lock_before)
        self.assertEqual(len(_error_rows_4329(ORDINARY_TITLE_4329)), ordinary_before + 1)

    def test_1205_on_begin_event_returns_none_and_is_logged_as_a_dropped_alert(self):
        before = len(_error_rows_4329(BEGIN_LOCK_TITLE_4329))
        ref = f"REF-{frappe.generate_hash(length=8)}"
        with db_fault_below({"begin_event"}, code=1205) as fired:
            event = begin_event("member_status_changed", "s", "direct", "Member", ref)
        self.assertTrue(fired, "control: the fault really fired")
        self.assertIsNone(event)
        self.assertEqual(len(_error_rows_4329(BEGIN_LOCK_TITLE_4329)), before + 1)
        self.assertFalse(frappe.db.exists("Staff Alert Event", {"reference_name": ref}))

    def test_1213_on_begin_event_reraises_and_is_not_logged_as_dropped(self):
        before = len(_error_rows_4329(BEGIN_LOCK_TITLE_4329))
        with db_fault_below({"begin_event"}, code=1213) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                begin_event("member_status_changed", "s", "direct", "Member", f"REF-{frappe.generate_hash(length=8)}")
        self.assertTrue(fired, "control: the fault really fired")
        self.assertEqual(len(_error_rows_4329(BEGIN_LOCK_TITLE_4329)), before)

    def _real_event_4329(self):
        event = begin_event("member_status_changed", "s", "direct", "Member", f"REF-{frappe.generate_hash(length=8)}")
        self.assertTrue(event, "control: a real Pending event to finish")
        self.addCleanup(frappe.delete_doc, "Staff Alert Event", event, force=True)
        return event

    def test_1205_on_finish_event_is_swallowed_and_logged_and_the_event_stays_pending(self):
        event = self._real_event_4329()
        title = "Staff Alert Event could not be recorded (finish, lock error, alert dropped, best-effort)"
        before = len(_error_rows_4329(title))
        with db_fault_below({"finish_event"}, code=1205) as fired:
            finish_event(event, {"success": False})
        self.assertTrue(fired, "control: the fault really fired")
        self.assertEqual(len(_error_rows_4329(title)), before + 1)
        self.assertEqual(frappe.db.get_value("Staff Alert Event", event, "outcome"), "Pending")

    def test_1213_on_finish_event_reraises_and_is_not_logged_as_dropped(self):
        event = self._real_event_4329()
        title = "Staff Alert Event could not be recorded (finish, lock error, alert dropped, best-effort)"
        before = len(_error_rows_4329(title))
        with db_fault_below({"finish_event"}, code=1213) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                finish_event(event, {"success": False})
        self.assertTrue(fired, "control: the fault really fired")
        self.assertEqual(len(_error_rows_4329(title)), before)

    def test_an_ordinary_error_on_begin_event_keeps_the_ordinary_title(self):
        lock_title = BEGIN_LOCK_TITLE_4329
        plain = "Staff Alert Event could not be recorded (begin)"
        lock_before, plain_before = len(_error_rows_4329(lock_title)), len(_error_rows_4329(plain))
        with db_fault_below({"begin_event"}, code=ORDINARY_CODE_4329) as fired:
            event = begin_event("member_status_changed", "s", "direct", "Member", f"REF-{frappe.generate_hash(length=8)}")
        self.assertTrue(fired)
        self.assertIsNone(event)
        self.assertEqual(len(_error_rows_4329(lock_title)), lock_before)
        self.assertEqual(len(_error_rows_4329(plain)), plain_before + 1)
