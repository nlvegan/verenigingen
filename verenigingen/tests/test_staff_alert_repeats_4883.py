"""#4883: an alert that is repeated for one problem is ONE Staff Alert Event, also without a document.

``_dedupe_key`` only recognised a problem by a document, so an alert with just an ``event_reference`` made
a new open event every time. The opposite risk is guarded here too: two different problems must never share
a reference, or the second one disappears into the event of the first.

Real flow: real recipients, Notification Logs and events. Probe shortcuts, stated: the functions that send
the alert of a caller are called directly with the failures they would be given (their own modules test how
those failures arise), and the follow-up status is written with ``db.set_value``, because no screen sets it.
The event table is MyISAM: rows are removed by key in ``tearDown``.
"""

import threading
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.mijnrood_sync.services.event_application import config_fault_alerts, member_step_alerts
from verenigingen.mijnrood_sync.services.event_application.related_records_orchestrator import (
    get_related_records_orchestrator,
)
from verenigingen.services.chapter import board_seat_expiry_service, chapter_role_events
from verenigingen.tests.fixtures.singleton_backup import singleton_snapshot
from verenigingen.utils import department_hierarchy, notification_helpers, staff_alert_events
from verenigingen.utils.notification_helpers import notify_administrators

EVENT = "Staff Alert Event"
CONFIG = "Verenigingen Email Configuration"
KEY = "zz_repeat_4883"
OTHER_KEY = "zz_other_4883"
UNREGISTERED_KEY = "zz_unregistered_4883"  # recorded, but never delivered
CALLER_KEYS = (
    board_seat_expiry_service.NOTIFICATION_KEY,
    chapter_role_events.NOTIFICATION_KEY,
    "department_approver_sync_skipped",
    member_step_alerts.STEP_FAILED_KEY,
    member_step_alerts.MONEY_STEP_FAILED_KEY,
    config_fault_alerts.DIVISION_UNMAPPED_KEY,
)


