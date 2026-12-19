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
    MijnRoodEventApplicationService as EventApplicationService,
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
from verenigingen.tests.services.event_application import test_member_step_alerts_2309 as part2309
from verenigingen.tests.services.event_application._db_fault_3758 import db_fault_below


# (driver code, exception class frappe raises for it)
LOCK_FAULTS_3758 = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))
DIRTY_4432 = '{"dirty": 4432}'
FAIL_4466 = {}  # state for the real on_update hook below: {"name", "code", "fired"}
HOOK_PATH_4466 = f"{__name__}.fail_after_status_save_4466"


def fail_after_status_save_4466(doc, method=None):
    """doc_event (registered only inside the #4466 tests): after event ``FAIL_4466['name']``'s status UPDATE,
    write a partial marker, then fail -- ordinary ValueError, or a driver-level lock error from that write."""
    if doc.name != FAIL_4466.get("name") or doc.status != "Approved":
        return
    code = FAIL_4466["code"]
    if code is None:
        frappe.db.set_value("MijnRood Sync Event", doc.name, "new_data", DIRTY_4432, update_modified=False)
        FAIL_4466["fired"].append("ValueError")
        raise ValueError("after-save hook failed (#4466)")
    with db_fault_below({"fail_after_status_save_4466"}, code) as fired:
        try:
            frappe.db.set_value("MijnRood Sync Event", doc.name, "new_data", DIRTY_4432, update_modified=False)
        finally:
            FAIL_4466["fired"].extend(fired)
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

    def test_ensure_volunteer_queues_its_alert_for_after_the_rollback(self):
        """A 1213/1205 re-raises AND tells staff (#2199 ruling, #3750 mechanism): the alert goes on the
        post-rollback queue, which ``discard_pending_alerts()`` (apply_event's rollback) leaves alone. The
        end-to-end survival is ``TestStepAlertSurvivesRollback3758`` below."""
        orch = get_related_records_orchestrator()
        for code, exc in LOCK_FAULTS_3758:
            with self.subTest(code=code):
                orch.reset_acr_dedup()
                member = self._member_3758()
                with db_fault_below({"_ensure_volunteer"}, code) as fired:
                    with self.assertRaises(exc):
                        get_volunteer_sync_service()._ensure_volunteer(member.name, {"create_volunteer": True})
                self.assertTrue(fired)
                self.assertEqual(orch._pending_alerts, [], "queued on the queue the rollback discards")
                orch.discard_pending_alerts()
                self.assertEqual(len(orch._post_rollback_alerts), 1)

    def test_ensure_user_role_queues_its_alert_for_after_the_rollback(self):
        orch = get_related_records_orchestrator()
        for code, exc in LOCK_FAULTS_3758:
            with self.subTest(code=code):
                orch.reset_acr_dedup()
                member = self._member_3758(with_user=True)
                with db_fault_below({"_ensure_user_role"}, code) as fired:
                    with self.assertRaises(exc):
                        get_volunteer_sync_service()._ensure_user_role(member.name, "Verenigingen Member")
                self.assertTrue(fired)
                self.assertEqual(orch._pending_alerts, [])
                orch.discard_pending_alerts()
                self.assertEqual(len(orch._post_rollback_alerts), 1)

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


