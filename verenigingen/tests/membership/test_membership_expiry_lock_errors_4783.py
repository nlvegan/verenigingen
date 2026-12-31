"""#4783: a lock error on one membership must fail the run, and cost only that membership.

MariaDB rolls the WHOLE transaction back on a deadlock (1213). The jobs that expire memberships logged it
and went on, so the memberships they had already expired were Active again while the run read Complete.
Each membership is now committed on its own; a lock error is raised after the others are done, so one
membership that is locked on every run does not keep the rest from expiring.

These tests commit for real. The jobs only get to see this test's own memberships.
"""

import threading
from unittest import mock

import frappe
from frappe.utils import add_days, getdate, today
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.db_advisory_lock import database_lock_name
from verenigingen.verenigingen.doctype.membership import membership as membership_module
from verenigingen.verenigingen.doctype.membership import scheduler
from verenigingen.verenigingen.doctype.membership.membership import Membership

EXPIRY_JOB = "verenigingen.verenigingen.doctype.membership.scheduler.process_expired_memberships"
EXPIRY_LOCK = "sched_process_expired_memberships"
EMAIL_FACTORY = "verenigingen.services.communication.email_service.get_email_service"
CANCEL_SCHEDULE = "cancel_dues_schedule_if_end_of_period_cancelled"


