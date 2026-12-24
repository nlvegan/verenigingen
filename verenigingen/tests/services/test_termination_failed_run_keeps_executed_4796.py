"""A failed attempt never sets a termination request that is Executed back to Approved (#4796).

Executed means that the work is in the database: the request is saved after all steps, so whatever undoes
the steps undoes the status as well. Setting it back left `execution_date` filled, and then executing again
says "executed successfully" and does nothing.

The commits and the rollbacks here are real. The races run on two connections, with
`innodb_snapshot_isolation` OFF (CI) and ON (the default from MariaDB 11.6), see test_member_check_then_insert_4630.
"""

import json
import threading
from unittest import mock

import frappe
from frappe.utils import add_years, today
from frappe.utils.background_jobs import execute_job

from verenigingen.services.termination import TerminationExecutionService
from verenigingen.services.termination.termination_operations import UpdateMemberStatusOperation
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.membership.test_member_check_then_insert_4630 import WAIT, _Session4630
from verenigingen.tests.support.wsgi_http_session import CommittedLoginUsersMixin, api_path, run_wsgi_cases
from verenigingen.utils.status_transition_guard import mark_doc_in_status_flow
from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request import (
    MembershipTerminationRequest,
)

REQUEST = "Membership Termination Request"
LIST_METHOD = (
    "verenigingen.verenigingen.doctype.membership_termination_request."
    "membership_termination_request.execute_termination_request"
)


