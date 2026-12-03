"""#3758: broad handlers in volunteer_sync_service / dispatcher.batch_approve swallowed 1213/1205.

Sibling of #3750 (related_records_orchestrator). Same ruling (#3002): NON_RESUMABLE_DB_ERRORS propagate
to the frame that owns the transaction instead of becoming a failure string / error entry, after which the
caller keeps writing into a transaction MariaDB has discarded (1213) or half-applied (1205).

Fault injection (README rule 17): the error is raised at the MySQLdb cursor (``db_fault_below``), BELOW
frappe.db.sql, so every swallowing layer on the real path sits above it. A first version injected at the
collaborator each handler wraps; that proved ``_ensure_volunteer``'s clause unreachable, because
``create_volunteer_from_member`` swallows the lock error one layer lower and returns a dict. Every site has
an ordinary-error control (code 1264) injected at the same statement, so a handler that simply stopped
catching, or one that re-raised everything, is also caught.
"""

import json
from unittest.mock import patch

import frappe
from frappe.utils import now_datetime

from verenigingen.mijnrood_sync.doctype.mijnrood_sync_event.mijnrood_sync_event import MijnRoodSyncEvent
from verenigingen.mijnrood_sync.services.event_application.dispatcher import (
    _batch_event_worker,
    batch_approve,
)
from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
    get_related_records_orchestrator,
)
from verenigingen.mijnrood_sync.services.event_application.volunteer_sync_service import (
    get_volunteer_sync_service,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.services.event_application._db_fault_3758 import db_fault_below


# (driver code, exception class frappe raises for it)
LOCK_FAULTS_3758 = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
ORDINARY_CODE_3758 = 1264  # "Out of range value": frappe re-raises it as a plain OperationalError


class TestVolunteerSyncHandlersReraiseNonResumable3758(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        get_related_records_orchestrator().reset_acr_dedup()

    def _member_3758(self, with_user=False):
        member = self.factory.create_member(
            first_name="Sib",
            last_name="Nonres",
            email=f"sib-nonres-{frappe.generate_hash(length=8)}@example.org",
        )
        self.addCleanup(self._cleanup_member_3758, member.name)
        if with_user:
            user = frappe.get_doc(
                {
                    "doctype": "User",
                    "email": member.email,
                    "first_name": "Sib",
                    "send_welcome_email": 0,
                    "enabled": 1,
                }
            ).insert()
            self.addCleanup(self._cleanup_user_3758, user.name)
            frappe.db.set_value("Member", member.name, "user", user.name, update_modified=False)
        return member

    def _cleanup_user_3758(self, name):
        frappe.db.set_value("Member", {"user": name}, "user", None, update_modified=False)
        frappe.delete_doc("User", name, ignore_permissions=True, force=True)
        frappe.db.commit()

    def _cleanup_member_3758(self, member_name):
        for cust in frappe.get_all("Customer", filters={"member": member_name}, pluck="name"):
            frappe.db.set_value("Customer", cust, "member", None, update_modified=False)
            frappe.delete_doc("Customer", cust, ignore_permissions=True, force=True)
        if frappe.db.exists("Member", member_name):
            frappe.delete_doc("Member", member_name, ignore_permissions=True, force=True)
        frappe.db.commit()

    # --- _ensure_volunteer -------------------------------------------------------------------

    def _ensure_volunteer_with_3758(self, code):
        member = self._member_3758()
        self.assertFalse(
            frappe.db.exists("Volunteer", {"member": member.name}),
            "fixture already has a volunteer, so the creation branch would be skipped",
        )
        orch = get_related_records_orchestrator()
        with patch.object(orch, "alert_step_failed") as alert, db_fault_below(
            {"_ensure_volunteer"}, code
        ) as fired:
            try:
                result = get_volunteer_sync_service()._ensure_volunteer(
                    member.name, {"create_volunteer": True}
                )
            except Exception:
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                raise
        self.assertTrue(fired, "the fault never fired: the test would prove nothing")
        return result, alert

    def test_ensure_volunteer_reraises(self):
        for code, exc in LOCK_FAULTS_3758:
            with self.subTest(code=code):
                with self.assertRaises(exc):
                    self._ensure_volunteer_with_3758(code)

    def test_ensure_volunteer_does_not_alert_on_non_resumable(self):
        orch = get_related_records_orchestrator()
        for code, exc in LOCK_FAULTS_3758:
            with self.subTest(code=code):
                member = self._member_3758()
                with patch.object(orch, "alert_step_failed") as alert, db_fault_below(
                    {"_ensure_volunteer"}, code
                ):
                    with self.assertRaises(exc):
                        get_volunteer_sync_service()._ensure_volunteer(member.name, {"create_volunteer": True})
                alert.assert_not_called()

    def test_ensure_volunteer_control_ordinary_error_still_degrades(self):
        self.expectErrorLog("Volunteer Creation Error")
        result, alert = self._ensure_volunteer_with_3758(ORDINARY_CODE_3758)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], "volunteer")
        self.assertIn("skipped", result)

    # --- create_volunteer_from_member (the layer that used to swallow it first) ---------------

    def test_create_volunteer_from_member_propagates_lock_errors(self):
        from verenigingen.verenigingen.doctype.volunteer.volunteer import create_volunteer_from_member

        for code, exc in LOCK_FAULTS_3758:
            with self.subTest(code=code):
                member = self._member_3758()
                with db_fault_below({"create_volunteer_from_member"}, code) as fired:
                    with self.assertRaises(exc):
                        create_volunteer_from_member(member_name=member.name)
                self.assertTrue(fired)

    def test_create_volunteer_from_member_control_ordinary_error_returns_failure(self):
        from verenigingen.verenigingen.doctype.volunteer.volunteer import create_volunteer_from_member

        self.expectErrorLog("Volunteer Creation Error")
        member = self._member_3758()
        with db_fault_below({"create_volunteer_from_member"}, ORDINARY_CODE_3758) as fired:
            result = create_volunteer_from_member(member_name=member.name)
        self.assertTrue(fired)
        self.assertFalse(result["success"])

    # --- _ensure_user_role -------------------------------------------------------------------

    def _ensure_user_role_with_3758(self, code):
        member = self._member_3758(with_user=True)
        user = frappe.db.get_value("Member", member.name, "user")
        self.assertNotIn("Verenigingen Member", frappe.get_roles(user), "role already present")
        orch = get_related_records_orchestrator()
        with patch.object(orch, "alert_step_failed") as alert, db_fault_below(
            {"_ensure_user_role"}, code
        ) as fired:
            try:
                result = get_volunteer_sync_service()._ensure_user_role(member.name, "Verenigingen Member")
            except Exception:
                self.assertTrue(fired, "the fault never fired: the test would prove nothing")
                raise
        self.assertTrue(fired, "the fault never fired: the test would prove nothing")
        return result, alert

    def test_ensure_user_role_reraises(self):
        for code, exc in LOCK_FAULTS_3758:
            with self.subTest(code=code):
                with self.assertRaises(exc):
                    self._ensure_user_role_with_3758(code)

    def test_ensure_user_role_control_ordinary_error_still_degrades(self):
        result, alert = self._ensure_user_role_with_3758(ORDINARY_CODE_3758)
        alert.assert_called_once()
        self.assertEqual(alert.call_args.args[0], "role")
        self.assertTrue(result is None or isinstance(result, str))