class TestMembershipExpiryLockErrors4783(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.own = self._create_due_memberships_4783()
        self._show_jobs_only_own_memberships_4783()
        # The jobs' own order decides which one is reached first.
        self.first, self.second, self.third = frappe.get_all(
            "Membership", filters={"docstatus": 1}, pluck="name"
        )

    def _create_due_memberships_4783(self):
        """Three past their renewal date, with a dues schedule and an End-of-Period cancellation, so an
        expiry writes the schedule first, then the Membership, then the Member. It locks the member's
        memberships before that (#4864)."""
        membership_type = self.create_test_membership_type(membership_type_name="Expiry 4783")
        names = []
        for _i in range(3):
            membership = self.create_test_membership(
                member=self.create_test_member().name, membership_type=membership_type.name
            )
            frappe.db.set_value(
                "Membership",
                membership.name,
                {
                    "renewal_date": add_days(today(), -2),
                    "cancellation_date": add_days(today(), -5),
                    "cancellation_type": "End of Period",
                },
                update_modified=False,
            )
            names.append(membership.name)
            self._delete_error_logs_4783(membership.name)  # names are reused, rows of an older run stay
            self.addCleanup(self._delete_error_logs_4783, membership.name)
        frappe.db.commit()
        return names

    def _show_jobs_only_own_memberships_4783(self):
        real = frappe.get_all

        def get_all(doctype, *args, **kwargs):
            if doctype == "Membership" and "docstatus" in (kwargs.get("filters") or {}):
                kwargs["filters"] = {**kwargs["filters"], "name": ["in", self.own]}
            return real(doctype, *args, **kwargs)

        # Mock justified: call-through that only narrows the query; the jobs commit what they expire.
        patcher = mock.patch.object(frappe, "get_all", get_all)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _delete_error_logs_4783(name):
        # Error Log is MyISAM: a rollback does not remove these rows.
        for field in ("method", "error"):
            frappe.db.delete("Error Log", {field: ["like", f"%{name}%"]})

    def _cleanup_job_run_4783(self, job, last_execution, old_logs):
        frappe.db.rollback()
        frappe.db.delete("Scheduled Job Log", {"scheduled_job_type": job, "name": ["not in", old_logs]})
        frappe.db.set_value(
            "Scheduled Job Type", job, "last_execution", last_execution, update_modified=False
        )
        frappe.db.commit()

    def _run_as_scheduler_4783(self):
        """Run through Scheduled Job Type.execute(), with its real commit and rollback."""
        job, last_execution = frappe.db.get_value(
            "Scheduled Job Type", {"method": EXPIRY_JOB}, ["name", "last_execution"]
        )
        old_logs = frappe.get_all("Scheduled Job Log", {"scheduled_job_type": job}, pluck="name") or [""]
        self.addCleanup(self._cleanup_job_run_4783, job, last_execution, old_logs)
        frappe.get_doc("Scheduled Job Type", job).execute()
        logs = frappe.get_all(
            "Scheduled Job Log",
            {"scheduled_job_type": job, "name": ["not in", old_logs]},
            ["status", "details"],
        )
        self.assertEqual(len(logs), 1)
        return logs[0]

    def _persisted_4783(self):
        """(membership status, schedule status) per membership, in job order, after dropping what was not
        committed."""
        frappe.db.rollback()
        return [
            (
                frappe.db.get_value("Membership", name, "status"),
                frappe.db.get_value("Membership Dues Schedule", {"membership": name}, "status"),
            )
            for name in (self.first, self.second, self.third)
        ]

    def _error_logs_4783(self, name):
        rows = frappe.db.get_all("Error Log", fields=["method", "error"])
        return [row for row in rows if name in f"{row.method} {row.error}"]

    def _lock_fault_4783(self, name, code, **kwargs):
        """The lock error hits the UPDATE of one Membership: its schedule is already cancelled by then."""
        return driver_fault(
            code,
            predicate=lambda text, args: text.lstrip().startswith("UPDATE `tabMembership`")
            and name in str(args),
            rollback_sql="ROLLBACK",
            **kwargs,
        )

    def _around_schedule_cancel_4783(self, before=None, after=None):
        """Call ``before``/``after`` with the membership's name around the first step of its expiry."""
        real = getattr(membership_module, CANCEL_SCHEDULE)

        def wrapper(membership):
            if before:
                before(membership.name)
            real(membership)
            if after:
                after(membership.name)

        # Mock justified: call-through, the real step runs.
        return mock.patch.object(membership_module, CANCEL_SCHEDULE, wrapper)

    def _after_memberships_locked_4783(self, then):
        """Call ``then`` with the membership's name once the job holds that member's memberships."""
        real = membership_module._get_other_live_memberships

        def wrapper(member, membership_name):
            others = real(member, membership_name)
            then(membership_name)
            return others

        # Mock justified: call-through, the real locking read runs.
        return mock.patch.object(membership_module, "_get_other_live_memberships", wrapper)

    def _fail_after_saving_4783(self, name, error):
        real = Membership.save

        def save(membership, *args, **kwargs):
            real(membership, *args, **kwargs)
            if membership.name == name:
                raise error

        # Mock justified: fault injection after the real write.
        return mock.patch.object(Membership, "save", save)

    def _second_session_4783(self, site, schedule, holding, job_has_membership, out):
        """Hold the second schedule's row, then ask for its Membership row, which the job holds.

        That is the job's own order: the member's memberships first, then the schedules (#4864)."""
        try:
            frappe.init(site=site)
            frappe.connect()
            # InnoDB sacrifices the transaction that changed least; make sure that is the job.
            frappe.db.sql(
                """INSERT INTO `tabSingles` (doctype, field, value)
                SELECT '_Rival 4783', seq, '' FROM seq_1_to_5000"""
            )
            frappe.db.sql(
                "SELECT name FROM `tabMembership Dues Schedule` WHERE name = %s FOR UPDATE", schedule
            )
            holding.set()
            out.append(job_has_membership.wait(60))
            frappe.db.sql("SELECT name FROM `tabMembership` WHERE name = %s FOR UPDATE", self.second)
            out.append("got both rows")
        except Exception as exc:  # reported to the asserting thread
            out.append(f"{type(exc).__name__}: {exc}")
        finally:
            holding.set()
            frappe.db.sql("ROLLBACK")
            frappe.destroy()

    def _allow_stale_snapshots_4783(self):
        """As on MariaDB 10.6/10.11: a locking read of a row changed since the snapshot does not fail."""
        rows = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
        if rows:
            frappe.db.sql("SET SESSION innodb_snapshot_isolation = 0")
            self.addCleanup(frappe.db.sql, f"SET SESSION innodb_snapshot_isolation = {rows[0][1]}")

    def _renew_in_other_session_4783(self, name, renewal_date):
        """Commit a new renewal date on a second connection, without touching ``modified``, as
        extend_membership_renewal_on_submit does."""
        out = []

        def renew(site):
            try:
                frappe.init(site=site)
                frappe.connect()
                frappe.db.set_value(
                    "Membership", name, "renewal_date", renewal_date, update_modified=False
                )
                frappe.db.sql("COMMIT")
                out.append("renewed")
            except Exception as exc:  # reported to the asserting thread
                out.append(f"{type(exc).__name__}: {exc}")
            finally:
                frappe.destroy()

        thread = threading.Thread(target=renew, args=(frappe.local.site,))
        thread.start()
        thread.join(60)
        self.assertEqual(out, ["renewed"])

    def _when_job_has_read_4783(self, actions):
        """Call ``actions[name]`` once, right after the job has loaded that membership."""
        real = frappe.get_doc

        def get_doc(*args, **kwargs):
            doc = real(*args, **kwargs)
            if args[:1] == ("Membership",) and args[-1] in actions:
                actions.pop(args[-1])()
            return doc

        # Mock justified: call-through, it only times the other session.
        return mock.patch.object(frappe, "get_doc", get_doc)

    def _assert_second_keeps_its_renewal_4783(self, job):
        """The first membership fails; meanwhile another session renews the second one."""
        self._allow_stale_snapshots_4783()
        renewed_until = getdate(add_days(today(), 300))
        renew = {self.first: lambda: self._renew_in_other_session_4783(self.second, renewed_until)}
        with self._fail_after_saving_4783(self.first, frappe.ValidationError("after the write 4783")):
            with self._when_job_has_read_4783(renew):
                job()

        self.assertEqual(renew, {}, "the other session never ran")
        self.assertEqual(
            self._persisted_4783(), [("Active", "Active"), ("Active", "Active"), ("Expired", "Cancelled")]
        )
        self.assertEqual(frappe.db.get_value("Membership", self.second, "renewal_date"), renewed_until)

    # ------------------------------------------------------------------ process_expired_memberships

    def test_real_deadlock_fails_the_run_and_costs_one_membership(self):
        holding, job_has_membership, out = threading.Event(), threading.Event(), []
        schedule = frappe.db.get_value("Membership Dues Schedule", {"membership": self.second})
        rival = threading.Thread(
            target=self._second_session_4783,
            args=(frappe.local.site, schedule, holding, job_has_membership, out),
        )
        rival.start()
        self.assertTrue(holding.wait(60))
        with self._after_memberships_locked_4783(
            lambda name: job_has_membership.set() if name == self.second else None
        ):
            log = self._run_as_scheduler_4783()
        rival.join(60)

        self.assertEqual(out, [True, "got both rows"], "the job must have been the deadlock victim")
        self.assertEqual(log.status, "Failed")
        self.assertIn("QueryDeadlockError", log.details)
        self.assertEqual(
            self._persisted_4783(), [("Expired", "Cancelled"), ("Active", "Active"), ("Expired", "Cancelled")]
        )

    def test_run_without_errors_is_complete(self):
        log = self._run_as_scheduler_4783()

        self.assertEqual(log.status, "Complete")
        self.assertEqual(self._persisted_4783(), [("Expired", "Cancelled")] * 3)

    def test_membership_that_is_locked_on_every_run_does_not_block_the_others(self):
        with self._lock_fault_4783(self.first, 1213, persistent=True) as fired:
            for run in (1, 2, 3):
                self.assertEqual(self._run_as_scheduler_4783().status, "Failed")
                self.assertEqual(len(fired), run)
                self.assertEqual(
                    self._persisted_4783(),
                    [("Active", "Active"), ("Expired", "Cancelled"), ("Expired", "Cancelled")],
                )

        self.assertEqual(self._run_as_scheduler_4783().status, "Complete")
        self.assertEqual(self._persisted_4783(), [("Expired", "Cancelled")] * 3)

    def test_lock_wait_timeout_undoes_its_membership_and_names_it(self):
        """1205 undoes only the statement: without a rollback the cancelled schedule would be committed."""
        with self._lock_fault_4783(self.second, 1205) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                scheduler.process_expired_memberships()

        self.assertTrue(fired, "the injected lock error never fired")
        self.assertEqual(
            self._persisted_4783(), [("Expired", "Cancelled"), ("Active", "Active"), ("Expired", "Cancelled")]
        )
        self.assertEqual(len(self._error_logs_4783(self.second)), 1)

    def test_first_of_two_lock_errors_is_the_one_raised(self):
        with self._lock_fault_4783(self.first, 1205), self._lock_fault_4783(self.second, 1213):
            with self.assertRaises(frappe.QueryTimeoutError):
                scheduler.process_expired_memberships()

        self.assertEqual(
            self._persisted_4783(), [("Active", "Active"), ("Active", "Active"), ("Expired", "Cancelled")]
        )

    def test_job_timeout_leaves_at_once_and_keeps_what_was_committed(self):
        with self._fail_after_saving_4783(self.second, JobTimeoutException("300s")):
            with self.assertRaises(JobTimeoutException):
                scheduler.process_expired_memberships()

        self.assertEqual(
            self._persisted_4783(), [("Expired", "Cancelled"), ("Active", "Active"), ("Active", "Active")]
        )
        self.assertEqual(self._error_logs_4783(self.second), [])

    def test_membership_failing_halfway_is_undone_and_the_others_expire(self):
        # A dangling Customer link: the Member save, the last step of the expiry, is refused.
        member = frappe.db.get_value("Membership", self.second, "member")
        frappe.db.set_value("Member", member, "customer", "CUST-MISSING-4783", update_modified=False)

        count = scheduler.process_expired_memberships()

        self.assertEqual(count, 2)
        self.assertEqual(
            self._persisted_4783(), [("Expired", "Cancelled"), ("Active", "Active"), ("Expired", "Cancelled")]
        )
        logs = self._error_logs_4783(self.second)
        self.assertEqual(len(logs), 1)
        self.assertIn("CUST-MISSING-4783", logs[0].error)
        self.assertIn("update_member_status", logs[0].error)

    def test_membership_renewed_during_the_run_stays_active(self):
        """A commit ends the snapshot the list was read in, so the next membership may have changed."""

        def renew_second(name):
            if name == self.first:
                frappe.db.set_value("Membership", self.second, "renewal_date", add_days(today(), 300))

        with self._around_schedule_cancel_4783(before=renew_second):
            count = scheduler.process_expired_memberships()

        self.assertEqual(count, 2)
        self.assertEqual(
            self._persisted_4783(), [("Expired", "Cancelled"), ("Active", "Active"), ("Expired", "Cancelled")]
        )

    def test_membership_renewed_by_another_session_after_a_failure_stays_active(self):
        self._assert_second_keeps_its_renewal_4783(scheduler.process_expired_memberships)

    def test_membership_renewed_by_another_session_after_a_skipped_one_stays_active(self):
        self._allow_stale_snapshots_4783()
        renewed_until = getdate(add_days(today(), 300))
        renewals = {
            self.first: lambda: self._renew_in_other_session_4783(self.second, renewed_until),
            self.second: lambda: self._renew_in_other_session_4783(self.third, renewed_until),
        }
        with self._when_job_has_read_4783(renewals):
            scheduler.process_expired_memberships()

        self.assertEqual(renewals, {}, "the other session never ran")
        self.assertEqual(
            self._persisted_4783(), [("Expired", "Cancelled"), ("Active", "Active"), ("Active", "Active")]
        )
        self.assertEqual(frappe.db.get_value("Membership", self.third, "renewal_date"), renewed_until)

    def test_expiry_job_leaves_memberships_cancelled_during_the_run_alone(self):
        def cancel_the_others(name):
            if name == self.first:
                frappe.db.set_value("Membership", self.second, "status", "Cancelled")
                frappe.db.set_value("Membership", self.third, "docstatus", 2)

        with self._around_schedule_cancel_4783(before=cancel_the_others):
            count = scheduler.process_expired_memberships()

        self.assertEqual(count, 1)
        self.assertEqual(
            self._persisted_4783(), [("Expired", "Cancelled"), ("Cancelled", "Active"), ("Active", "Active")]
        )
        # Without the docstatus check the third is refused by save() and logged as a failure.
        self.assertEqual(self._error_logs_4783(self.third), [])

    def test_advisory_lock_is_held_across_commit_and_rollback_and_then_released(self):
        holder, lock = [], database_lock_name(EXPIRY_LOCK)

        def record_holder(_name):
            holder.append(frappe.db.sql("SELECT IS_USED_LOCK(%s) = CONNECTION_ID()", lock)[0][0])

        # first: committed; second: rolled back; third: after both.
        with self._lock_fault_4783(self.second, 1213), self._around_schedule_cancel_4783(before=record_holder):
            with self.assertRaises(frappe.QueryDeadlockError):
                scheduler.process_expired_memberships()

        self.assertEqual(holder, [1, 1, 1])
        self.assertIsNone(frappe.db.sql("SELECT IS_USED_LOCK(%s)", lock)[0][0])

    # ------------------------------------------------------------------ process_membership_statuses

    def test_status_job_raises_a_lock_error_after_the_others_are_done(self):
        # 1205 first: only while others follow can a missing rollback commit the half-done membership.
        for code, error in ((1205, frappe.QueryTimeoutError), (1213, frappe.QueryDeadlockError)):
            with self.subTest(code=code):
                with self._lock_fault_4783(self.first, code) as fired:
                    with self.assertRaises(error):
                        membership_module.process_membership_statuses()
                self.assertTrue(fired, "the injected lock error never fired")
                self.assertEqual(
                    self._persisted_4783(),
                    [("Active", "Active"), ("Expired", "Cancelled"), ("Expired", "Cancelled")],
                )

    def test_status_job_timeout_leaves_at_once_and_keeps_what_was_committed(self):
        with self._fail_after_saving_4783(self.second, JobTimeoutException("300s")):
            with self.assertRaises(JobTimeoutException):
                membership_module.process_membership_statuses()

        self.assertEqual(
            self._persisted_4783(), [("Expired", "Cancelled"), ("Active", "Active"), ("Active", "Active")]
        )
        self.assertEqual(self._error_logs_4783(self.second), [])

    def test_status_job_undoes_only_the_membership_that_fails_halfway(self):
        with self._fail_after_saving_4783(self.second, frappe.ValidationError("after the write 4783")):
            membership_module.process_membership_statuses()

        self.assertEqual(
            self._persisted_4783(), [("Expired", "Cancelled"), ("Active", "Active"), ("Expired", "Cancelled")]
        )

    def test_status_job_keeps_a_renewal_by_another_session_after_a_failure(self):
        self._assert_second_keeps_its_renewal_4783(membership_module.process_membership_statuses)

    def test_status_job_leaves_a_membership_cancelled_during_the_run_alone(self):
        def cancel_second(name):
            if name == self.first:
                frappe.db.set_value("Membership", self.second, "status", "Cancelled")

        with self._around_schedule_cancel_4783(before=cancel_second):
            membership_module.process_membership_statuses()

        self.assertEqual(
            self._persisted_4783(),
            [("Expired", "Cancelled"), ("Cancelled", "Active"), ("Expired", "Cancelled")],
        )

    # ------------------------------------------------------------------ send_renewal_reminders

    def test_job_timeout_leaves_the_reminder_job(self):
        template = "membership_renewal_reminder"
        if not frappe.db.exists("Email Template", template):
            frappe.get_doc(
                {"doctype": "Email Template", "name": template, "subject": "s", "response": "r"}
            ).insert()
        for name in self.own:
            frappe.db.set_value("Membership", name, "renewal_date", add_days(today(), 30))

        with mock.patch(EMAIL_FACTORY, side_effect=JobTimeoutException("300s")) as factory:
            with self.assertRaises(JobTimeoutException):
                scheduler.send_renewal_reminders()

        self.assertEqual(factory.call_count, 1)
