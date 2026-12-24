# Copyright (c) 2026, Verenigingen
"""One Payment Plan that fails must not stop the daily overdue job for the others (#4688)."""

from unittest import mock

import frappe
import MySQLdb
from frappe.utils import add_days, today
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import db_fault_below, driver_fault
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.doctype.payment_plan import payment_plan as payment_plan_module
from verenigingen.verenigingen_payments.doctype.payment_plan.payment_plan import (
    PaymentPlan,
    process_overdue_installments,
)

MISSING_SCHEDULE = "MDS-DOES-NOT-EXIST-4688"


class TestPaymentPlanOverdueIsolation(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        member = frappe.new_doc("Member")
        member.first_name = "Overdue"
        member.last_name = "Isolation"
        member.email = f"overdue-{frappe.generate_hash(length=8)}@example.com"
        member.member_since = today()
        member.save()
        self.track_doc("Member", member.name)
        self.member_name = member.name

        # No mail in these tests; the recorder shows which (plan, installment) would be notified.
        self.notified = []
        self.mail_recorder = mock.patch.object(
            PaymentPlan,
            "send_overdue_notification",
            autospec=True,
            side_effect=lambda plan, number: self.notified.append((plan.name, number)),
        )
        self.mail_recorder.start()
        self.addCleanup(self.mail_recorder.stop)

        # Plans another test left on the site are processed first, so later counts are about ours.
        process_overdue_installments()
        self.notified.clear()

        own = [self._new_plan_two_overdue(), self._new_plan_two_overdue()]
        # The plan to break must be the one the job reaches first, whatever its default order is.
        self.first, self.second = frappe.get_all(
            "Payment Plan", filters={"name": ["in", own]}, pluck="name"
        )

    def _new_plan_two_overdue(self):
        """Three monthly installments, due about 40 and 10 days ago and in 20 days."""
        plan = frappe.new_doc("Payment Plan")
        plan.member = self.member_name
        plan.plan_type = "Equal Installments"
        plan.total_amount = 120.0
        plan.number_of_installments = 3
        plan.frequency = "Monthly"
        plan.start_date = add_days(today(), -40)
        plan.status = "Active"
        plan.reason = "#4688"
        plan.payment_method = "Bank Transfer"
        plan.save()
        self.track_doc("Payment Plan", plan.name)
        self._delete_error_logs(plan.name)  # plan names are reused, so an older run's rows can name this plan
        self.addCleanup(self._delete_error_logs, plan.name)
        return plan.name

    @staticmethod
    def _delete_error_logs(plan_name):
        # Error Log is MyISAM: a rollback does not remove these rows.
        frappe.db.delete("Error Log", {"method": ["like", f"%{plan_name}%"]})

    def _assert_result(self, result, updated, failed):
        self.assertEqual(result["updated"], updated)
        # A broken plan left behind by another test is not this test's business.
        self.assertEqual([name for name in result["failed"] if name in (self.first, self.second)], failed)

    def _statuses(self, plan_name):
        return frappe.db.get_all(
            "Payment Plan Installment",
            filters={"parent": plan_name},
            order_by="installment_number asc",
            pluck="status",
        )

    def _error_logs(self, plan_name):
        return frappe.db.get_all(
            "Error Log", filters={"method": ["like", f"%{plan_name}%"]}, fields=["method", "error"]
        )

    def _break_first_plan(self):
        """A plan whose dues schedule was deleted: every save raises LinkValidationError."""
        frappe.db.set_value(
            "Payment Plan", self.first, "membership_dues_schedule", MISSING_SCHEDULE, update_modified=False
        )

    def test_all_valid_plans_are_processed(self):
        result = process_overdue_installments()

        self._assert_result(result, updated=4, failed=[])
        for plan_name in (self.first, self.second):
            self.assertEqual(self._statuses(plan_name), ["Overdue", "Overdue", "Pending"])
            self.assertEqual(self._error_logs(plan_name), [])
        self.assertEqual(
            self.notified, [(self.first, 1), (self.first, 2), (self.second, 1), (self.second, 2)]
        )

    def test_failing_plan_does_not_stop_the_next_one(self):
        self._break_first_plan()

        result = process_overdue_installments()

        self.assertEqual(self._statuses(self.second), ["Overdue", "Overdue", "Pending"])
        self.assertEqual(self._statuses(self.first), ["Pending", "Pending", "Pending"])
        self._assert_result(result, updated=2, failed=[self.first])
        logs = self._error_logs(self.first)
        self.assertEqual(len(logs), 1)
        self.assertIn(MISSING_SCHEDULE, logs[0].error)

    def test_plan_that_cannot_be_loaded_does_not_stop_the_next_one(self):
        with driver_fault(
            1064,
            frames={"load_from_db"},
            match=self.first,
            error_class=MySQLdb.ProgrammingError,
            message="cannot load #4688",
        ) as fired:
            result = process_overdue_installments()

        self.assertTrue(fired, "the injected load error never fired")
        self.assertEqual(self._statuses(self.second), ["Overdue", "Overdue", "Pending"])
        self._assert_result(result, updated=2, failed=[self.first])

    def test_plan_failing_halfway_is_undone_and_not_notified(self):
        """No mail for a mark that is rolled back with its plan. When the whole run is rolled back while
        notifying, the mails already queued also lose their Redis cooldown; that relies on #4644."""
        real_save = PaymentPlan.save
        saves_of_first = []

        def second_save_fails(plan, *args, **kwargs):
            if plan.name == self.first:
                saves_of_first.append(plan.name)
                if len(saves_of_first) == 2:
                    raise frappe.ValidationError("second save fails #4688")
            return real_save(plan, *args, **kwargs)

        with mock.patch.object(PaymentPlan, "save", autospec=True, side_effect=second_save_fails):
            result = process_overdue_installments()

        self.assertEqual(len(saves_of_first), 2, "the first save must have gone through")
        self.assertEqual(self._statuses(self.first), ["Pending", "Pending", "Pending"])
        self._assert_result(result, updated=2, failed=[self.first])
        self.assertEqual(self.notified, [(self.second, 1), (self.second, 2)])

    def test_lock_errors_propagate_before_anyone_is_notified(self):
        """The scheduler rolls everything back, the first plan included: nobody may have been mailed."""
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code=code):
                with db_fault_below({"process_overdue_installments"}, code, match=self.second) as fired:
                    with self.assertRaises(error):
                        process_overdue_installments()
                self.assertTrue(fired, "the injected lock error never fired")
                self.assertEqual(self._error_logs(self.second), [])
                self.assertEqual(self.notified, [])

    def test_job_timeout_while_marking_ends_the_run(self):
        """RQ raises its timeout once: treating it as one plan's failure would run past the limit."""
        with mock.patch.object(PaymentPlan, "save", side_effect=JobTimeoutException("300s")) as save:
            with self.assertRaises(JobTimeoutException):
                process_overdue_installments()

        self.assertEqual(save.call_count, 1)
        self.assertEqual(self._error_logs(self.first), [])
        self.assertEqual(self.notified, [])

    def test_job_timeout_while_notifying_ends_the_run(self):
        self.mail_recorder.stop()
        with mock.patch.object(
            payment_plan_module, "get_mollie_config", side_effect=JobTimeoutException("300s")
        ) as config:
            with self.assertRaises(JobTimeoutException):
                process_overdue_installments()

        self.assertEqual(config.call_count, 1)

    def test_failing_plan_query_is_not_reported_as_nothing_overdue(self):
        with driver_fault(
            1064,
            frames={"process_overdue_installments"},
            match="`tabPayment Plan`",
            error_class=MySQLdb.ProgrammingError,
            message="plan query fails #4688",
        ) as fired:
            with self.assertRaises(MySQLdb.ProgrammingError):
                process_overdue_installments()
        self.assertTrue(fired, "the injected query error never fired")

    def test_marking_a_single_installment_notifies_the_member(self):
        frappe.get_doc("Payment Plan", self.first).mark_installment_overdue(1)

        self.assertEqual(self._statuses(self.first), ["Overdue", "Pending", "Pending"])
        self.assertEqual(self.notified, [(self.first, 1)])
