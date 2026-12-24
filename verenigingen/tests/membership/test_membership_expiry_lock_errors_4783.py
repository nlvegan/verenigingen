"""#4783: the jobs that expire memberships must stop on a lock error instead of logging it and going on.

MariaDB rolls the WHOLE transaction back on a deadlock (1213), so the memberships the run had already
expired were Active again while the job counted them. Any other error undoes only its own membership.
"""

import threading
from unittest import mock

import frappe
from frappe.utils import add_days, today
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import db_fault_below
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.membership import membership as membership_module
from verenigingen.verenigingen.doctype.membership import scheduler
from verenigingen.verenigingen.doctype.membership.membership import Membership

EXPIRY_JOB = "verenigingen.verenigingen.doctype.membership.scheduler.process_expired_memberships"
EXPIRY_LOCK = "sched_process_expired_memberships"
EMAIL_FACTORY = "verenigingen.services.communication.email_service.get_email_service"
LOCK_ERRORS = ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError))


class TestMembershipExpiryLockErrors4783(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        own = self._create_two_due_memberships_4783()
        # The jobs' own order decides which one is reached first.
        self.first, self.second = frappe.get_all(
            "Membership", filters={"name": ["in", own]}, pluck="name"
        )

    def _create_two_due_memberships_4783(self):
        """Committed, because a 1213 (and the scheduler) rolls back everything that is not."""
        membership_type = self.create_test_membership_type(membership_type_name="Expiry 4783")
        names = []
        for _i in range(2):
            membership = self.create_test_membership(
                member=self.create_test_member().name,
                membership_type=membership_type.name,
                skip_dues_schedule_creation=True,
            )
            frappe.db.set_value(
                "Membership", membership.name, "renewal_date", add_days(today(), -2), update_modified=False
            )
            names.append(membership.name)
            self._delete_error_logs_4783(membership.name)  # names are reused, rows of an older run stay
            self.addCleanup(self._delete_error_logs_4783, membership.name)
        frappe.db.commit()
        return names

    @staticmethod
    def _delete_error_logs_4783(name):
        # Error Log is MyISAM: a rollback does not remove these rows.
        for field in ("method", "error"):
            frappe.db.delete("Error Log", {field: ["like", f"%{name}%"]})

    def _cleanup_job_run_4783(self, job, last_execution):
        frappe.db.rollback()
        frappe.db.delete("Scheduled Job Log", {"scheduled_job_type": job, "name": ["not in", self.old_logs]})
        frappe.db.set_value("Scheduled Job Type", job, "last_execution", last_execution, update_modified=False)
        frappe.db.commit()

    def _run_as_scheduler_4783(self):
        """Run through Scheduled Job Type.execute(), with its real commit and rollback."""
        job, last_execution = frappe.db.get_value(
            "Scheduled Job Type", {"method": EXPIRY_JOB}, ["name", "last_execution"]
        )
        self.old_logs = frappe.get_all("Scheduled Job Log", {"scheduled_job_type": job}, pluck="name") or [""]
        self.addCleanup(self._cleanup_job_run_4783, job, last_execution)
        frappe.get_doc("Scheduled Job Type", job).execute()
        logs = frappe.get_all(
            "Scheduled Job Log",
            {"scheduled_job_type": job, "name": ["not in", self.old_logs]},
            ["status", "details"],
        )
        self.assertEqual(len(logs), 1)
        return logs[0]

    def _status_4783(self, name):
        return frappe.db.get_value("Membership", name, "status")

    def _error_logs_4783(self, name):
        return frappe.db.get_all("Error Log", {"error": ["like", f"%{name}%"]}, pluck="error") + (
            frappe.db.get_all("Error Log", {"method": ["like", f"%{name}%"]}, pluck="method")
        )

    def _assert_expiry_lock_is_free(self):
        self.assertIsNone(frappe.db.sql("SELECT IS_USED_LOCK(%s)", EXPIRY_LOCK)[0][0])

    def _break_member_of(self, membership_name):
        """A dangling Customer link: the Member save that follows the Membership save is refused."""
        member = frappe.db.get_value("Membership", membership_name, "member")
        frappe.db.set_value("Member", member, "customer", "CUST-MISSING-4783", update_modified=False)

    def _second_session_4783(self, site, holding, job_at_second, out):
        """Hold the second membership's row, then ask for the first one's, which the job holds."""
        try:
            frappe.init(site=site)
            frappe.connect()
            # InnoDB sacrifices the transaction that changed least; make sure that is the job.
            frappe.db.sql(
                "INSERT INTO `tabSingles` (doctype, field, value) SELECT '_Rival 4783', seq, '' FROM seq_1_to_5000"
            )
            row = "SELECT name FROM `tabMembership` WHERE name = %s FOR UPDATE"
            frappe.db.sql(row, self.second)
            holding.set()
            out.append(job_at_second.wait(60))
            frappe.db.sql(row, self.first)
            out.append("got both rows")
        except Exception as exc:  # reported to the asserting thread
            out.append(f"{type(exc).__name__}: {exc}")
        finally:
            holding.set()
            frappe.db.sql("ROLLBACK")
            frappe.destroy()

    # ------------------------------------------------------------------ process_expired_memberships

    def test_real_deadlock_on_the_second_membership_fails_the_run(self):
        holding, job_at_second, out = threading.Event(), threading.Event(), []
        rival = threading.Thread(
            target=self._second_session_4783, args=(frappe.local.site, holding, job_at_second, out)
        )
        real = membership_module.cancel_dues_schedule_if_end_of_period_cancelled

        def report_progress(membership):
            if membership.name == self.second:
                job_at_second.set()
            return real(membership)

        rival.start()
        self.assertTrue(holding.wait(60))
        # Mock justified: call-through, it only tells the rival that the first membership is done.
        with mock.patch.object(
            membership_module, "cancel_dues_schedule_if_end_of_period_cancelled", report_progress
        ):
            log = self._run_as_scheduler_4783()
        rival.join(60)

        self.assertEqual(out, [True, "got both rows"], "the job must have been the deadlock victim")
        self.assertEqual([self._status_4783(self.first), self._status_4783(self.second)], ["Active", "Active"])
        self.assertEqual(log.status, "Failed")
        self.assertIn("QueryDeadlockError", log.details)
        self._assert_expiry_lock_is_free()

    def test_run_without_errors_is_complete(self):
        log = self._run_as_scheduler_4783()

        self.assertEqual(log.status, "Complete")
        self.assertEqual([self._status_4783(self.first), self._status_4783(self.second)], ["Expired", "Expired"])

    def test_lock_errors_leave_the_expiry_job(self):
        for code, error in LOCK_ERRORS:
            with self.subTest(code=code):
                with db_fault_below({"process_expired_memberships"}, code, match=self.second) as fired:
                    with self.assertRaises(error):
                        scheduler.process_expired_memberships()
                self.assertTrue(fired, "the injected lock error never fired")
                self.assertEqual(self._error_logs_4783(self.second), [])
                self._assert_expiry_lock_is_free()
                frappe.db.rollback()

    def test_job_timeout_leaves_the_expiry_job(self):
        """RQ raises its timeout once: logging it as one membership's failure would run past the limit."""
        with mock.patch.object(Membership, "save", side_effect=JobTimeoutException("300s")) as save:
            with self.assertRaises(JobTimeoutException):
                scheduler.process_expired_memberships()

        self.assertEqual(save.call_count, 1)
        self.assertEqual(self._error_logs_4783(self.first), [])
        self._assert_expiry_lock_is_free()

    def test_membership_failing_halfway_is_undone_and_the_other_one_expires(self):
        # Broken first: the job goes on. Broken second: what was already expired stays.
        for broken, valid in ((self.first, self.second), (self.second, self.first)):
            with self.subTest(broken="first" if broken == self.first else "second"):
                self._break_member_of(broken)

                count = scheduler.process_expired_memberships()

                self.assertEqual(self._status_4783(broken), "Active")
                self.assertEqual(self._status_4783(valid), "Expired")
                self.assertEqual(count, 1)
                logs = frappe.db.get_all("Error Log", {"method": ["like", f"%{broken}%"]}, pluck="error")
                self.assertEqual(len(logs), 1)
                self.assertIn("CUST-MISSING-4783", logs[0])
                frappe.db.rollback()

    # ------------------------------------------------------------------ process_membership_statuses

    def test_lock_errors_leave_the_status_job(self):
        for code, error in LOCK_ERRORS:
            with self.subTest(code=code):
                with db_fault_below({"process_membership_statuses"}, code, match=self.second) as fired:
                    with self.assertRaises(error):
                        membership_module.process_membership_statuses()
                self.assertTrue(fired, "the injected lock error never fired")
                self.assertEqual(self._error_logs_4783(self.second), [])
                frappe.db.rollback()

    def test_job_timeout_leaves_the_status_job(self):
        with mock.patch.object(Membership, "save", side_effect=JobTimeoutException("300s")) as save:
            with self.assertRaises(JobTimeoutException):
                membership_module.process_membership_statuses()

        self.assertEqual(save.call_count, 1)
        self.assertEqual(self._error_logs_4783(self.first), [])

    def test_status_job_undoes_only_the_membership_that_fails_halfway(self):
        real = Membership.save

        def save_then_fail(membership, *args, **kwargs):
            real(membership, *args, **kwargs)
            if membership.name == self.first:
                raise frappe.ValidationError("after the write 4783")

        # Mock justified: fault injection after the real write; nothing follows the save in this job.
        with mock.patch.object(Membership, "save", save_then_fail):
            membership_module.process_membership_statuses()

        self.assertEqual(self._status_4783(self.first), "Active")
        self.assertEqual(self._status_4783(self.second), "Expired")

    # ------------------------------------------------------------------ send_renewal_reminders

    def test_job_timeout_leaves_the_reminder_job(self):
        template = "membership_renewal_reminder"
        if not frappe.db.exists("Email Template", template):
            frappe.get_doc(
                {"doctype": "Email Template", "name": template, "subject": "s", "response": "r"}
            ).insert()
        for name in (self.first, self.second):
            frappe.db.set_value("Membership", name, "renewal_date", add_days(today(), 30))

        with mock.patch(EMAIL_FACTORY, side_effect=JobTimeoutException("300s")) as factory:
            with self.assertRaises(JobTimeoutException):
                scheduler.send_renewal_reminders()

        self.assertEqual(factory.call_count, 1)
