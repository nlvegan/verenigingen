"""A failed termination must leave its "Execution Failed" entry, whoever rolls back afterwards (#4795).

`TerminationExecutionService` stores the entry in the transaction of its caller. The MijnRood sync commits
that, but a web request and a background job roll everything back after an error. Calling the service
directly hides this, so the button and list routes run here over HTTP (the real WSGI app, in a child
process) and the job route runs through Frappe's own `execute_job`.

The failure is a real one: the member is below the minimum age, so saving the new status is refused.
"""

import html
import json
import threading
import time
from contextlib import ExitStack, contextmanager
from unittest import mock

import frappe
from frappe.utils import add_years, today
from frappe.utils.background_jobs import execute_job

from verenigingen.mijnrood_sync.services.event_application import termination_sync_service
from verenigingen.mijnrood_sync.services.event_application.dispatcher import get_event_application_service
from verenigingen.services.termination import TerminationExecutionService, termination_execution_service
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.wsgi_http_session import CommittedLoginUsersMixin, api_path, run_wsgi_cases
from verenigingen.utils.status_transition_guard import mark_doc_in_status_flow

REQUEST = "Membership Termination Request"
LIST_METHOD = (
    "verenigingen.verenigingen.doctype.membership_termination_request."
    "membership_termination_request.execute_termination_request"
)
WAIT = 40


