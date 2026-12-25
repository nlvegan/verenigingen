"""The daily job that sets SEPA mandates past their end date to Expired (#4905)."""

from unittest.mock import patch

import frappe
from frappe.utils import add_days, formatdate, today
from rq.timeouts import JobTimeoutException

from verenigingen.hooks.scheduler import scheduler_events
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.notification_helpers import notify_administrators
from verenigingen.verenigingen_payments.services import sepa_mandate_expiry_service as service

JOB = "verenigingen.verenigingen_payments.services.sepa_mandate_expiry_service.expire_ended_mandates"
FAILURE_LOG = "SEPA mandate could not be set to Expired"
DELIVERED = {"success": True, "notifications_created": 1}


class TestExpireEndedMandates4905(EnhancedTestCase):
    def setUp(self):
        self.mandates_4905 = []
        # Registered first, so it runs after the drain: the job commits, and a deleted document leaves rows.
        self.addCleanup(self._cleanup_what_the_drain_leaves_4905)
        super().setUp()
        # Mock justified: the message would be an e-mail. What is asserted is what staff are sent.
        notify = patch.object(service, "notify_administrators", return_value=DELIVERED)
        self.notify_4905 = notify.start()
        self.addCleanup(notify.stop)
        self.assertEqual(self._run_4905()["expired"], [], "another test left an ended mandate")
        self.notify_4905.reset_mock()

    def _cleanup_what_the_drain_leaves_4905(self):
        if self.mandates_4905:
            for doctype in ("Comment", "SEPA Audit Log"):
                frappe.db.delete(
                    doctype,
                    {"reference_doctype": "SEPA Mandate", "reference_name": ["in", self.mandates_4905]},
                )
        frappe.db.commit()

    def _create_mandate_4905(self, days=-1, member=None, first_name="Ended", **values):
        """A mandate whose last day is `days` from today and that nobody saved since."""
        member = member or self.create_test_member(first_name=first_name, last_name="Mandate").name
        mandate = self.create_test_sepa_mandate(
            member=member, status="Active", **{"used_for_memberships": 1, **values}
        )
        if days is not None:
            frappe.db.set_value("SEPA Mandate", mandate.name, "expiry_date", add_days(today(), days))
        self.mandates_4905.append(mandate.name)
        frappe.db.commit()  # the job rolls back and commits
        return mandate

    def _create_staff_user_4905(self):
        self.addCleanup(self._cleanup_real_message_4905)
        user = self.create_test_user(
            f"staff4905.{frappe.generate_hash(length=8)}@test.invalid", roles=["Verenigingen Administrator"]
        )
        frappe.db.commit()
        return user

    @staticmethod
    def _cleanup_real_message_4905():
        reference = f"{service.REPORT_REFERENCE}:{today()}"
        frappe.db.delete("Staff Alert Event", {"reference_name": reference})
        frappe.db.delete("Notification Log", {"subject": ["like", "%SEPA mandate(s) ended%"]})
        frappe.db.commit()

    @staticmethod
    def _run_4905():
        return service.expire_ended_mandates()

    @staticmethod
    def _status_4905(mandate):
        return frappe.db.get_value("SEPA Mandate", mandate.name, ["status", "is_active"])

    def _notes_4905(self, mandate):
        return frappe.get_all(
            "Comment",
            {"reference_name": mandate.name, "content": ["like", "Set to Expired automatically%"]},
            pluck="content",
        )

    def test_it_runs_every_day_on_the_long_queue(self):
        self.assertIn(JOB, scheduler_events["daily_long"])
        self.assertIs(frappe.get_attr(JOB), service.expire_ended_mandates)

    def test_only_an_active_mandate_past_its_end_date(self):
        ended = self._create_mandate_4905()
        last_day = self._create_mandate_4905(days=0)
        open_ended = self._create_mandate_4905(days=None)
        suspended = self._create_mandate_4905()
        frappe.db.set_value("SEPA Mandate", suspended.name, "status", "Suspended")
        with (
            patch("frappe.sendmail") as mail,  # Mock justified: External Service - e-mail must not be sent
            patch.object(service, "_expire", side_effect=service._expire) as saved,
        ):
            result = self._run_4905()
        saved.assert_called_once_with(ended.name)  # the others are not even locked
        self.assertEqual(result, {"expired": [ended.name], "failed": [], "reported": [ended.name]})
        self.assertEqual(self._status_4905(ended), ("Expired", 0))
        self.assertEqual(self._status_4905(last_day), ("Active", 1))
        self.assertEqual(self._status_4905(open_ended), ("Active", 1))
        self.assertEqual(self._status_4905(suspended)[0], "Suspended")
        mail.assert_not_called()  # the member gets nothing

    def test_the_member_link_and_the_audit_row_follow(self):
        ended = self._create_mandate_4905()
        before = frappe.db.count("SEPA Audit Log", {"reference_name": ended.name})
        self._run_4905()
        link = frappe.db.get_value(
            "Member SEPA Mandate Link", {"sepa_mandate": ended.name}, ["status", "is_current"]
        )
        self.assertEqual(link, ("Expired", 0))
        rows = frappe.get_all("SEPA Audit Log", {"reference_name": ended.name}, pluck="action")
        self.assertEqual(len(rows), before + 1)
        self.assertIn("mandate_status_changed", rows)

    def test_a_second_run_does_and_says_nothing(self):
        ended = self._create_mandate_4905()
        self._run_4905()
        modified = frappe.db.get_value("SEPA Mandate", ended.name, "modified")
        self.notify_4905.reset_mock()
        self.assertEqual(self._run_4905(), {"expired": [], "failed": [], "reported": []})
        self.notify_4905.assert_not_called()
        self.assertEqual(frappe.db.get_value("SEPA Mandate", ended.name, "modified"), modified)
        self.assertEqual(self._notes_4905(ended), [service.EXPIRED_AND_HANDLED_NOTE])

    def test_staff_get_one_message_about_who_has_no_other_mandate(self):
        first = self._create_mandate_4905(first_name="First")
        second = self._create_mandate_4905(first_name="Second")
        covered = self._create_mandate_4905(first_name="Covered")
        # A new mandate beside the ended one: possible only because nobody saved the old one.
        frappe.db.set_value("SEPA Mandate", covered.name, "status", "Draft")
        self._create_mandate_4905(days=None, member=covered.member)
        frappe.db.set_value("SEPA Mandate", covered.name, "status", "Active")
        donations_only = self._create_mandate_4905(first_name="Donor")
        self._create_mandate_4905(
            days=None, member=donations_only.member, used_for_memberships=0, used_for_donations=1
        )
        result = self._run_4905()
        self.assertEqual(len(result["expired"]), 4)
        self.assertEqual(set(result["reported"]), {first.name, second.name, donations_only.name})
        self.notify_4905.assert_called_once()
        sent = self.notify_4905.call_args.kwargs
        for mandate in (first, second, donations_only):
            self.assertIn(mandate.member, sent["message"])
            self.assertIn(f"{mandate.mandate_id} for memberships ended on", sent["message"])
        self.assertIn(formatdate(add_days(today(), -1)), sent["message"])
        self.assertNotIn(covered.member, sent["message"])
        self.assertEqual((sent["notification_key"], sent["staff_alert"]), ("sepa_monitoring_alert", True))

    def test_the_message_arrives_by_the_normal_way(self):
        """Not mocked here: the key, the reference and the recipients are the real ones."""
        self.expectErrorLog("No active email account", "Notification", "email")
        ended = self._create_mandate_4905()
        staff = self._create_staff_user_4905()
        self.notify_4905.side_effect = notify_administrators
        self.assertEqual(self._run_4905()["reported"], [ended.name])
        received = frappe.get_all(
            "Notification Log", {"for_user": staff.name}, ["subject", "email_content"], order_by="creation desc"
        )
        self.assertEqual(len(received), 1)
        self.assertIn("1 SEPA mandate(s) ended", received[0].subject)
        self.assertIn(ended.mandate_id, received[0].email_content)
        events = frappe.get_all(
            "Staff Alert Event", {"reference_name": f"{service.REPORT_REFERENCE}:{today()}"}, pluck="name"
        )
        self.assertEqual(len(events), 1)

    def test_a_message_that_reached_nobody_is_sent_the_next_day(self):
        ended = self._create_mandate_4905()
        for answer in ({"success": False}, ValueError("no mail server")):
            with self.subTest(answer=answer):
                self.expectErrorLog("SEPA mandate expiry report failed")
                self.notify_4905.side_effect = [answer]
                self.assertEqual(self._run_4905()["reported"], [])
                self.assertEqual(self._notes_4905(ended), [service.EXPIRED_NOTE])
        self.notify_4905.side_effect = None
        self.assertEqual(self._run_4905()["reported"], [ended.name])

    def test_one_bad_record_does_not_stop_the_others(self):
        self.expectErrorLog(FAILURE_LOG)
        bad, good = self._create_mandate_4905(days=-2), self._create_mandate_4905()
        frappe.db.set_value("SEPA Mandate", bad.name, "iban", "NL00BAD0000000000")
        result = self._run_4905()
        self.assertEqual((result["expired"], result["failed"]), ([good.name], [bad.name]))
        self.assertEqual(self._status_4905(bad)[0], "Active")
        self.assertEqual(self._notes_4905(bad), [])
        self.assertTrue(frappe.db.exists("Error Log", {"method": FAILURE_LOG, "error": ["like", f"%{bad.name}%"]}))

    def test_a_member_link_that_could_not_be_written_undoes_the_mandate(self):
        """The save only notes such an error in a flag."""
        self.expectErrorLog(FAILURE_LOG, "SEPA")
        ended = self._create_mandate_4905()
        with driver_fault(1054, match="UPDATE `tabMember SEPA Mandate Link`") as fired:
            result = self._run_4905()
        self.assertTrue(fired)
        self.assertEqual(result["failed"], [ended.name])
        self.assertEqual(self._status_4905(ended), ("Active", 1))

    def test_a_lock_error_or_a_timeout_ends_the_run_and_loses_nothing(self):
        self.expectErrorLog("SEPA", "status-change audit logging failed")
        cases = {
            "1213": (1213, None, frappe.QueryDeadlockError, "ROLLBACK"),
            "1205": (1205, None, frappe.QueryTimeoutError, None),
            "timeout": (0, JobTimeoutException, JobTimeoutException, None),
        }
        for label, (code, error_class, expected, rollback_sql) in cases.items():
            with self.subTest(label):
                done, stopped = self._create_mandate_4905(days=-9), self._create_mandate_4905(days=-1)
                self.notify_4905.reset_mock()
                with driver_fault(
                    code,
                    predicate=lambda text, args, name=stopped.name: "FOR UPDATE" in text
                    and name in str(args) + text,
                    error_class=error_class,
                    rollback_sql=rollback_sql,
                ) as fired:
                    with self.assertRaises(expected):
                        self._run_4905()
                self.assertTrue(fired)
                frappe.db.rollback()  # what the job runner does
                self.assertEqual(self._status_4905(done)[0], "Expired")
                self.assertEqual(self._status_4905(stopped)[0], "Active")
                self.notify_4905.assert_not_called()
                # The next run finishes the work, and tells staff about both.
                self.assertEqual(set(self._run_4905()["reported"]), {done.name, stopped.name})

    def test_a_deadlock_that_the_audit_hook_hides_is_not_a_success(self):
        self.expectErrorLog("SEPA", "audit")
        ended = self._create_mandate_4905()
        with driver_fault(1213, match="INSERT INTO `tabSEPA Audit Log`", rollback_sql="ROLLBACK") as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                self._run_4905()
        self.assertTrue(fired)
        frappe.db.rollback()
        self.assertEqual(self._status_4905(ended), ("Active", 1))
        self.assertEqual(self._run_4905()["expired"], [ended.name])

    def test_a_mandate_that_changed_since_the_list_was_read_is_left_alone(self):
        ended = self._create_mandate_4905()
        frappe.db.set_value("SEPA Mandate", ended.name, "expiry_date", add_days(today(), 30))
        self.assertFalse(service._expire(ended.name))
        self.assertEqual(self._status_4905(ended), ("Active", 1))

    def test_a_long_list_is_cut_and_names_are_escaped(self):
        rows = [
            frappe._dict(
                name=f"M{i}",
                mandate_id=f"<i>{i}",
                member=None,
                account_holder_name="<script>",
                expiry_date=today(),
                missing=["donations"],
            )
            for i in range(service.LISTED_IN_REPORT + 3)
        ]
        report = service._report(rows)
        self.assertIn("and 3 more", report)
        self.assertNotIn("<script>", report)
        self.assertNotIn("<i>", report)
