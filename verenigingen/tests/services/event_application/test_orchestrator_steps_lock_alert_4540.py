"""#4540: a 1213/1205 in a related-records step re-raises AND tells staff after the rollback.

Six steps of ``MijnRoodRelatedRecordsOrchestrator`` (address, Mollie, member account, membership, dues
backfill, volunteer account) alerted staff on an ORDINARY failure but re-raised a lock error silently (#3750),
so staff never learned that the event they thought was applied was abandoned. Same shape as #3758 (volunteer /
role) and #4409 (board / team): queue on the POST-rollback queue, then re-raise.

Fault injection: the real MySQLdb cursor raises (``db_fault_below``, #3758's injector) on the first write the
step itself issues, below frappe.db.sql and every swallowing layer. The event is applied by the real
dispatcher (``apply_event``, the only caller of these steps) and the alert is read back from Notification Log /
Staff Alert Event after the rollback the re-raise ends in. Stubbed: SMTP and ``_record_event_failure`` (it
commits the harness's fixtures). Probe shortcuts, stated: ``Member.status`` / ``Member.user`` and the dues
template name are set directly, standing in for earlier steps / site config that are not under test.
"""

from unittest.mock import patch

import frappe

from verenigingen.mijnrood_sync.services.event_application.dispatcher import (
    MijnRoodEventApplicationService as EventApplicationService,
)
from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
    get_related_records_orchestrator,
)
from verenigingen.tests.fixtures.driver_lock_fault import db_fault_below
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.services.event_application import test_member_step_alerts_2309 as part2309
from verenigingen.tests.services.event_application.test_config_fault_alerts_2309 import (
    _unused_division_id,
)
from verenigingen.tests.services.event_application.test_non_resumable_siblings_3758 import (
    LOCK_FAULTS_3758,
    ORDINARY_CODE_3758,
)

MEMBER_KEY = part2309.MEMBER_KEY
MONEY_KEY = part2309.MONEY_KEY
STEPS_4540 = ("address", "mollie", "account", "membership", "dues_backfill", "volunteer_account")
FRAME_4540 = {
    "address": "_ensure_address",
    "mollie": "_ensure_mollie_data",
    "account": "_ensure_user_account",
    "membership": "_ensure_membership_and_dues",
    "dues_backfill": "_backfill_dues_schedule",
    "volunteer_account": "_ensure_user_account_for_volunteer",
}
LABEL_4540 = {
    "address": "address creation",
    "mollie": "Mollie sync",
    "account": "account creation",
    "membership": "membership creation",
    "dues_backfill": "dues schedule backfill",
    "volunteer_account": "account creation",
}
KEY_4540 = {step: MONEY_KEY if step in ("mollie", "membership", "dues_backfill") else MEMBER_KEY for step in STEPS_4540}
ORDINARY_LOG_4540 = {
    "address": "MijnRood Sync - Address Creation Failed",
    "mollie": "MijnRood Sync - Mollie Sync Failed",
    "account": "MijnRood account creation failed",
    "membership": "MijnRood Sync - Membership Creation Failed",
    "dues_backfill": "MijnRood Sync - Dues Schedule Backfill Failed",
    "volunteer_account": "MijnRood account creation failed",
}
# The first write the step itself makes. Without it the injector would fire on the Error Log row the step's
# ordinary-failure handler writes (still under the same frame) and the control would not test the step.
MATCH_4540 = {
    "address": "`tabAddress`",
    "mollie": "UPDATE `tabMember`",
    "account": "`tabAccount Creation Request`",
    "membership": "`tabMembership`",
    "dues_backfill": "`tabMembership Dues Schedule`",
    "volunteer_account": "`tabAccount Creation Request`",
}
RESOLVER_4540 = "verenigingen.utils.csv.data_transformers.get_dues_schedule_template_from_payment_period"