class TestStepAlertSurvivesRollback3758(EnhancedTestCase):
    """End to end: a real Changed admin_member event applied by the real dispatcher, a real 1213/1205 raised at
    the MySQLdb cursor inside the step, the dispatcher's real rollback, and the staff alert read back from
    Notification Log / Staff Alert Event after the final rollback the re-raise ends in. Only SMTP is stubbed,
    and ``_record_event_failure`` (it commits the harness's fixtures). Scaffolding is 2309's, shared."""

    def setUp(self):
        super().setUp()
        from verenigingen.setup.notification_registry_setup import ensure_notification_registry_rows
        from verenigingen.tests.test_notification_registry_seed_1959 import _rows

        self._baseline_rows = [dict(r.as_dict()) for r in _rows().values()]
        self.addCleanup(self._restore_registry_rows)
        ensure_notification_registry_rows()
        self.addCleanup(self._purge)
        self._purge()
        self.member = self.create_test_member(
            first_name="Step", last_name=f"Lock{frappe.generate_hash(length=6)}"
        )
        self.admin_user = self.create_test_user_with_roles(
            email=f"stp3758.admin.{frappe.generate_hash(length=6)}@example.com",
            roles=["Verenigingen Administrator"],
        ).name

    _purge = part2309.TestMemberStepAlerts2309._purge
    _subject = part2309.TestMemberStepAlerts2309._subject
    _role_config = part2309.TestMemberStepAlerts2309._role_config
    _admin_role_event = part2309.TestMemberStepAlerts2309._admin_role_event
    _restore_registry_rows = part2309.TestMemberStepAlerts2309._restore_registry_rows
    _sent = part2309.TestMemberStepAlerts2309._sent
    _recipients = part2309.TestMemberStepAlerts2309._recipients
    _alert_events = part2309.TestMemberStepAlerts2309._alert_events
    _apply = part2309.TestMemberStepAlerts2309._apply
    _purge_event = part2309.TestMemberStepAlerts2309._purge_event

    def _apply_under_lock_fault_3758(self, frame, code, exc, **config):
        self.expectErrorLog("MijnRood Event Application Failed")
        with patch.object(EventApplicationService, "_record_event_failure"), db_fault_below(
            {frame}, code
        ) as fired:
            with self.assertRaises(exc):
                self._admin_role_event(**config)
        self.assertTrue(fired, "the fault never fired: the test would prove nothing")
        frappe.db.rollback()  # the rollback that follows the re-raise in production

    # One test per lock code: the dispatcher's rollback takes the harness's uncommitted fixtures (the member)
    # with it, so a second code in the same test would have no member to apply to.
    def _assert_abandoned_body_3758(self, subject):
        """The alert text read back from the DB: an event a lock error abandoned was NOT applied and is to be
        re-applied, so the 'applied without that step / do it by hand' wording would be false."""
        body = frappe.db.get_value("Notification Log", {"subject": subject}, "email_content")
        self.assertIn("NOT applied", body)
        self.assertIn(self.last_event_name, body)
        self.assertIn("re-apply the event", body)
        self.assertNotIn("applied without that step", body)
        self.assertNotIn("by hand", body.replace("do not do the step by hand", ""))

    def _volunteer_alert_survives_3758(self, code, exc):
        self._apply_under_lock_fault_3758("_ensure_volunteer", code, exc, create_volunteer=True)
        self.assertGreater(self._sent(self._subject("volunteer creation")), 0, "the alert did not survive")
        self.assertEqual(len(self._alert_events("mijnrood_sync_step_failed")), 1)
        self.assertEqual(get_related_records_orchestrator()._post_rollback_alerts, [])
        self._assert_abandoned_body_3758(self._subject("volunteer creation"))

    def _role_alert_survives_3758(self, code, exc):
        self.create_test_volunteer(self.member.name)
        frappe.db.set_value("Member", self.member.name, "user", self.admin_user, update_modified=False)
        role = frappe.db.get_value(
            "Role", {"disabled": 0, "name": ["not in", frappe.get_roles(self.admin_user)]}, "name"
        )
        self._apply_under_lock_fault_3758(
            "_ensure_user_role", code, exc, create_volunteer=True, verenigingen_role=role
        )
        self.assertGreater(self._sent(self._subject("role assignment")), 0, "the alert did not survive")
        self.assertEqual(len(self._alert_events("mijnrood_sync_step_failed")), 1)
        self._assert_abandoned_body_3758(self._subject("role assignment"))

    def test_a_deadlock_in_volunteer_creation_re_raises_and_the_alert_survives_the_rollback(self):
        self._volunteer_alert_survives_3758(*LOCK_FAULTS_3758[0])

    def test_a_lock_timeout_in_volunteer_creation_re_raises_and_the_alert_survives_the_rollback(self):
        self._volunteer_alert_survives_3758(*LOCK_FAULTS_3758[1])

    def test_a_deadlock_in_role_assignment_re_raises_and_the_alert_survives_the_rollback(self):
        self._role_alert_survives_3758(*LOCK_FAULTS_3758[0])

    def test_a_lock_timeout_in_role_assignment_re_raises_and_the_alert_survives_the_rollback(self):
        self._role_alert_survives_3758(*LOCK_FAULTS_3758[1])

    def test_control_an_ordinary_error_in_volunteer_creation_still_applies_and_alerts_after_the_commit(self):
        self.expectErrorLog("Volunteer Creation Error")
        with db_fault_below({"_ensure_volunteer"}, ORDINARY_CODE_3758) as fired:
            result = self._admin_role_event(create_volunteer=True)
        self.assertTrue(fired)
        self.assertTrue(result["success"], result)
        self.assertGreater(self._sent(self._subject("volunteer creation")), 0)
        body = frappe.db.get_value(
            "Notification Log", {"subject": self._subject("volunteer creation")}, "email_content"
        )
        self.assertIn("applied without that step", body, "an applied event keeps the original wording")
        self.assertNotIn("NOT applied", body)


