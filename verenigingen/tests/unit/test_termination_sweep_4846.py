"""A termination that meets a database conflict is never half done and never reads as done (#4846).

One real termination of a member with everything open is run without a fault, which lists its writes
and locking reads. Then it is run again with a real driver error at each place in the app they come from:

* deadlock (1213): the server undoes the WHOLE transaction (a real ROLLBACK), so nothing of the
  termination may go on: the request can be executed again and the database holds what it held before.
* job timeout: must leave the termination too, with nothing half done.

About 530 statements come from about 45 places. Each place is tried once, in about half a minute per
error. All statements, and a lock wait (1205), were tried once by hand; that takes too long for CI.

The fixture is committed, so that the ROLLBACK does not take it away. Each run is rolled back.
"""

import sys
from unittest.mock import patch

import frappe
from frappe.email import sendmail
from frappe.utils import add_months, now, today
from rq.timeouts import JobTimeoutException

from verenigingen.services.member.account import user_role_profile_calculator as calc
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault, is_write_statement
from verenigingen.tests.unit.test_suspension_team_roles_4821 import TeamRoles4821Base
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.verenigingen_payments.core.resilience.job_timeout import is_job_timeout

NEVER_4846 = 10**6
SUCCESS_4846 = "executed successfully"
CALL_ROW_4846 = '"function": "execute_termination"'  # in the details of the audit row of the whole call
SEAT_ROW_4846 = '"operation": "board_seat_change"'  # in the details of the audit row of an ended seat
FAULTS_4846 = {
    "deadlock": {"code": 1213, "rollback_sql": "ROLLBACK"},
    "job timeout": {
        "code": 0,
        "error_class": JobTimeoutException,
        "message": "Task exceeded maximum timeout value",
    },
}


def _app_frames_4846():
    """The functions of the app that lead to the statement, innermost first."""
    frame, names = sys._getframe(1), []
    while frame:
        path = frame.f_code.co_filename
        if "/verenigingen/" in path and "/tests/" not in path:
            names.append(f"{path.rsplit('/', 1)[-1]}:{frame.f_lineno} {frame.f_code.co_name}")
        frame = frame.f_back
    return names