class TestDispatcherBatchHandlers3758(EnhancedTestCase):
    def _event_3758(self):
        ev = frappe.new_doc("MijnRood Sync Event")
        ev.event_type = "New"
        ev.status = "Pending"
        ev.mijnrood_table = "admin_member"
        ev.mijnrood_row_id = 970000 + int(frappe.generate_hash(length=4), 16) % 20000
        ev.detected_at = now_datetime()
        ev.new_data = json.dumps({"id": ev.mijnrood_row_id})
        ev.insert()
        self.addCleanup(self._cleanup_event_3758, ev.name)
        return ev

    def _cleanup_event_3758(self, name):
        frappe.delete_doc("MijnRood Sync Event", name, ignore_permissions=True, force=True)
        frappe.db.commit()

    # --- batch_approve ----------------------------------------------------------------------

    def test_batch_approve_reraises_and_abandons_the_batch(self):
        for code, exc in LOCK_FAULTS_3758:
            with self.subTest(code=code):
                first, second = self._event_3758(), self._event_3758()
                with db_fault_below({"approve"}, code) as fired:
                    with self.assertRaises(exc):
                        batch_approve([first.name, second.name])
                self.assertTrue(fired)
                # the batch stopped at the first event: the second was never touched
                self.assertEqual(frappe.db.get_value("MijnRood Sync Event", second.name, "status"), "Pending")

    def test_batch_approve_control_ordinary_error_is_collected_and_batch_continues(self):
        bad, good = self._event_3758(), self._event_3758()
        real_approve = MijnRoodSyncEvent.approve
        faults = []

        def _approve(doc):
            if doc.name != bad.name:
                return real_approve(doc)
            with db_fault_below({"_approve"}, ORDINARY_CODE_3758) as fired:
                faults.extend(fired)
                return real_approve(doc)

        with patch.object(MijnRoodSyncEvent, "approve", _approve):
            result = batch_approve([bad.name, good.name])
        self.assertEqual(result["approved"], 1)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(frappe.db.get_value("MijnRood Sync Event", good.name, "status"), "Approved")

    # --- _batch_event_worker: characterisation of the documented "continue" ------------------

    def test_batch_worker_continues_after_non_resumable_from_apply_event(self):
        """CHARACTERISATION (not a fix): apply_event re-raises a 1213/1205 after rolling back and recording
        it; the worker keeps going with the next event. Pins the documented behaviour so that a change to
        stop-the-batch is a deliberate, visible decision. apply_event is injected (it is the collaborator)."""
        for error in (frappe.QueryDeadlockError("Deadlock found"), frappe.QueryTimeoutError("Lock wait")):
            with self.subTest(error=type(error).__name__):
                first, second = self._event_3758(), self._event_3758()
                seen = []

                def _apply(name, _first=first.name, _error=error):
                    seen.append(name)
                    if name == _first:
                        raise _error
                    return {"success": True}

                service = __import__(
                    "verenigingen.mijnrood_sync.services.event_application.dispatcher", fromlist=["x"]
                ).get_event_application_service()
                with patch.object(service, "apply_event", side_effect=_apply), patch(
                    "frappe.publish_realtime"
                ) as realtime:
                    _batch_event_worker([first.name, second.name], batch_id="b3758")
                self.assertCountEqual(seen, [first.name, second.name])
                payload = realtime.call_args_list[-1].args[1]
                self.assertEqual(payload["applied"], 1)
                self.assertEqual(len(payload["errors"]), 1)