class TestDispatcherBatchHandlers3758(EnhancedTestCase):
    def _create_event_3758(self):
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

    def _approve_faulting_on_4432(self, second_name, code, faults):
        """approve() that raises a real driver-level lock error from the write of ``second_name`` only."""
        real_approve = MijnRoodSyncEvent.approve

        def _approve(doc):
            if doc.name != second_name:
                return real_approve(doc)
            # event 2's own work before the lock error: an UNCOMMITTED write that only the skip's rollback
            # removes (the injected fault raises before MariaDB runs, so nothing else discards it)
            frappe.db.set_value("MijnRood Sync Event", doc.name, "new_data", DIRTY_4432, update_modified=False)
            with db_fault_below({"approve"}, code) as fired:
                try:
                    return real_approve(doc)
                finally:
                    faults.extend(fired)

        return _approve

    def test_batch_approve_skips_logs_and_continues_on_a_lock_error(self):
        """#4432 (maintainer ruling 2026-12-17) REPLACES the #4413 all-or-nothing pin, which was labelled as
        awaiting this ruling. Events 1 and 3 are approved and DURABLE, event 2 (1213/1205 at the MySQLdb
        cursor) is skipped, logged, recorded on the event and reported in the batch result. The rollback at
        the end stands in for the request rollback / a 1213's whole-transaction rollback: only committed work
        survives it, so event 1 surviving proves the per-event commit."""
        for code, exc in LOCK_FAULTS_3758:
            with self.subTest(code=code):
                first, second, third = (self._create_event_3758() for _ in range(3))
                faults = []
                title = f"MijnRood Event Approval Skipped (lock error): {second.name}"
                self.expectErrorLog(title)
                with patch.object(
                    MijnRoodSyncEvent, "approve", self._approve_faulting_on_4432(second.name, code, faults)
                ):
                    result = batch_approve([first.name, second.name, third.name])
                self.assertTrue(faults, "the fault never fired")
                self.assertEqual(result["approved"], 2)
                self.assertEqual(result["skipped"], [second.name])
                self.assertEqual(len(result["errors"]), 1)
                self.assertIn(second.name, result["errors"][0])
                frappe.db.rollback()
                status = lambda ev: frappe.db.get_value("MijnRood Sync Event", ev.name, "status")  # noqa: E731
                self.assertEqual(status(first), "Approved", "event 1 lost to the lock error")
                self.assertEqual(status(second), "Pending")
                self.assertNotEqual(
                    frappe.db.get_value("MijnRood Sync Event", second.name, "new_data"),
                    DIRTY_4432,
                    "event 2's pre-fault write was not rolled back",
                )
                self.assertEqual(status(third), "Approved", "the batch did not continue")
                self.assertTrue(frappe.db.get_value("MijnRood Sync Event", second.name, "error_message"))
                self.assertTrue(frappe.db.exists("Error Log", {"method": ["like", f"%{second.name}%"]}))

    def test_batch_approve_control_clean_batch_approves_all(self):
        events = [self._create_event_3758() for _ in range(3)]
        result = batch_approve([e.name for e in events])
        self.assertEqual((result["approved"], result["errors"], result["skipped"]), (3, [], []))
        frappe.db.rollback()
        for ev in events:
            self.assertEqual(frappe.db.get_value("MijnRood Sync Event", ev.name, "status"), "Approved")

    def test_batch_approve_control_ordinary_error_is_collected_and_batch_continues(self):
        bad, good = self._create_event_3758(), self._create_event_3758()
        real_approve = MijnRoodSyncEvent.approve
        faults = []
        started = now_datetime()

        def _approve(doc):
            if doc.name != bad.name:
                return real_approve(doc)
            with db_fault_below({"_approve"}, ORDINARY_CODE_3758) as fired:
                try:
                    return real_approve(doc)
                finally:
                    faults.extend(fired)

        with patch.object(MijnRoodSyncEvent, "approve", _approve):
            result = batch_approve([bad.name, good.name])
        self.assertTrue(faults, "the fault never fired")
        self.assertEqual(result["approved"], 1)
        self.assertEqual(result["skipped"], [], "an ordinary error is not a lock skip (#4432)")
        self.assertEqual(len(result["errors"]), 1)
        self.assertTrue(result["errors"][0].startswith(f"{bad.name}: "), result["errors"])
        self.assertNotIn("skipped", result["errors"][0])
        self.assertFalse(
            frappe.db.exists("Error Log", {"method": ["like", "%Approval Skipped (lock error)%"], "creation": [">=", started]})
        )
        self.assertEqual(frappe.db.get_value("MijnRood Sync Event", good.name, "status"), "Approved")

    def _batch_with_post_status_save_fault_4466(self, code=None, fail_index=1, run=None):
        """Run batch_approve over three events with a REAL ``on_update`` doc_event registered for MijnRood Sync
        Event (the issue's "after_save hook" shape). It fires after the status UPDATE, for event 2 only, writes
        a partial marker (a real UPDATE) and then fails: with ``code`` None an ordinary ValueError, otherwise a
        driver-level lock error raised from that write. No business method is patched.
        Returns (events, result, fired_log)."""
        first, second, third = (self._create_event_3758() for _ in range(3))
        FAIL_4466["name"], FAIL_4466["code"], FAIL_4466["fired"] = (first, second, third)[fail_index].name, code, []
        hooks = dict(frappe.get_doc_hooks())
        hooks["MijnRood Sync Event"] = {
            **hooks.get("MijnRood Sync Event", {}),
            "on_update": [*hooks.get("MijnRood Sync Event", {}).get("on_update", []), HOOK_PATH_4466],
        }
        original = frappe.local.doc_events_hooks
        frappe.local.doc_events_hooks = hooks
        try:
            names = [first.name, second.name, third.name]
            result = (run or batch_approve)(names)
        finally:
            frappe.local.doc_events_hooks = original
        return (first, second, third), result, FAIL_4466["fired"]

    def test_batch_approve_ordinary_error_after_the_status_save_applies_nothing_4466(self):
        """#4466: event 2's status UPDATE succeeded, then an ordinary error. It is reported in errors, so it
        must NOT be durably Approved (the next event's per-event commit used to persist it)."""
        (first, second, third), result, faults = self._batch_with_post_status_save_fault_4466()
        self.assertTrue(faults, "the fault never fired")
        self.assertEqual(result["approved"], 2)
        self.assertEqual(result["skipped"], [])
        self.assertEqual(len(result["errors"]), 1)
        self.assertTrue(result["errors"][0].startswith(f"{second.name}: "), result["errors"])
        frappe.db.rollback()  # only committed work survives
        status = lambda ev: frappe.db.get_value("MijnRood Sync Event", ev.name, "status")  # noqa: E731
        self.assertEqual(status(first), "Approved")
        self.assertEqual(status(second), "Pending", "reported as an error but durably Approved (half-applied)")
        self.assertNotEqual(
            frappe.db.get_value("MijnRood Sync Event", second.name, "new_data"),
            DIRTY_4432,
            "the failed approval's partial write persisted",
        )
        self.assertEqual(status(third), "Approved", "the batch did not continue")

    def test_batch_approve_lock_error_after_the_status_save_still_follows_the_4432_skip_path_4466(self):
        """Control: a 1213/1205 from the same statement is still skipped + logged (not a savepoint rollback,
        which a 1213 would turn into a 1305)."""
        for code, _exc in LOCK_FAULTS_3758:
            with self.subTest(code=code):
                self.expectErrorLog("MijnRood Event Approval Skipped (lock error)")
                (first, second, third), result, faults = self._batch_with_post_status_save_fault_4466(code)
                self.assertTrue(faults, "the fault never fired")
                self.assertEqual(result["skipped"], [second.name])
                self.assertEqual(result["approved"], 2)
                self.assertIn("database lock error", result["errors"][0])
                frappe.db.rollback()
                status = lambda ev: frappe.db.get_value("MijnRood Sync Event", ev.name, "status")  # noqa: E731
                self.assertEqual(status(second), "Pending")
                self.assertEqual((status(first), status(third)), ("Approved", "Approved"))
                self.assertTrue(frappe.db.get_value("MijnRood Sync Event", second.name, "error_message"))

    def _create_committed_bystander_4466(self):
        """A committed event the batch does not touch (its later uncommitted write is the precision probe)."""
        bystander = self._create_event_3758()
        frappe.db.commit()
        return bystander

    def test_batch_approve_failed_event_rollback_is_savepoint_precise_4466(self):
        """A caller's UNCOMMITTED write made before batch_approve must survive a failed event (a whole-
        transaction rollback would lose it). The failing event is first, so nothing was committed yet."""
        bystander = self._create_committed_bystander_4466()
        FAIL_BYSTANDER = bystander.name
        frappe.db.set_value("MijnRood Sync Event", FAIL_BYSTANDER, "new_data", DIRTY_4432, update_modified=False)
        (first, second, third), result, faults = self._batch_with_post_status_save_fault_4466(fail_index=0)
        self.assertTrue(faults, "the fault never fired")
        self.assertEqual(len(result["errors"]), 1)
        frappe.db.rollback()  # only committed work survives
        self.assertEqual(
            frappe.db.get_value("MijnRood Sync Event", FAIL_BYSTANDER, "new_data"),
            DIRTY_4432,
            "a whole-transaction rollback discarded the caller's uncommitted write",
        )
        status = lambda ev: frappe.db.get_value("MijnRood Sync Event", ev.name, "status")  # noqa: E731
        self.assertEqual((status(first), status(second), status(third)), ("Pending", "Approved", "Approved"))

    def test_batch_worker_ordinary_error_after_the_status_save_does_not_persist_approved_4556(self):
        """#4556: _batch_event_worker(approve_first=True): approve() saves, an on_update hook raises, the
        worker's broad except records the error and its commit used to persist 'Approved'."""
        def run(names):
            with patch.object(EventApplicationService, "apply_event", lambda self_, n: {"success": True}):
                _batch_event_worker(names, "b4556", approve_first=True)
                return {}

        (first, second, third), _result, faults = self._batch_with_post_status_save_fault_4466(run=run)
        self.assertTrue(faults, "the fault never fired")
        frappe.db.rollback()
        status = lambda ev: frappe.db.get_value("MijnRood Sync Event", ev.name, "status")  # noqa: E731
        self.assertEqual(status(second), "Pending", "error reported but durably Approved (#4556)")
        self.assertEqual((status(first), status(third)), ("Approved", "Approved"))

    # --- _batch_event_worker: characterisation of the documented "continue" ------------------

    def test_batch_worker_continues_after_non_resumable_from_apply_event(self):
        """CHARACTERISATION (not a fix): apply_event re-raises a 1213/1205 after rolling back and recording
        it; the worker keeps going with the next event. Pins the documented behaviour so that a change to
        stop-the-batch is a deliberate, visible decision. apply_event is injected (it is the collaborator)."""
        for error in (frappe.QueryDeadlockError("Deadlock found"), frappe.QueryTimeoutError("Lock wait")):
            with self.subTest(error=type(error).__name__):
                first, second = self._create_event_3758(), self._create_event_3758()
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