class TerminationSweep4846Base(TeamRoles4821Base):
    def setUp(self):
        # Mock justified: the live worker would run the jobs of the committed fixture during the sweep
        no_jobs = patch("rq.Queue.enqueue_call")
        no_jobs.start()
        self.addCleanup(no_jobs.stop)
        super().setUp()
        self.expectErrorLog("")  # any title: a refused step writes one on purpose
        ensure_outgoing_email_account(self)
        # Mock justified: undoes the harness stub, so that a mail is a write to the Email Queue. The stub
        # of EmailQueue.send stays, so nothing is sent.
        real_mail = patch("frappe.sendmail", sendmail)
        real_mail.start()
        self.addCleanup(real_mail.stop)
        mails = self._mails_4846()
        self._create_member_with_everything_open_4846()
        self.addCleanup(self._delete_new_mails_4846, mails)  # runs before the commit registered above

    def _mails_4846(self):
        return set(frappe.get_all("Email Queue", pluck="name"))

    def _delete_new_mails_4846(self, old):
        for name in self._mails_4846() - old:
            frappe.delete_doc("Email Queue", name, force=True)

    def _create_member_with_everything_open_4846(self):
        # An association-wide team gives its roles next to those of a board seat (#1969)
        team = frappe.get_doc("Team", self.team)
        team.is_association_wide = 1
        team.save()
        self.chapter = self._seat_4821(self._role_and_profile("Board")[1])
        frappe.db.set_value(
            "Member",
            self.member.name,
            {
                "payment_method": "SEPA Direct Debit",
                "iban": "NL91ABNA0417164300",
                "bank_account_name": "Holder",
            },
        )
        self.create_test_membership(member_name=self.member.name)
        self.mandate = self.create_test_sepa_mandate(member_name=self.member.name).name
        self.create_test_dues_schedule(member=self.member.name)
        self.member.reload()
        self._submitted_dues_invoice_4846(today())
        self._submitted_dues_invoice_4846(add_months(today(), 1))
        self.request = self._approved_request_4846()
        frappe.db.commit()
        self.addCleanup(frappe.db.commit)

    def _submitted_dues_invoice_4846(self, covered_from):
        """A termination cancels only what it can tell is an invoice for this member's dues (#4648)."""
        invoice = self.create_test_sales_invoice(self.member.customer)
        if invoice.docstatus == 0:
            invoice.submit()
        dues = {"member": self.member.name, "custom_coverage_start_date": covered_from}
        frappe.db.set_value("Sales Invoice", invoice.name, dues)

    def _approved_request_4846(self):
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": self.member.name,
                "termination_type": "Administrative",
                "termination_reason": "Sweep 4846",
                "termination_date": today(),
                "status": "Pending",
                "end_board_positions": 1,
                "cancel_sepa_mandates": 1,
                "cancel_outstanding_invoices": 1,
            }
        )
        request.insert()
        self.track_doc("Membership Termination Request", request.name)
        request.approve_request("approved", "ok")
        return request.name

    # ---- what the database holds ------------------------------------------------------------

    def _steps_4846(self):
        """{what a termination ends: the rows that say so}"""

        def rows(doctype, filters, *fields):
            return sorted(map(str, frappe.get_all(doctype, filters, list(fields), as_list=True)))

        member, volunteer, customer = self.member.name, self.volunteer.name, self.member.customer
        return {
            "member": rows("Member", {"name": member}, "status", "member_end_date"),
            "membership": rows("Membership", {"member": member}, "name", "status", "docstatus"),
            "mandate": rows("SEPA Mandate", {"member": member}, "name", "status", "is_active"),
            "schedule": rows("Membership Dues Schedule", {"member": member}, "name", "status"),
            "chapter place": rows("Chapter Member", {"member": member}, "parent", "enabled", "status"),
            "board seat": rows("Chapter Board Member", {"volunteer": volunteer}, "parent", "is_active"),
            "team place": rows("Team Member", {"volunteer": volunteer}, "parent", "is_active", "status"),
            "volunteer": rows("Volunteer", {"name": volunteer}, "status"),
            "assignments": rows(
                "Volunteer Assignment", {"parent": volunteer}, "reference_name", "role", "status", "end_date"
            ),
            "account": rows("User", {"name": self.user}, "enabled"),
            "roles": rows("Has Role", {"parent": self.user}, "role"),
            "customer": rows("Customer", {"name": customer}, "customer_details"),
            "invoices": rows("Sales Invoice", {"customer": customer}, "name", "docstatus"),
            "ledger": rows("GL Entry", {"party": customer}, "voucher_no", "is_cancelled", "debit"),
            "chapter history": rows(
                "Chapter Membership History", {"parent": member}, "chapter_name", "status", "end_date"
            ),
        }

    # ---- one run ------------------------------------------------------------------------------

    def _run_4846(self, skip, **fault):
        """Execute the request with ``fault`` at write number ``skip`` and return what came of it."""
        where, written = [], []

        def conflictable(text, args):
            if not (is_write_statement(text) or "for update" in text.lower()):
                return False
            where.append(_app_frames_4846())
            written.append(f"{text} {args!r}")
            return True

        error = None
        with driver_fault(predicate=conflictable, skip=skip, **fault) as fired:
            try:
                frappe.get_doc("Membership Termination Request", self.request).execute_termination()
            except Exception as e:
                error = e
        return frappe._dict(
            fired=fired,
            where=where,
            written=written,
            error=error,
            request=frappe.get_doc("Membership Termination Request", self.request),
            steps=self._steps_4846(),
            told=" ".join(str(message.get("message")) for message in frappe.local.message_log),
        )

    def _undo_4846(self):
        frappe.db.rollback()
        changed = {
            "Chapter": self.chapter,
            "Team": self.team,
            "Member": self.member.name,
            "Volunteer": self.volunteer.name,
            "User": self.user,
        }
        for doctype, name in changed.items():
            frappe.clear_document_cache(doctype, name)
        frappe.clear_cache(user=self.user)
        calc.invalidate_profile_config_cache()
        frappe.clear_messages()

    def _broken_4846(self, kind, run, before, done):
        """Why this outcome breaks the rule, or an empty string."""
        if kind == "job timeout" and not is_job_timeout(run.error):
            return f"the timeout was swallowed; request {run.request.status}"
        if kind == "deadlock" and not isinstance(run.error, frappe.QueryDeadlockError):
            return f"the deadlock was swallowed; request {run.request.status}, error {run.error!r}"
        if kind == "deadlock" and SUCCESS_4846 in run.told:
            return f"the user reads that it was done: {run.told}"
        wanted = done if run.request.status == "Executed" else before
        wrong = [step for step in wanted if run.steps[step] != wanted[step]]
        return f"request {run.request.status}, but wrong in the database: {wrong}" if wrong else ""

    # ---- the sweep ----------------------------------------------------------------------------

    def _sweep_4846(self, kind):
        before = self._steps_4846()
        control = self._run_4846(NEVER_4846)
        done = control.steps
        self.assertEqual(control.request.status, "Executed", control.error)
        self.assertIn(SUCCESS_4846, control.told, "control: this is what a user reads after a success")
        refused = [row.details for row in control.request.audit_trail if row.action == "System Update Error"]
        self.assertEqual(refused, [])
        unchanged = [step for step in before if before[step] == done[step]]
        self.assertEqual(unchanged, [], "control: not everything was open")
        written = " ".join(control.fired.matched)
        for table in ("SEPA Audit Log", "Email Queue", "Volunteer Assignment", "Activity Log", "GL Entry"):
            self.assertIn(f"`tab{table}`", written, "control: this write is not part of the sweep")
        self._undo_4846()

        places = {}
        for number, frames in enumerate(control.where):
            places.setdefault(tuple(frames), number)
        broken = []
        for number in places.values():
            run = self._run_4846(number, **FAULTS_4846[kind])
            self.assertTrue(run.fired, f"the fault at statement {number} never fired")
            why = self._broken_4846(kind, run, before, done)
            if why:
                broken.append(f"{number} {run.fired[0][:60]!r} at {run.where[-1][:3]}: {why}")
            self._undo_4846()
        self.assertEqual(self._steps_4846(), before, "control: a run was not undone")
        self.assertFalse(broken, f"{len(broken)} of {len(places)}:\n" + "\n".join(broken))