class TestOrchestratorStepsLockAlert4540(EnhancedTestCase):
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
            first_name="Orch", last_name=f"Lock{frappe.generate_hash(length=6)}"
        )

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
    _member_fields = part2309.TestMemberStepAlerts2309._member_fields
    _address_event = part2309.TestMemberStepAlerts2309._address_event
    _dues_event_at_rate = part2309.TestMemberStepAlerts2309._dues_event_at_rate
    _enable_account_creation = part2309.TestMemberStepAlerts2309._enable_account_creation
    _member_with_membership_in_schedule_state = (
        part2309.TestMemberStepAlerts2309._member_with_membership_in_schedule_state
    )

    # --- fixtures: one real event per step ---------------------------------------------------------

    def _template_4540(self):
        name = frappe.db.get_value("Membership Dues Schedule", {"is_template": 1}, "name")
        self.assertTrue(name, "control: the dues backfill needs a real template to write a schedule from")
        return name

    def _mollie_event_4540(self):
        return self._apply(new_data={**self._member_fields(), "mollie_customer_id": "cst_4540abcdefgh"})

    def _default_membership_type_4540(self):
        """Probe shortcut: the site's default membership type, which the membership step resolves.

        The real ``apply_event`` commits, so the pointer is committed; the restore must be committed too,
        or the next rollback discards it and the pointer dangles once the drain deletes the test type
        (merge-group red, shard 4: every later ``TestDonation`` test failed on "Default Membership Type")."""
        membership_type = self.create_test_membership_type()
        previous = frappe.db.get_single_value("Verenigingen Settings", "default_membership_type")
        self.addCleanup(self._cleanup_default_type_4540, previous)
        self._create_committed_default_type_4540(membership_type.name)

    @staticmethod
    def _create_committed_default_type_4540(value):
        """The one place the pointer is written AND committed (setter and restore share it)."""
        frappe.db.set_single_value("Verenigingen Settings", "default_membership_type", value)
        frappe.db.commit()

    @staticmethod
    def _cleanup_default_type_4540(previous):
        TestOrchestratorStepsLockAlert4540._create_committed_default_type_4540(previous)

    def test_the_default_membership_type_restore_survives_a_rollback_4540(self):
        before = frappe.db.get_single_value("Verenigingen Settings", "default_membership_type")
        self._default_membership_type_4540()
        self.assertNotEqual(
            frappe.db.get_single_value("Verenigingen Settings", "default_membership_type"),
            before,
            "control: the pointer was moved",
        )

        self._cleanup_default_type_4540(before)
        frappe.db.rollback()  # what the next class cleanup / framework rollback does

        self.assertEqual(
            frappe.db.get_single_value("Verenigingen Settings", "default_membership_type") or None,
            before or None,
        )

    def _run_event_4540(self, step):
        """The real apply_event for ``step``'s event. Returns the dispatcher's result (or raises)."""
        if step == "address":
            return self._address_event()
        if step == "mollie":
            return self._mollie_event_4540()
        if step == "account":
            self._enable_account_creation()
            return self._apply(new_data=self._member_fields())
        if step == "membership":
            self._default_membership_type_4540()
            frappe.db.set_value("Member", self.member.name, "status", "Active", update_modified=False)
            # Yearly, as the type: an amount for another frequency is refused before the first write (#4908)
            return self._dues_event_at_rate(rate_cents=15000, period=2)
        if step == "dues_backfill":
            self._member_with_membership_in_schedule_state(with_schedule=False)
            with patch(RESOLVER_4540, return_value=self._template_4540()):
                return self._dues_event_at_rate(rate_cents=15000, period=2)
        # the volunteer-account step: an existing volunteer, no user, a team mapping
        self.create_test_volunteer(self.member.name)
        frappe.db.set_value("Member", self.member.name, "user", None, update_modified=False)
        team = self.create_test_team(status="Active")
        return self._division_contact_event(
            [_unused_division_id()], create_volunteer=True, add_to_team=True, default_team=team.name
        )

    # --- the fix: re-raise AND alert after the rollback -----------------------------------------

    def _assert_survives_4540(self, step, code, exc):
        self.expectErrorLog("MijnRood Event Application Failed")
        with patch.object(EventApplicationService, "_record_event_failure"), db_fault_below(
            {FRAME_4540[step]}, code, match=MATCH_4540[step]
        ) as fired:
            with self.assertRaises(exc):
                self._run_event_4540(step)
        self.assertTrue(fired, "the fault never fired: the test would prove nothing")
        frappe.db.rollback()  # the rollback that follows the re-raise in production
        subject = self._subject(LABEL_4540[step])
        self.assertGreater(self._sent(subject), 0, "the alert did not survive the rollback")
        # one Notification Log per recipient, but exactly one alert event, on this step's key
        self.assertEqual(len(self._alert_events(KEY_4540[step])), 1)
        other = MEMBER_KEY if KEY_4540[step] == MONEY_KEY else MONEY_KEY
        self.assertEqual(self._alert_events(other), [])
        self.assertEqual(get_related_records_orchestrator()._post_rollback_alerts, [])
        body = frappe.db.get_value("Notification Log", {"subject": subject}, "email_content")
        self.assertIn("NOT applied", body)
        self.assertIn(self.last_event_name, body)

    def test_a_deadlock_in_every_step_re_raises_and_the_alert_survives_the_rollback(self):
        for step in STEPS_4540:
            with self.subTest(step=step):
                self._assert_survives_4540(step, *LOCK_FAULTS_3758[0])
                self._reset_4540()

    def test_a_lock_timeout_in_every_step_re_raises_and_the_alert_survives_the_rollback(self):
        for step in STEPS_4540:
            with self.subTest(step=step):
                self._assert_survives_4540(step, *LOCK_FAULTS_3758[1])
                self._reset_4540()

    def _reset_4540(self):
        self._purge()
        get_related_records_orchestrator().reset_acr_dedup()
        self.member = self.create_test_member(
            first_name="Orch", last_name=f"Lock{frappe.generate_hash(length=6)}"
        )

    # --- controls ------------------------------------------------------------------------------

    def test_control_an_ordinary_error_in_every_step_still_applies_and_alerts_after_the_commit(self):
        for step in STEPS_4540:
            with self.subTest(step=step):
                self.expectErrorLog(ORDINARY_LOG_4540[step])
                with db_fault_below(
                    {FRAME_4540[step]}, ORDINARY_CODE_3758, match=MATCH_4540[step]
                ) as fired:
                    result = self._run_event_4540(step)
                self.assertTrue(fired)
                self.assertTrue(result["success"], result)
                subject = self._subject(LABEL_4540[step])
                self.assertGreater(self._sent(subject), 0)
                body = frappe.db.get_value("Notification Log", {"subject": subject}, "email_content")
                self.assertIn("applied without that step", body, "an applied event keeps the original wording")
                self.assertNotIn("NOT applied", body)
                self._reset_4540()

    def test_control_a_successful_event_sends_no_step_alert(self):
        for step in STEPS_4540:
            with self.subTest(step=step):
                result = self._run_event_4540(step)
                self.assertTrue(result["success"], result)
                self.assertEqual(self._sent(self._subject(LABEL_4540[step])), 0)
                self.assertEqual(self._alert_events(KEY_4540[step]), [])
                self._reset_4540()