class TestRepeatedStaffAlerts4883(FrappeTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        self.tag = frappe.generate_hash(length=8)
        self._config_backup = singleton_snapshot(CONFIG)
        self._config_backup.__enter__()
        self.staff = frappe.get_doc(
            {
                "doctype": "User",
                "email": f"staff4883-{self.tag}@example.com",
                "first_name": "Staff4883",
                "send_welcome_email": 0,
                "roles": [{"role": "Verenigingen Administrator"}],
            }
        ).insert()
        config = frappe.get_single(CONFIG)
        config.notification_types = []
        for key in (KEY, OTHER_KEY, *CALLER_KEYS):
            config.append(
                "notification_types",
                {
                    "notification_key": key,
                    "label": key,
                    "category": "Admin",
                    "recipient_policy": "Fixed",
                    "fixed_recipients": self.staff.name,
                    "enabled": 1,
                },
            )
        config.save()
        # Only the rows that the test itself makes are looked at and removed.
        self.existing = set(self._event_names_4883())

    def tearDown(self):
        for event in set(self._event_names_4883()) - self.existing:
            frappe.db.delete(EVENT, {"name": event})
        frappe.db.delete("Notification Log", {"for_user": self.staff.name})
        frappe.delete_doc("User", self.staff.name, force=True)
        try:
            self._config_backup.__exit__(None, None, None)
        finally:
            super().tearDown()

    def _event_names_4883(self):
        keys = [KEY, OTHER_KEY, UNREGISTERED_KEY, *CALLER_KEYS]
        return frappe.get_all(EVENT, filters={"notification_key": ["in", keys]}, pluck="name")

    def _repeat_4883(self, reference, key=KEY, **kwargs):
        return notify_administrators(
            subject=f"s {self.tag}",
            message="<p>m</p>",
            notification_key=key,
            event_reference=reference,
            exclude_users=["Administrator"],
            staff_alert=True,
            requires_action=True,
            **kwargs,
        )

    def _new_events_4883(self):
        return frappe.get_all(
            EVENT,
            filters={"name": ["in", list(set(self._event_names_4883()) - self.existing)]},
            fields=["name", "reference_doctype", "reference_name", "attempts", "action_status", "outcome"],
        )

    def _bell_messages_4883(self):
        return frappe.db.count("Notification Log", {"for_user": self.staff.name})

    # ---- the rule -------------------------------------------------------------------------------
    def test_the_same_reference_twice_is_one_event_and_staff_are_told_twice(self):
        first = self._repeat_4883(f"problem {self.tag}")
        second = self._repeat_4883(f"problem {self.tag}")

        events = self._new_events_4883()
        self.assertEqual(len(events), 1, events)
        self.assertEqual((events[0].attempts, events[0].action_status), (2, "Open"))
        self.assertEqual(events[0].outcome, "Delivered")
        self.assertEqual(events[0].reference_name, f"problem {self.tag}")
        self.assertEqual(self._bell_messages_4883(), 2, "how often staff are told does not change")
        self.assertEqual(first, second)

    def test_another_reference_or_another_key_is_another_event(self):
        self._repeat_4883("a")
        self._repeat_4883("b")
        self._repeat_4883("a", key=OTHER_KEY)
        self.assertEqual([e.attempts for e in self._new_events_4883()], [1, 1, 1])

    def test_a_reference_is_never_mistaken_for_a_document(self):
        self._repeat_4883("a")
        self._repeat_4883("User|a")
        self._repeat_4883(None, document_type="User", document_name="Guest")
        self._repeat_4883("User|Guest")
        self._repeat_4883("Guest")
        events = self._new_events_4883()
        self.assertEqual([e.attempts for e in events], [1, 1, 1, 1, 1])
        self.assertEqual(
            sorted((e.reference_doctype or "", e.reference_name) for e in events),
            [("", "Guest"), ("", "User|Guest"), ("", "User|a"), ("", "a"), ("User", "Guest")],
        )

    def test_without_a_reference_and_a_document_every_alert_stays_its_own_event(self):
        self._repeat_4883(None)
        self._repeat_4883(None)
        # a document type alone does not say which document
        self._repeat_4883(None, document_type="User")
        self._repeat_4883(None, document_type="User")
        self.assertEqual([e.attempts for e in self._new_events_4883()], [1, 1, 1, 1])

    def test_a_done_problem_that_returns_is_open_again_and_not_needed_stays_but_staff_are_told(self):
        for status, afterwards in (("Done", "Open"), ("Not needed", "Not needed")):
            with self.subTest(status=status):
                self._repeat_4883(status)
                event = frappe.db.get_value(EVENT, {"notification_key": KEY, "reference_name": status})
                frappe.db.set_value(EVENT, event, "action_status", status, update_modified=False)
                told = self._bell_messages_4883()
                self._repeat_4883(status)
                self.assertEqual(frappe.db.get_value(EVENT, event, "action_status"), afterwards)
                self.assertEqual(self._bell_messages_4883(), told + 1)

    def test_a_repeat_shows_no_error_to_the_person_who_caused_it(self):
        """Frappe queues "Staff Alert Event ... already exists" in red before it raises the duplicate."""
        self._repeat_4883("quiet")
        frappe.clear_messages()
        frappe.msgprint("something the caller said")
        self._repeat_4883("quiet")
        self.assertEqual([m["message"] for m in frappe.get_message_log()], ["something the caller said"])
        frappe.clear_messages()

    def test_two_connections_at_the_same_moment_make_one_event_and_no_error(self):
        site, sites_path = frappe.local.site, frappe.local.sites_path
        references = [f"{self.tag} round {number}" for number in range(10)]
        start = threading.Barrier(2, timeout=30)
        problems = []

        def _alert_from_another_connection_4883():
            try:
                frappe.init(site=site, sites_path=sites_path)
                frappe.connect()
                for reference in references:
                    start.wait()
                    notify_administrators(
                        subject="s",
                        message="m",
                        notification_key=UNREGISTERED_KEY,  # so the threads leave only events
                        event_reference=reference,
                        staff_alert=True,
                    )
                    if frappe.get_message_log():
                        problems.append(frappe.get_message_log())
            except Exception as error:  # reported on the main thread below
                problems.append(repr(error))
            finally:
                frappe.db.rollback()
                frappe.destroy()

        recorder_errors = {"method": ["like", "Staff Alert Event could not be recorded%"]}
        before = frappe.db.count("Error Log", recorder_errors)
        threads = [threading.Thread(target=_alert_from_another_connection_4883) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(90)
        self.assertFalse(any(thread.is_alive() for thread in threads))

        self.assertEqual(problems, [])
        self.assertEqual(frappe.db.count("Error Log", recorder_errors), before)
        events = self._new_events_4883()
        self.assertEqual(sorted(e.reference_name for e in events), references)
        self.assertEqual({e.attempts for e in events}, {2}, "no attempt is lost")
        self.assertEqual({e.outcome for e in events}, {"Skipped - key not in registry"}, "none is left Pending")

    def test_an_alert_that_overlaps_a_repeat_still_counts_its_own_recipients(self):
        """The repeat starts and ends after the first was delivered but before the first is finished."""
        real, overlapping = notification_helpers._notify_administrators, []

        def _deliver_then_overlap(*args):
            result = real(*args)
            if not overlapping:
                overlapping.append(True)
                self._repeat_4883("overlap")
            return result

        with patch.object(notification_helpers, "_notify_administrators", _deliver_then_overlap):
            self._repeat_4883("overlap")
        self.assertEqual(self._bell_messages_4883(), 2, "control: both were delivered")
        event = frappe.db.get_value(
            EVENT,
            {"notification_key": KEY, "reference_name": "overlap"},
            ["outcome", "recipient_count", "attempts"],
            as_dict=True,
        )
        self.assertEqual((event.outcome, event.recipient_count, event.attempts), ("Delivered", 1, 2))

    def test_a_returning_problem_is_at_the_top_of_the_list(self):
        meta = frappe.get_meta(EVENT)
        self.assertEqual((meta.sort_field, meta.sort_order), ("last_attempt_at", "DESC"))
        for fieldname in ("last_attempt_at", "raised_at"):
            self.assertTrue(meta.get_field(fieldname).in_list_view, fieldname)
        self._repeat_4883("old")
        self._repeat_4883("new")
        self._repeat_4883("old")
        listed = frappe.get_list(
            EVENT, filters={"notification_key": KEY}, fields=["reference_name", "raised_at", "last_attempt_at"]
        )
        self.assertEqual([row.reference_name for row in listed], ["old", "new"])
        self.assertLess(listed[0].raised_at, listed[1].raised_at, "the first time it was raised is kept")

    # ---- the callers: a repeat is one event, a different problem is not ----------------------------
    def _assert_one_event_per_problem_4883(self, send, problems):
        """Send every problem twice: each is one event, and all of them were told both times."""
        for problem in problems:
            send(*problem)
        for problem in problems:
            send(*problem)
        events = self._new_events_4883()
        self.assertEqual([e.attempts for e in events], [2] * len(problems), events)
        self.assertEqual(self._bell_messages_4883(), 2 * len(problems), "control: every alert was sent")

    def test_board_seats_that_could_not_be_ended(self):
        def _send(*failed):
            # the claim that keeps a chapter quiet for a week is not under test: every call is "a week later"
            with patch.object(board_seat_expiry_service, "_claim", return_value=f"zz4883:{self.tag}"):
                board_seat_expiry_service._alert_staff(list(failed))

        utrecht, breda = ("Utrecht", ["row1", "row2"], "boom"), ("Breda", ["row3"], "boom")
        self._assert_one_event_per_problem_4883(
            _send,
            [
                (utrecht,),
                (breda,),
                (utrecht, breda),
                (("Utrecht", ["row4"], "boom"),),  # another person keeps board access
                (("Utrecht", ["row1", "row2"], "bang"),),
            ],
        )
        # a seat that lost its chapter fails in the same run as another one: staff must still be told
        told = self._bell_messages_4883()
        _send((None, ["row5"], "boom"), utrecht)
        _send(utrecht, (None, ["row5"], "boom"))
        self.assertEqual(self._bell_messages_4883(), told + 2)
        self.assertEqual(len(self._new_events_4883()), 6)
        # the order in which the job finds them says nothing about the problem
        _send(breda, ("Utrecht", ["row2", "row1"], "boom"))
        self.assertEqual(len(self._new_events_4883()), 6)

    def test_holders_whose_board_access_was_not_withdrawn(self):
        ann, bob = ("ann@example.com", "boom"), ("bob@example.com", "boom")
        self._assert_one_event_per_problem_4883(
            chapter_role_events._alert_failed_holders,
            [
                ("Treasurer", [ann]),
                ("Treasurer", [bob]),
                ("Secretary", [ann]),
                ("Treasurer", [ann, bob]),
                ("Treasurer", [("ann@example.com", "bang")]),
            ],
        )
        chapter_role_events._alert_failed_holders("Treasurer", [bob, ann])
        self.assertEqual(len(self._new_events_4883()), 5)

    def test_departments_that_were_skipped(self):
        def _send(company, *departments):
            manager = department_hierarchy.DepartmentHierarchyManager.__new__(
                department_hierarchy.DepartmentHierarchyManager
            )
            manager.company = company
            manager.skipped_departments = [{"department": d, "company": company} for d in departments]
            with patch.object(manager, "_claim_skip_alert", return_value=f"zz4883:{self.tag}"):
                manager.alert_skipped_departments("Seat ended")

        self._assert_one_event_per_problem_4883(
            _send, [("One", "Utrecht"), ("One", "Breda"), ("Two", "Utrecht"), ("One", "Utrecht", "Breda")]
        )
        _send("One", "Breda", "Utrecht")
        self.assertEqual(len(self._new_events_4883()), 4)

    def test_a_sync_step_that_failed_for_a_member(self):
        self._assert_one_event_per_problem_4883(
            member_step_alerts.send_step_failed_alert,
            [
                ("dues_update", "M-1", "boom"),
                ("dues_update", "M-1", "bang"),
                ("dues_update", "M-2", "boom"),
                ("mollie", "M-1", "boom"),
                ("address", "M-1", "boom"),
                # an abandoned event has to be applied again, each of them
                ("dues_update", "M-1", "lock", "EVENT-1"),
                ("dues_update", "M-1", "lock", "EVENT-2"),
            ],
        )

    def test_two_abandoned_sync_events_are_both_told_and_the_same_one_once_a_day(self):
        """Each abandoned event was not applied at all and has to be applied again: two events are two losses,
        also for one member, step and reason. The same event that fails again is the same problem."""
        orchestrator = get_related_records_orchestrator()
        member = f"M-{self.tag}"

        def _send(event, **kwargs):
            orchestrator.alert_step_failed("dues_update", member, "lock", event=frappe._dict(name=event), **kwargs)
            orchestrator.flush_pending_alerts()
            orchestrator.flush_post_rollback_alerts()
            return self._bell_messages_4883()

        self.addCleanup(self._drop_claims_4883, member_step_alerts.MONEY_STEP_FAILED_KEY)
        self._drop_claims_4883(member_step_alerts.MONEY_STEP_FAILED_KEY)
        told = [_send(event, after_rollback=True) for event in ("E-1", "E-2", "E-1")]
        # an applied event without the step: done by hand once, whichever event it was
        told += [_send(event) for event in ("E-3", "E-4")]
        self.assertEqual(told, [1, 2, 2, 3, 3])
        self.assertEqual(len(self._new_events_4883()), 3)

    def _drop_claims_4883(self, key):
        for claim in frappe.cache.get_keys(f"*{key}*"):
            frappe.cache.delete(claim.decode() if isinstance(claim, bytes) else claim)

    def test_a_division_without_a_chapter(self):
        def _send(division, reason, member):
            config_fault_alerts.send_division_unmapped_alert(division, reason, "d", member, "E")

        self._assert_one_event_per_problem_4883(
            _send, [(1, "no chapter", "M-1"), (2, "no chapter", "M-1"), (1, "two chapters", "M-1")]
        )
        _send(1, "no chapter", "M-2")  # one setting to correct, whoever it was seen on
        self.assertEqual(len(self._new_events_4883()), 3)

    def test_a_board_seat_that_stays_because_the_division_is_unknown_is_a_problem_per_member(self):
        def _send(member):
            config_fault_alerts.send_division_unmapped_alert(1, "unmapped (removal)", "d", member, "E")

        self._assert_one_event_per_problem_4883(_send, [("M-1",), ("M-2",)])

    def test_the_name_of_a_problem_fits_the_field(self):
        reference = staff_alert_events.problem_reference("k", "x" * 500)
        self.assertLess(len(reference), 30)
        self.assertNotEqual(
            staff_alert_events.problem_reference("k", "a", "b"), staff_alert_events.problem_reference("k", "ab")
        )