class TestTerminationSweepDeadlock4846(TerminationSweep4846Base):
    def test_a_deadlock_at_any_write_leaves_the_request_to_be_executed_again(self):
        self._sweep_4846("deadlock")


class TestTerminationSweepJobTimeout4846(TerminationSweep4846Base):
    def test_a_job_timeout_at_any_write_stops_the_termination(self):
        self._sweep_4846("job timeout")


class TestAfterTheConflict4846(TerminationSweep4846Base):
    def _deadlock_at_4846(self, table, records=""):
        """Deadlock at the first write to ``table`` whose statement or values hold ``records``."""
        control = self._run_4846(NEVER_4846)
        self._undo_4846()
        number = self._write_number_4846(control, table, records)
        return control.steps, self._run_4846(number, **FAULTS_4846["deadlock"])

    def _write_number_4846(self, control, table, records=""):
        return next(
            i for i, text in enumerate(control.written) if f"`tab{table}`" in text and records in text
        )

    def test_staff_read_in_plain_words_that_nothing_was_done(self):
        _done, run = self._deadlock_at_4846("SEPA Audit Log")
        self.assertIsInstance(run.error, frappe.QueryDeadlockError)
        self.assertEqual(run.request.status, "Approved")
        self.assertFalse(run.request.execution_date)
        failed = [row.details for row in run.request.audit_trail if row.action == "Execution Failed"]
        self.assertEqual(len(failed), 1, failed)
        for text in (run.told, failed[0]):
            self.assertIn("The termination was not carried out", text)
            self.assertIn("execute it again", text)
        self._undo_4846()
        # The rollback of the web request takes the entry away, and it is stored again after that (#4795)
        kept = frappe.get_doc("Membership Termination Request", self.request)
        self.assertEqual(kept.status, "Approved")
        self.assertEqual([r.details for r in kept.audit_trail if r.action == "Execution Failed"], failed)

    def test_a_lost_audit_row_of_the_whole_call_is_told_in_plain_words(self):
        # The row of the whole call is found by what it records, not by its place: ending a board
        # seat writes an API Audit Log row of its own earlier in the termination.
        _done, run = self._deadlock_at_4846("API Audit Log", records=CALL_ROW_4846)
        self.assertIsInstance(run.error, frappe.QueryDeadlockError)
        self.assertEqual(run.request.status, "Approved")
        self.assertIn("Check the result before you try it again", run.told)
        self.assertNotIn(SUCCESS_4846, run.told)
        self._undo_4846()

    def test_control_the_row_of_the_whole_call_is_the_last_audit_row_not_the_first(self):
        """Control for the test above: the termination writes a seat-change row before the row of the
        whole call, and a deadlock at that earlier row reads as nothing done, to be executed again."""
        control = self._run_4846(NEVER_4846)
        self._undo_4846()
        first = self._write_number_4846(control, "API Audit Log")
        of_the_call = self._write_number_4846(control, "API Audit Log", CALL_ROW_4846)
        self.assertLess(first, of_the_call)
        self.assertIn(SEAT_ROW_4846, control.written[first])
        self.assertNotIn(CALL_ROW_4846, control.written[first])
        self.assertEqual(
            [i for i, text in enumerate(control.written) if "`tabAPI Audit Log`" in text][-1], of_the_call
        )

        run = self._run_4846(first, **FAULTS_4846["deadlock"])

        self.assertIsInstance(run.error, frappe.QueryDeadlockError)
        self.assertEqual(run.request.status, "Approved")
        self.assertIn("The termination was not carried out", run.told)
        self.assertIn("execute it again", run.told)
        self.assertNotIn("Check the result before you try it again", run.told)
        self._undo_4846()

    def test_executing_again_finishes_everything(self):
        for table in ("SEPA Audit Log", "Volunteer Assignment"):
            with self.subTest(table):
                done, run = self._deadlock_at_4846(table)
                self.assertEqual(run.request.status, "Approved")
                frappe.local.message_log = []

                again = self._run_4846(NEVER_4846)

                self.assertIsNone(again.error)
                self.assertEqual(again.request.status, "Executed")
                self.assertEqual(again.steps, done)
                self._undo_4846()


