"""#4409: a 1213/1205 in the board / team seat step re-raises AND tells staff after the rollback.

Sibling of #3758 (volunteer / role steps). ``_ensure_chapter_board_membership`` and ``_ensure_team_membership``
already re-raised a lock error (#3002) but queued no alert, so staff never learned the seat did not happen.
The alert must go on the POST-rollback queue: the dispatcher's rollback discards the ordinary one.

Fault injection: the real MySQLdb cursor raises (``db_fault_below``, #3758's injector), below frappe.db.sql
and every swallowing layer. The event is applied by the real dispatcher, and the alert is read back from
Notification Log / Staff Alert Event after the rollback the re-raise ends in. Only SMTP and
``_record_event_failure`` (it commits the harness's fixtures) are stubbed.
"""

from unittest.mock import patch

import frappe

from verenigingen.mijnrood_sync.services.event_application.dispatcher import (
    MijnRoodEventApplicationService as EventApplicationService,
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
from verenigingen.tests.services.event_application.test_config_fault_alerts_2309 import (
    _unused_division_id,
)
from verenigingen.tests.services.event_application.test_non_resumable_siblings_3758 import (
    LOCK_FAULTS_3758,
    ORDINARY_CODE_3758,
)

BOARD_FRAME = "_ensure_chapter_board_membership"
TEAM_FRAME = "_ensure_team_membership"


class TestBoardTeamLockAlert4409(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        from verenigingen.setup.notification_registry_setup import ensure_notification_registry_rows
        from verenigingen.tests.test_notification_registry_seed_1959 import _rows

        self._baseline_rows = [dict(r.as_dict()) for r in _rows().values()]
        self.addCleanup(self._restore_registry_rows)
        ensure_notification_registry_rows()
        self.addCleanup(self._purge)
        self._purge()
        get_related_records_orchestrator().reset_acr_dedup()
        self.member = self.create_test_member(
            first_name="Seat", last_name=f"Lock{frappe.generate_hash(length=6)}"
        )
        self.create_test_volunteer(self.member.name)

    _purge = part2309.TestMemberStepAlerts2309._purge
    _subject = part2309.TestMemberStepAlerts2309._subject
    _role_config = part2309.TestMemberStepAlerts2309._role_config
    _division_contact_event = part2309.TestMemberStepAlerts2309._division_contact_event
    _restore_registry_rows = part2309.TestMemberStepAlerts2309._restore_registry_rows
    _sent = part2309.TestMemberStepAlerts2309._sent
    _recipients = part2309.TestMemberStepAlerts2309._recipients
    _alert_events = part2309.TestMemberStepAlerts2309._alert_events
    _apply = part2309.TestMemberStepAlerts2309._apply
    _purge_event = part2309.TestMemberStepAlerts2309._purge_event

    # --- fixtures: one real seat each ---------------------------------------------------------

    def _board_config_4409(self):
        chapter = self.ensure_test_chapter(f"Test 4409 B {frappe.generate_hash(length=6)}")
        division = _unused_division_id()
        frappe.db.set_value("Chapter", chapter.name, "mijnrood_division_id", division)
        chapter_role = frappe.get_doc(
            {"doctype": "Chapter Role", "role_name": f"T4409 {frappe.generate_hash(length=6)}", "is_active": 1}
        ).insert()
        return [division], {"add_to_chapter_board": True, "chapter_role": chapter_role.name}

    def _team_config_4409(self):
        team = self.create_test_team(status="Active")
        return [_unused_division_id()], {"add_to_team": True, "default_team": team.name}

    def _fixture_4409(self, kind):
        return self._board_config_4409() if kind == "board" else self._team_config_4409()

    LABEL_4409 = {"board": "chapter board addition", "team": "team addition"}
    FRAME_4409 = {"board": BOARD_FRAME, "team": TEAM_FRAME}

    # --- the fix: re-raise AND alert after the rollback -----------------------------------------

    def _assert_survives_4409(self, kind, code, exc):
        divisions, config = self._fixture_4409(kind)
        self.expectErrorLog("MijnRood Event Application Failed")
        with patch.object(EventApplicationService, "_record_event_failure"), db_fault_below(
            {self.FRAME_4409[kind]}, code
        ) as fired:
            with self.assertRaises(exc):
                self._division_contact_event(divisions, **config)
        self.assertTrue(fired, "the fault never fired: the test would prove nothing")
        frappe.db.rollback()  # the rollback that follows the re-raise in production
        subject = self._subject(self.LABEL_4409[kind])
        self.assertGreater(self._sent(subject), 0, "the alert did not survive the rollback")
        # one Notification Log per recipient, but exactly one alert event
        self.assertEqual(len(self._alert_events("mijnrood_sync_step_failed")), 1)
        self.assertEqual(get_related_records_orchestrator()._post_rollback_alerts, [])
        body = frappe.db.get_value("Notification Log", {"subject": subject}, "email_content")
        self.assertIn("NOT applied", body)
        self.assertIn(self.last_event_name, body)

    def test_a_deadlock_in_the_board_seat_re_raises_and_the_alert_survives_the_rollback(self):
        self._assert_survives_4409("board", *LOCK_FAULTS_3758[0])

    def test_a_lock_timeout_in_the_board_seat_re_raises_and_the_alert_survives_the_rollback(self):
        self._assert_survives_4409("board", *LOCK_FAULTS_3758[1])

    def test_a_deadlock_in_the_team_seat_re_raises_and_the_alert_survives_the_rollback(self):
        self._assert_survives_4409("team", *LOCK_FAULTS_3758[0])

    def test_a_lock_timeout_in_the_team_seat_re_raises_and_the_alert_survives_the_rollback(self):
        self._assert_survives_4409("team", *LOCK_FAULTS_3758[1])

    # --- queue placement (unit level, the step called directly) ---------------------------------

    def test_the_seat_steps_queue_on_the_post_rollback_queue_only(self):
        orch = get_related_records_orchestrator()
        service = get_volunteer_sync_service()
        for kind in ("board", "team"):
            for code, exc in LOCK_FAULTS_3758:
                with self.subTest(kind=kind, code=code):
                    orch.reset_acr_dedup()
                    divisions, config = self._fixture_4409(kind)
                    with db_fault_below({self.FRAME_4409[kind]}, code) as fired:
                        with self.assertRaises(exc):
                            if kind == "board":
                                chapter = frappe.db.get_value(
                                    "Chapter", {"mijnrood_division_id": divisions[0]}, "name"
                                )
                                self.assertTrue(chapter)
                                service._ensure_chapter_board_membership(
                                    self.member.name, divisions[0], config["chapter_role"]
                                )
                            else:
                                service._ensure_team_membership(self.member.name, config["default_team"])
                    self.assertTrue(fired)
                    self.assertEqual(orch._pending_alerts, [], "queued on the queue the rollback discards")
                    self.assertEqual(len(orch._post_rollback_alerts), 1)
                    orch.discard_pending_alerts()
                    orch._post_rollback_alerts.clear()

    # --- controls ------------------------------------------------------------------------------

    def _assert_ordinary_4409(self, kind):
        divisions, config = self._fixture_4409(kind)
        self.expectErrorLog(
            "MijnRood Sync - Chapter Board Addition Failed"
            if kind == "board"
            else "MijnRood Sync - Team Addition Failed"
        )
        # The board save's first write is a history DELETE that Chapter swallows itself (an applied seat, no
        # step failure), so the ordinary error is aimed at the Chapter row write the step's handler wraps.
        match = "UPDATE `tabChapter`" if kind == "board" else None
        with db_fault_below({self.FRAME_4409[kind]}, ORDINARY_CODE_3758, match=match) as fired:
            result = self._division_contact_event(divisions, **config)
        self.assertTrue(fired)
        self.assertTrue(result["success"], result)
        self.assertGreater(self._sent(self._subject(self.LABEL_4409[kind])), 0)
        body = frappe.db.get_value(
            "Notification Log", {"subject": self._subject(self.LABEL_4409[kind])}, "email_content"
        )
        self.assertIn("applied without that step", body, "an applied event keeps the original wording")
        self.assertNotIn("NOT applied", body)

    def test_control_an_ordinary_board_error_still_applies_and_alerts_after_the_commit(self):
        self._assert_ordinary_4409("board")

    def test_control_an_ordinary_team_error_still_applies_and_alerts_after_the_commit(self):
        self._assert_ordinary_4409("team")

    def _assert_success_silent_4409(self, kind):
        divisions, config = self._fixture_4409(kind)
        result = self._division_contact_event(divisions, **config)
        self.assertTrue(result["success"], result)
        self.assertIn("Added to", result["message"], "control: the seat really happened")
        self.assertEqual(self._sent(self._subject(self.LABEL_4409[kind])), 0)
        self.assertEqual(self._alert_events("mijnrood_sync_step_failed"), [])

    def test_control_a_successful_board_seat_sends_no_alert(self):
        self._assert_success_silent_4409("board")

    def test_control_a_successful_team_seat_sends_no_alert(self):
        self._assert_success_silent_4409("team")