class TestTerminationFailureKept4795(CommittedLoginUsersMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        # Rows the refused member save writes on purpose (secure_operations).
        self.expectErrorLog("Member Termination Security", "Secure Operation Failed")
        self._create_committed_rows_4795()

    def _create_committed_rows_4795(self):
        """Committed: the child process and the rollbacks below must find these rows. All are tracked."""
        self.member = self.create_test_member(first_name="Kept4795", last_name="Reason", status="Active").name
        frappe.db.set_value("Member", self.member, "birth_date", add_years(today(), -3))
        self.request = self._approved_request_4795()
        self.event = self._approved_sync_event_4795()
        frappe.db.commit()

    def _create_committed_edit_4795(self, reason):
        """What another session does with the request: change it and commit."""
        frappe.db.set_value(REQUEST, self.request, "termination_reason", reason)
        frappe.db.commit()

    def _approved_request_4795(self):
        request = frappe.get_doc(
            {
                "doctype": REQUEST,
                "member": self.member,
                "termination_type": "Administrative",
                "termination_reason": "Kept 4795",
                "termination_date": today(),
                "status": "Approved",
            }
        )
        request.flags.skip_termination_validation = True
        mark_doc_in_status_flow(request, "termination_approval")
        request.insert()
        self.track_doc(REQUEST, request.name)
        return request.name

    def _approved_sync_event_4795(self):
        change = {"field": "current_membership_status_id", "old": 1, "new": 2}
        event = frappe.get_doc(
            {
                "doctype": "MijnRood Sync Event",
                "event_type": "Changed",
                "status": "Approved",
                "mijnrood_table": "admin_member",
                "mijnrood_row_id": 4795,
                "linked_member": self.member,
                "new_data": json.dumps({"id": 4795}),
                "changed_fields": json.dumps([change]),
            }
        ).insert()
        self.track_doc("MijnRood Sync Event", event.name)
        return event.name

    # -- what the database holds ----------------------------------------------------------

    def _stored_entries(self, request=None):
        return frappe.get_all(
            "Termination Audit Entry",
            filters={"parent": request or self.request, "parenttype": REQUEST, "parentfield": "audit_trail"},
            fields=["action", "details", "user", "idx"],
            order_by="idx asc",
        )

    def _stored_failures(self, request=None):
        return [row for row in self._stored_entries(request) if row.action == "Execution Failed"]

    def _request_state(self):
        """Everything on the request that a failed attempt may not change."""
        return frappe.db.get_value(
            REQUEST, self.request, ["status", "execution_date", "executed_by", "termination_reason"]
        )

    # -- the web routes -------------------------------------------------------------------

    def _login_admin(self):
        self.admin = self._create_login_users(admin="Verenigingen Administrator")["admin"]

    def _post_4795(self, endpoint, payload):
        case = {
            "name": "execute",
            "endpoint": endpoint,
            "login": {"usr": self.admin, "pwd": self.password},
            "csrf": False,
            "json": payload,
        }
        response = run_wsgi_cases(case)["execute"]
        frappe.db.rollback()  # a fresh snapshot
        return response

    def _opened_form(self):
        return frappe.get_doc(REQUEST, self.request).as_json()

    def _press_execute(self, form):
        return self._post_4795(api_path("run_doc_method"), {"method": "execute_termination", "docs": form})

    def _execute_in_list(self):
        return self._post_4795(api_path(LIST_METHOD), {"request_name": self.request})

    def _shown_messages(self, response):
        messages = json.loads(json.loads(response["body"])["_server_messages"])
        return [html.unescape(json.loads(message)["message"]) for message in messages]

    def test_each_web_route_keeps_one_entry_with_the_reason_the_user_saw(self):
        self._login_admin()
        routes = {"form": lambda: self._press_execute(self._opened_form()), "list": self._execute_in_list}
        for route, execute in routes.items():
            with self.subTest(route):
                entries, state = self._stored_entries(), self._request_state()

                response = execute()

                self.assertEqual(response["status"], 417, response["body"])
                self.assertNotIn("message", json.loads(response["body"]), "the form reloads when it is absent")
                added = self._stored_entries()[len(entries) :]
                self.assertEqual([row.action for row in added], ["Execution Failed"], "one entry, nothing else")
                self.assertEqual(added[0].user, self.admin)
                self.assertEqual(added[0].idx, len(entries) + 1)
                reason = added[0].details.removeprefix("Error: ")
                self.assertIn("current age: 3", reason, "precondition: the real refusal")
                self.assertIn(f"Failed to execute termination: {reason}", self._shown_messages(response))
                self.assertEqual(self._request_state(), state)
                self.assertEqual(frappe.db.get_value("Member", self.member, "status"), "Active")

    def test_the_reloaded_form_can_try_again_and_a_stale_one_cannot_drop_the_entry(self):
        """`modified` must move with the entry: a save from a form that does not show the entry would
        delete it, so Frappe has to refuse that form."""
        self._login_admin()
        stale = self._opened_form()
        self._press_execute(stale)

        refused = self._press_execute(stale)
        self.assertIn("TimestampMismatchError", refused["body"])
        self.assertEqual(len(self._stored_failures()), 1, "a refused click is no attempt")

        again = self._press_execute(self._opened_form())
        self.assertIn("Failed to execute termination", again["body"])
        self.assertEqual(len(self._stored_failures()), 2)

    def test_a_deadlock_victim_keeps_its_entry_and_the_other_users_change(self):
        """A real 1213 takes the savepoint and the whole transaction. The winner holds the request for a
        moment, changes it and commits."""
        self._login_admin()
        site, form, answer = frappe.local.site, self._opened_form(), {}
        case = {
            "name": "execute",
            "endpoint": api_path("run_doc_method"),
            "login": {"usr": self.admin, "pwd": self.password},
            "csrf": False,
            "json": {"method": "execute_termination", "docs": form},
        }

        def press():
            frappe.init(site=site)  # a thread has its own frappe.local
            answer.update(run_wsgi_cases(case))

        frappe.db.rollback()
        frappe.db.get_value("Member", self.member, "name", for_update=True)
        # InnoDB rolls back the transaction with the fewest changes: make sure that is the form's.
        for change in range(100):
            frappe.db.sql("UPDATE `tabMember` SET notes = %s WHERE name = %s", (f"w{change}", self.member))
        button = threading.Thread(target=press, daemon=True)
        button.start()
        self._wait_for_member_lock_waiter()
        frappe.db.get_value(REQUEST, self.request, "name", for_update=True)  # closes the circle
        time.sleep(1)  # the victim is recovering meanwhile, and has to wait for this row
        self._create_committed_edit_4795("Changed by the winner")
        button.join(WAIT)
        frappe.db.rollback()

        self.assertIn("QueryDeadlockError", answer["execute"]["body"])
        failures = self._stored_failures()
        self.assertEqual(len(failures), 1, failures)
        self.assertIn("1213", failures[0].details)
        self.assertEqual(self._request_state(), ("Approved", None, None, "Changed by the winner"))

    def _wait_for_member_lock_waiter(self):
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            if frappe.db.sql(
                """SELECT 1 FROM information_schema.PROCESSLIST
                   WHERE COMMAND = 'Query' AND TIME_MS > 300 AND INFO LIKE %s AND INFO LIKE %s""",
                ("%tabMember`%FOR UPDATE%", f"%{self.member}%"),
            ):
                return
            time.sleep(0.05)
        self.fail("the button never waited for the member")

    # -- jobs -----------------------------------------------------------------------------

    def _run_execution_job(self):
        self.expectErrorLog(LIST_METHOD)  # Frappe logs a failed job under its method
        kwargs = {"request_name": self.request}
        execute_job(frappe.local.site, LIST_METHOD, None, "Execute 4795", kwargs, is_async=False)

    def test_a_failed_job_keeps_one_entry(self):
        with self.assertRaises(frappe.ValidationError):
            self._run_execution_job()
        frappe.db.rollback()
        self.assertEqual(len(self._stored_failures()), 1)

    def test_a_job_that_deadlocks_every_time_keeps_one_entry_per_attempt_and_stops(self):
        attempts = []
        real = TerminationExecutionService.execute

        def counted(service, request):
            attempts.append(request.name)
            return real(service, request)

        # Mock justified: call-through counter, and no waiting between Frappe's retries.
        with (
            mock.patch.object(TerminationExecutionService, "execute", counted),
            mock.patch("frappe.utils.background_jobs.time.sleep"),
            driver_fault(1213, frames={"execute_system_updates"}, persistent=True, rollback_sql="ROLLBACK") as fired,
            self.assertRaises(frappe.QueryDeadlockError),
        ):
            self._run_execution_job()
        self.assertTrue(fired, "the deadlock never fired")
        frappe.db.rollback()
        self.assertEqual(len(attempts), 6, "Frappe: one run and five retries")
        self.assertEqual(len(self._stored_failures()), len(attempts))

    # -- the transaction around it --------------------------------------------------------

    def _fail_directly(self):
        with self.assertRaises(frappe.ValidationError):
            TerminationExecutionService().execute(frappe.get_doc(REQUEST, self.request))

    def test_nothing_of_the_callers_work_is_committed_with_the_entry(self):
        frappe.db.set_value("Member", self.member, "notes", "caller 4795")
        self._fail_directly()
        frappe.db.rollback()
        frappe.db.rollback()  # what the entry's own transaction did not commit is gone now
        self.assertEqual(len(self._stored_failures()), 1)
        self.assertNotEqual(frappe.db.get_value("Member", self.member, "notes"), "caller 4795")

    @contextmanager
    def _row_held_elsewhere(self, doctype, name, on_release=lambda: None):
        """Another session holds the row. Yields `release(after=seconds)`; leaving the block releases too."""
        site, held, release = frappe.local.site, threading.Event(), threading.Event()

        def hold():
            frappe.init(site=site)
            frappe.connect()
            try:
                frappe.db.get_value(doctype, name, "name", for_update=True)
                held.set()
                release.wait(WAIT)
                on_release()
            finally:
                frappe.destroy()

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        try:
            self.assertTrue(held.wait(WAIT), "precondition: the other session has the row")
            yield lambda after: threading.Timer(after, release.set).start()
        finally:
            release.set()
            holder.join(WAIT)
            frappe.db.rollback()

    def _roll_back_while_the_request_is_held(self, release_after=None, on_release=lambda: None):
        """Another session takes the request after the rollback released our locks and before the entry
        is stored. Returns how long the rollback, with its callbacks, took."""
        self._fail_directly()
        queue, held = frappe.db.after_rollback, ExitStack()

        def take():
            release = held.enter_context(self._row_held_elsewhere(REQUEST, self.request, on_release))
            if release_after:
                release(after=release_after)

        queue._functions.appendleft(take)
        started = time.monotonic()
        with held:
            frappe.db.rollback()
            return time.monotonic() - started

    def test_an_edit_that_is_saved_while_the_entry_waits_is_kept(self):
        waited = self._roll_back_while_the_request_is_held(
            release_after=1.5, on_release=lambda: self._create_committed_edit_4795("Edited meanwhile")
        )
        self.assertGreater(waited, 1, "precondition: the entry waited for the edit")
        self.assertEqual(len(self._stored_failures()), 1)
        self.assertEqual(self._request_state(), ("Approved", None, None, "Edited meanwhile"))

    def test_a_request_that_stays_locked_does_not_hold_up_the_answer(self):
        self.expectErrorLog("Termination failure not stored")
        timeout = int(frappe.db.sql("SELECT @@innodb_lock_wait_timeout")[0][0])
        self.assertGreater(timeout, 10, "precondition: the ordinary lock wait is long")
        # Mock justified: a shorter wait, only to keep the test fast.
        with mock.patch.object(termination_execution_service, "FAILURE_ENTRY_LOCK_WAIT", 1):
            waited = self._roll_back_while_the_request_is_held()
        self.assertGreater(waited, 0.9, "it does wait a moment")
        self.assertLess(waited, 8)
        self.assertEqual(self._stored_failures(), [])
        self._assert_error_log_names_the_request()

    def test_an_attempt_that_waited_too_long_for_the_member_keeps_its_entry(self):
        """A real 1205."""
        timeout = frappe.db.sql("SELECT @@innodb_lock_wait_timeout")[0][0]
        self.addCleanup(frappe.db.sql, f"SET SESSION innodb_lock_wait_timeout = {int(timeout)}")
        frappe.db.sql("SET SESSION innodb_lock_wait_timeout = 1")
        with self._row_held_elsewhere("Member", self.member):
            with self.assertRaises(frappe.QueryTimeoutError):
                TerminationExecutionService().execute(frappe.get_doc(REQUEST, self.request))
            frappe.db.rollback()
        (failure,) = self._stored_failures()
        self.assertIn("1205", failure.details)

    def test_the_entry_names_the_user_of_the_attempt(self):
        """Not whoever is logged in when the rollback comes."""
        self._login_admin()
        self.addCleanup(frappe.set_user, frappe.session.user)
        rollback_user = frappe.session.user
        frappe.set_user(self.admin)
        self._fail_directly()
        frappe.set_user(rollback_user)
        frappe.db.rollback()
        frappe.db.rollback()
        entry = frappe.db.get_value(
            "Termination Audit Entry",
            {"parent": self.request, "action": "Execution Failed"},
            ["user", "owner", "modified_by"],
        )
        self.assertEqual(entry, (self.admin,) * 3)
        self.assertEqual(frappe.db.get_value(REQUEST, self.request, "modified_by"), self.admin)

    def test_open_forms_are_told_that_the_request_changed(self):
        self._fail_directly()
        # Mock justified: the socket.io transport.
        with mock.patch("frappe.publish_realtime") as publish:
            frappe.db.rollback()
        told = [call.args[1] for call in publish.call_args_list if call.args[0] == "doc_update"]
        self.assertEqual([(doc["doctype"], doc["name"]) for doc in told], [(REQUEST, self.request)])
        modified = frappe.db.get_value(REQUEST, self.request, "modified")
        self.assertEqual(frappe.utils.get_datetime(told[0]["modified"]), modified)

    def test_the_other_rollback_callbacks_still_run_outside_the_entrys_transaction(self):
        """A commit clears Frappe's queue of rollback callbacks (they release locks and clear caches)."""
        ran = []

        def write_later():
            ran.append("after")
            frappe.db.set_value("Member", self.member, "notes", "callback 4795")

        frappe.db.after_rollback.add(lambda: ran.append("before"))
        self._fail_directly()
        frappe.db.after_rollback.add(write_later)
        frappe.db.rollback()
        frappe.db.rollback()
        self.assertEqual(ran, ["before", "after"])
        self.assertEqual(len(self._stored_failures()), 1)
        self.assertNotEqual(frappe.db.get_value("Member", self.member, "notes"), "callback 4795")

    def test_an_entry_that_cannot_be_stored_is_logged_and_leaves_no_half_write(self):
        self.expectErrorLog("Termination failure not stored")
        entries = self._stored_entries()
        modified = frappe.db.get_value(REQUEST, self.request, "modified")
        self._fail_directly()
        with driver_fault(1205, frames={"_store_failure_entry"}, match=f"UPDATE `tab{REQUEST}`") as fired:
            frappe.db.rollback()
        self.assertTrue(fired, "the lock timeout never fired")
        # Read in the transaction the caller goes on with: half an entry would be committed later.
        self.assertEqual(self._stored_entries(), entries)
        self.assertEqual(frappe.db.get_value(REQUEST, self.request, "modified"), modified)
        self._assert_error_log_names_the_request()

    def _assert_error_log_names_the_request(self):
        logged = frappe.get_all(
            "Error Log", {"method": "Termination failure not stored", "error": ["like", f"%{self.request}%"]}
        )
        self.assertEqual(len(logged), 1)

    # -- the MijnRood sync ----------------------------------------------------------------

    def _apply_sync_event(self):
        """The real dispatcher, with its own commit or rollback."""
        # Mock justified: External service configuration (the MijnRood status mapping), not logic.
        with (
            mock.patch.object(termination_sync_service, "get_active_status_ids", return_value={1}),
            mock.patch.object(termination_sync_service, "get_terminated_status_ids", return_value={2}),
            mock.patch.object(termination_sync_service, "get_termination_type_map", return_value={}),
        ):
            return get_event_application_service().apply_event(self.event)

    def _sync_requests(self):
        names = frappe.get_all(REQUEST, {"member": self.member, "name": ["!=", self.request]}, pluck="name")
        for name in names:
            self.track_doc(REQUEST, name)
        return names

    def test_the_sync_which_commits_still_keeps_one_entry(self):
        self.expectErrorLog("MijnRood Termination Execution Failed")
        result = self._apply_sync_event()
        self.assertIn("execution failed", result["message"])
        frappe.db.rollback()  # a later rollback in the same request may not add a second entry
        (request,) = self._sync_requests()
        self.assertEqual(len(self._stored_failures(request)), 1)

    def test_a_request_that_was_rolled_back_itself_gets_no_entry(self):
        """The sync creates and executes the request in one transaction. After a lock error both are gone."""
        self.expectErrorLog("MijnRood Event Application Failed")

        def rows():
            return (
                frappe.db.count("Termination Audit Entry", {"action": "Execution Failed"}),
                frappe.db.count("Error Log", {"method": "Termination failure not stored"}),
            )

        before = rows()
        with driver_fault(1205, frames={"execute_system_updates"}, write_only=True) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                self._apply_sync_event()
        self.assertTrue(fired, "the lock timeout never fired")
        frappe.db.rollback()
        self.assertEqual(self._sync_requests(), [])
        self.assertEqual(rows(), before)