class TestTheOtherUsersOfTheseHandlers4846(TerminationSweep4846Base):
    """The same handlers are used when a mandate is created and when a board seat is filled."""

    def _assert_let_through_4846(self, work, table, frame):
        for kind, error in (("deadlock", frappe.QueryDeadlockError), ("job timeout", JobTimeoutException)):
            with self.subTest(kind=kind, table=table):
                with driver_fault(
                    frames={frame}, match=f"`tab{table}`", write_only=True, **FAULTS_4846[kind]
                ) as fired:
                    with self.assertRaises(error):
                        work()
                self.assertTrue(fired, "the fault never fired")
                self._undo_4846()

    def test_a_new_mandate(self):
        def create():
            frappe.db.set_value("SEPA Mandate", self.mandate, {"status": "Cancelled", "is_active": 0})
            self.create_test_sepa_mandate(member_name=self.member.name)

        self._assert_let_through_4846(create, "SEPA Audit Log", "log_mandate_created")
        self._assert_let_through_4846(create, "Email Queue", "send_mandate_created_notification")

    def test_the_history_of_a_board_seat(self):
        def lose_the_history():
            frappe.db.delete("Volunteer Assignment", {"parent": self.volunteer.name})
            frappe.clear_document_cache("Volunteer", self.volunteer.name)

        def add():
            lose_the_history()
            chapter = frappe.get_doc("Chapter", self.chapter)
            row = chapter.board_members[0]
            chapter.volunteer_integration_manager.add_volunteer_assignment_history(
                row.volunteer, row.chapter_role, row.from_date
            )

        def sync():
            lose_the_history()
            frappe.get_doc("Chapter", self.chapter).sync_board_members()

        self._assert_let_through_4846(add, "Volunteer Assignment", "add_volunteer_assignment_history")
        self._assert_let_through_4846(
            sync, "Volunteer Assignment", "sync_board_members_with_volunteer_system"
        )

    def test_the_audit_row_that_is_not_written_in_tests(self):
        from verenigingen.verenigingen_payments.services.sepa_mandate_member_integration_service import (
            sepa_mandate_member_integration_service,
        )

        def write():
            with patch.dict(frappe.flags, {"in_test": False}):
                sepa_mandate_member_integration_service._create_sepa_audit_log(
                    {
                        "operation": "sepa_mandate_link_update",
                        "user": "Administrator",
                        "member": self.member.name,
                        "action": "update",
                        "status": "success",
                        "timestamp": now(),
                    }
                )

        self._assert_let_through_4846(write, "SEPA Operation Audit Log", "_create_sepa_audit_log")