class TestTerminationFailedRunKeepsExecuted4796(CommittedLoginUsersMixin, EnhancedTestCase):
    def _create_committed_request_4796(self, **member_values):
        """Committed: other connections and the rollbacks below must find these rows. All are tracked."""
        member = self.create_test_member(first_name="Late4796", last_name="Failure", status="Active", **member_values)
        self.member = member.name
        self.membership = self.create_test_membership(member_name=member.name).name
        self.schedule = self.create_test_dues_schedule(member=member.name).name
        request = frappe.get_doc(
            {
                "doctype": REQUEST,
                "member": member.name,
                "termination_type": "Administrative",
                "termination_reason": "Late failure 4796",
                "termination_date": today(),
                "status": "Approved",
            }
        )
        request.flags.skip_termination_validation = True
        mark_doc_in_status_flow(request, "termination_approval")
        request.insert()
        self.track_doc(REQUEST, request.name)
        self.request = request.name
        frappe.db.commit()

    # -- what the database holds ----------------------------------------------------------

    def _state(self):
        frappe.db.rollback()  # a fresh snapshot, and only what was committed
        return frappe.db.get_value(REQUEST, self.request, ["status", "execution_date", "executed_by"], as_dict=True)

    def _count(self, action):
        return frappe.db.count(
            "Termination Audit Entry", {"parent": self.request, "parenttype": REQUEST, "action": action}
        )

    def _assert_executed_once(self):
        state = self._state()
        self.assertEqual(state.status, "Executed")
        self.assertTrue(state.execution_date)
        self.assertTrue(state.executed_by)
        self.assertEqual(self._count("Termination Executed"), 1)
        self.assertEqual(frappe.db.get_value("Member", self.member, "status"), "Quit")
        return state

    # -- (a) something commits, then an error follows --------------------------------------

    def _fail_after_the_request_is_saved(self, error):
        real = MembershipTerminationRequest.run_post_save_methods

        def commit_then_fail(doc):
            real(doc)
            if doc.status == "Executed" and not failed:
                failed.append(doc.name)
                frappe.db.sql("COMMIT")  # takes the savepoint with it
                raise error

        failed = []
        # Mock justified: injects the commit and the error; the real method runs.
        with mock.patch.object(MembershipTerminationRequest, "run_post_save_methods", commit_then_fail):
            with self.assertRaises((frappe.ValidationError, frappe.QueryTimeoutError)):
                TerminationExecutionService().execute(frappe.get_doc(REQUEST, self.request))
        self.assertTrue(failed, "precondition: the error came after the save")

    def test_a_request_whose_work_was_committed_stays_executed(self):
        errors = {"ordinary": frappe.ValidationError("late 4796"), "lock": frappe.QueryTimeoutError("late 4796")}
        for kind, error in errors.items():
            for caller, end in (("commits", frappe.db.commit), ("rolls back", frappe.db.rollback)):
                with self.subTest(error=kind, caller=caller):
                    self._create_committed_request_4796()

                    self._fail_after_the_request_is_saved(error)
                    end()

                    before = self._assert_executed_once()
                    self.assertEqual(self._count("Execution Failed"), 1, "the error is still on record")
                    with self.assertRaises(frappe.ValidationError):
                        frappe.get_doc(REQUEST, self.request).execute_termination()
                    self.assertEqual(self._state(), before)

    def test_executing_again_finishes_a_run_that_was_committed_halfway(self):
        """Every step but the last is committed, then the last one is refused (member below the minimum age)."""
        real = UpdateMemberStatusOperation.execute

        def commit_first(operation, results):
            frappe.db.sql("COMMIT")
            return real(operation, results)

        for caller, end in (("commits", frappe.db.commit), ("rolls back", frappe.db.rollback)):
            with self.subTest(caller=caller):
                self.expectErrorLog("Member Termination Security", "Secure Operation Failed")
                self._create_committed_request_4796()
                self._create_committed_birth_date_4796(add_years(today(), -3))

                # Mock justified: injects the commit; the real step runs.
                with mock.patch.object(UpdateMemberStatusOperation, "execute", commit_first):
                    with self.assertRaises(frappe.ValidationError):
                        TerminationExecutionService().execute(frappe.get_doc(REQUEST, self.request))
                end()

                self.assertEqual(self._state(), {"status": "Approved", "execution_date": None, "executed_by": None})
                self.assertEqual(self._count("Termination Executed"), 0)
                self.assertEqual(self._count("Execution Failed"), 1)
                halfway = self._committed_steps_4796()
                self.assertEqual([row.status for row in halfway], ["Cancelled", "Cancelled"], "precondition")

                self._create_committed_birth_date_4796(add_years(today(), -30))
                self._create_committed_outcome_4796(frappe.get_doc(REQUEST, self.request).execute_termination)

                self._assert_executed_once()
                self.assertEqual(self._committed_steps_4796(), halfway, "a finished step was done twice")

    def _create_committed_outcome_4796(self, execute):
        """Run `execute` for a caller that commits whatever it left, also after an error."""
        try:
            execute()
        finally:
            frappe.db.commit()

    def _create_committed_birth_date_4796(self, birth_date):
        frappe.db.set_value("Member", self.member, "birth_date", birth_date)
        frappe.db.commit()

    def _committed_steps_4796(self):
        return [
            frappe.db.get_value(doctype, name, ["status", "modified"], as_dict=True)
            for doctype, name in (("Membership", self.membership), ("Membership Dues Schedule", self.schedule))
        ]

    # -- requests from before this fix: Approved with an execution date ----------------------

    def _create_committed_stuck_request_4796(self):
        self._create_committed_request_4796()
        values = {"execution_date": "2026-03-04 05:06:07", "executed_by": "Administrator"}
        frappe.db.set_value(REQUEST, self.request, values)
        frappe.db.commit()
        return self._state()

    def _assert_refused_and_untouched(self, stuck, message):
        for part in ("2026", "05:06:07", "Approved", "Check the member"):
            self.assertIn(part, message)
        self.assertNotIn("executed successfully", message)
        self.assertEqual(self._state(), stuck)
        self.assertEqual(frappe.db.get_value("Member", self.member, "status"), "Active")
        self.assertEqual(self._count("Execution Failed"), 1)

    def test_the_buttons_refuse_a_stuck_request(self):
        admin = self._create_login_users(admin="Verenigingen Administrator")["admin"]
        for route in ("form", "list"):
            with self.subTest(route):
                stuck = self._create_committed_stuck_request_4796()
                form = {"method": "execute_termination", "docs": frappe.get_doc(REQUEST, self.request).as_json()}
                case = {
                    "name": route,
                    "endpoint": api_path("run_doc_method" if route == "form" else LIST_METHOD),
                    "login": {"usr": admin, "pwd": self.password},
                    "csrf": False,
                    "json": form if route == "form" else {"request_name": self.request},
                }
                response = run_wsgi_cases(case)[route]
                self.assertEqual(response["status"], 417, response["body"])
                self._assert_refused_and_untouched(stuck, json.loads(response["body"])["_server_messages"])

    def test_a_job_and_a_caller_that_commits_refuse_a_stuck_request(self):
        def run_job():
            self.expectErrorLog(LIST_METHOD)  # Frappe logs a failed job under its method
            kwargs = {"request_name": self.request}
            execute_job(frappe.local.site, LIST_METHOD, None, "Execute 4796", kwargs, is_async=False)

        def execute_like_the_sync():
            request = frappe.get_doc(REQUEST, self.request)
            self._create_committed_outcome_4796(lambda: TerminationExecutionService().execute(request))

        for execute in (run_job, execute_like_the_sync):
            with self.subTest(execute.__name__):
                stuck = self._create_committed_stuck_request_4796()
                with self.assertRaises(frappe.ValidationError) as refused:
                    execute()
                self._assert_refused_and_untouched(stuck, str(refused.exception))

    # -- (b) another session executes the request -------------------------------------------

    def _session_4796(self, body, mode):
        return _Session4630(frappe.local.site, body, mode)

    def _run_4796(self, session):
        session.start()
        session.join(WAIT)
        self.assertFalse(session.is_alive(), "a session hangs")

    def _isolation_modes_4796(self):
        known = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
        return ["OFF", "ON"] if known else [None]

    def _execute_4796(self, _session):
        return TerminationExecutionService().execute(frappe.get_doc(REQUEST, self.request))

    def _execute_and_commit_the_failure_4796(self, _session, before_execute=lambda: None):
        """The caller that commits: _Session4630 commits when the body returns."""
        request = frappe.get_doc(REQUEST, self.request)  # fixes the snapshot
        before_execute()
        try:
            return TerminationExecutionService().execute(request)
        except (frappe.QueryDeadlockError, frappe.ValidationError) as error:
            return error

    def _assert_other_session_executed(self, other):
        self.assertIsNone(other.error, repr(other.error))
        self.assertIs(other.result, True)
        state = self._assert_executed_once()
        self.assertEqual(frappe.db.count("Member", {"name": self.member, "status": "Quit"}), 1)
        return state

    def test_an_attempt_with_an_older_snapshot_leaves_the_others_execution(self):
        for mode in self._isolation_modes_4796():
            with self.subTest(innodb_snapshot_isolation=mode):
                self._create_committed_request_4796()
                other = self._session_4796(self._execute_4796, mode)
                late = self._session_4796(
                    lambda session, other=other: self._execute_and_commit_the_failure_4796(
                        session, lambda: self._run_4796(other)
                    ),
                    mode,
                )
                self._run_4796(late)

                self.assertIsNone(late.error, repr(late.error))
                if mode == "ON":
                    self.assertIsInstance(late.result, frappe.QueryDeadlockError, "precondition: a 1020")
                else:
                    self.assertIs(late.result, True, "told that it was executed already")
                self._assert_other_session_executed(other)

    def test_a_deadlock_victim_leaves_the_execution_that_overtook_it(self):
        """The victim did all the steps and dies while saving the request. The server takes back its
        transaction and its locks, and before it has recovered another session executes the request."""
        for mode in self._isolation_modes_4796():
            with self.subTest(innodb_snapshot_isolation=mode):
                self._create_committed_request_4796()
                other = self._session_4796(self._execute_4796, mode)
                victim = self._session_4796(self._execute_and_commit_the_failure_4796, mode)
                real = TerminationExecutionService._rollback_savepoint

                def overtaken(service, savepoint, victim=victim, other=other, real=real):
                    if threading.current_thread() is victim:
                        self._run_4796(other)
                    real(service, savepoint)

                # Mock justified: only places the other session's run in time; the real method runs.
                with (
                    mock.patch.object(TerminationExecutionService, "_rollback_savepoint", overtaken),
                    driver_fault(1213, match=f"UPDATE `tab{REQUEST}`", rollback_sql="ROLLBACK") as fired,
                ):
                    self._run_4796(victim)

                self.assertTrue(fired, "the deadlock never fired")
                self.assertIsInstance(victim.result, frappe.QueryDeadlockError, repr(victim.error))
                self._assert_other_session_executed(other)
                self.assertEqual(self._count("Execution Failed"), 1)
