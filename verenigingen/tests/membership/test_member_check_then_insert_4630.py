"""#4630: "one open record per member" must hold when two sessions check at the same time.

`Membership.validate_existing_memberships` and `initiate_disciplinary_termination` read, then insert.
A row lock alone does not repair that: MariaDB runs at REPEATABLE READ, so a session that waited for
the lock still answers a plain read from the snapshot it took BEFORE it waited. The check itself has to
be a locking read.

Two REAL sessions (a thread has its own `frappe.local` and connection) run the REAL code. Every race
runs with `innodb_snapshot_isolation` OFF (MariaDB 10.6's behaviour, CI) and ON (the 11.6+ default):
with OFF the loser must be refused by the check; with ON the server may refuse it first (1020, which
frappe raises as QueryDeadlockError). In both cases exactly one open record may be committed.

The locks themselves must not deadlock with the other writers of a termination request: its execution
and the MijnRood sync. The order is Member, `tabSeries` (naming), request rows. The form buttons are the
exception: Frappe's `run_doc_method` locks the request row before any app code runs, so the disciplinary
endpoint does not wait for a request row at all.
"""

import json
import threading
import time
from unittest import mock

import frappe
from frappe.handler import run_doc_method
from frappe.utils import set_request, today

from verenigingen.mijnrood_sync.services.event_application import termination_sync_service
from verenigingen.services.approval import TerminationApprovalService
from verenigingen.services.termination import TerminationExecutionService
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.status_transition_guard import mark_doc_in_status_flow
from verenigingen.verenigingen.doctype.membership.membership import Membership
from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_request import (
    initiate_disciplinary_termination,
)

WAIT = 40
REQUEST = "Membership Termination Request"


class _Session4630(threading.Thread):
    """`body(session)` on its own connection. COMMIT is raw SQL so no after-commit job is queued."""

    def __init__(self, site, body, snapshot_isolation=None, lock_wait=20):
        super().__init__(daemon=True)
        self.site, self.body = site, body
        self.snapshot_isolation, self.lock_wait = snapshot_isolation, lock_wait
        self.result = self.error = self.connection_id = None

    def run(self):
        try:
            frappe.init(site=self.site)
            frappe.connect()  # as Administrator
            frappe.db.sql(f"SET SESSION innodb_lock_wait_timeout = {int(self.lock_wait)}")
            if self.snapshot_isolation is not None:
                frappe.db.sql(f"SET SESSION innodb_snapshot_isolation = {self.snapshot_isolation}")
            self.connection_id = frappe.db.sql("SELECT CONNECTION_ID()")[0][0]
            frappe.db.sql("COMMIT")
            self.result = self.body(self)
            frappe.db.sql("COMMIT")
        except Exception as exc:  # reported to the asserting thread
            self.error = exc
        finally:
            try:
                frappe.db.sql("ROLLBACK")
            finally:
                frappe.destroy()


class TestMemberCheckThenInsert4630(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.site = frappe.local.site
        self._create_committed_rows_4630()

    def tearDown(self):
        frappe.db.rollback()
        self._cleanup_rows_4630()
        super().tearDown()

    def _create_committed_rows_4630(self):
        self.member = self._create_member_4630("Race")
        self.other_member = self._create_member_4630("Bystander")
        self.membership_type = self.create_test_membership_type().name
        frappe.db.commit()

    def _create_member_4630(self, last_name):
        return self.create_test_member(first_name="Lock4630", last_name=last_name, status="Active").name

    def _cleanup_rows_4630(self):
        """The sessions commit for real, so the harness's insert capture never saw these rows."""
        members = (self.member, self.other_member)
        frappe.db.set_value(
            "Member",
            {"name": ["in", members]},
            {"current_membership_plan": None, "status": "Active", "membership_status": "Active"},
        )
        # Spelled out per DocType: the ledger scan (#1343) must see that neither of them writes GL entries.
        for name in frappe.get_all("Membership", filters={"member": ["in", members]}, pluck="name"):
            frappe.db.set_value("Membership", name, "docstatus", 2, update_modified=False)
            frappe.delete_doc("Membership", name, force=True, ignore_permissions=True)
        for name in frappe.get_all(REQUEST, filters={"member": ["in", members]}, pluck="name"):
            frappe.delete_doc("Membership Termination Request", name, force=True, ignore_permissions=True)
        for name in frappe.get_all("Expulsion Report Entry", {"member_id": ["in", members]}, pluck="name"):
            frappe.delete_doc("Expulsion Report Entry", name, force=True, ignore_permissions=True)
        frappe.db.commit()

    # -- the two real operations ----------------------------------------------------------

    def _submit_membership(self, member=None):
        doc = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member or self.member,
                "membership_type": self.membership_type,
                "start_date": today(),
            }
        )
        doc.flags.skip_dues_schedule_creation = True  # as application approval does
        doc.insert()
        doc.submit()
        return doc.name

    def _initiate(self, member=None):
        return initiate_disciplinary_termination(
            member=member or self.member, reason="Incident 4630", evidence="Statement"
        )

    # -- harness --------------------------------------------------------------------------

    def _isolation_modes(self):
        """OFF and ON where the server has the variable; [None] (server default) where it does not."""
        known = frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
        return ["OFF", "ON"] if known else [None]

    def _open_rows(self, doctype):
        frappe.db.rollback()  # a fresh snapshot
        filters = {"member": self.member}
        if doctype == "Membership":
            filters.update(docstatus=1, status="Active")
        else:
            filters.update(status="Draft")
        return frappe.get_all(doctype, filters=filters, pluck="name")

    def _wait_until_blocked_or_done(self, session):
        """True once `session` waits for a row lock; False when it finished without waiting."""
        deadline = time.monotonic() + WAIT
        while time.monotonic() < deadline:
            if not session.is_alive():
                return False
            # INNODB_TRX needs the PROCESS privilege; a session sees its own user's process list.
            if session.connection_id and frappe.db.sql(
                """SELECT 1 FROM information_schema.PROCESSLIST
                   WHERE ID = %s AND COMMAND = 'Query' AND TIME_MS > 500
                     AND (INFO LIKE %s OR INFO LIKE %s)""",
                (session.connection_id, "%FOR UPDATE%", "INSERT%"),
            ):
                return True
            time.sleep(0.05)
        self.fail("the second session neither blocked nor finished")

    def _join(self, *sessions):
        for session in sessions:
            session.join(WAIT)
            self.assertFalse(session.is_alive(), "a session hangs")

    def _assert_loser_refused(self, session, mode, message):
        """Refused by the check (OFF), or by the server's own conflict error (ON)."""
        error = session.error
        if isinstance(session.result, dict):  # the endpoint reports a refusal as a dict
            self.assertFalse(session.result["success"], session.result)
            self.assertIn(message, session.result["error"])
        elif mode == "ON" and isinstance(error, frappe.QueryDeadlockError):
            pass
        else:
            self.assertIsInstance(error, frappe.ValidationError, repr(error))
            self.assertIn(message, str(error))

    def _race_paused_after_check(self, operation, pause_patch, mode, operation_b=None):
        """A passes the check and pauses; B (snapshot already taken) runs the whole operation until it
        commits or waits; A resumes and commits."""
        a_checked, b_ready, resume_a = threading.Event(), threading.Event(), threading.Event()

        def run_b(_session):
            frappe.db.get_value("Member", self.member, "docstatus")  # fixes B's snapshot
            b_ready.set()
            assert a_checked.wait(WAIT)
            return (operation_b or operation)()

        b = _Session4630(self.site, run_b, mode)

        def pause():
            if threading.current_thread() is a and not a_checked.is_set():
                a_checked.set()
                assert resume_a.wait(WAIT)

        def run_a(_session):
            assert b_ready.wait(WAIT)
            return operation()

        a = _Session4630(self.site, run_a, mode)
        with pause_patch(pause):
            b.start()
            a.start()
            self.assertTrue(a_checked.wait(WAIT), repr(a.error))
            try:
                self._wait_until_blocked_or_done(b)
            finally:
                resume_a.set()
                self._join(a, b)  # always: a session still running would commit after the cleanup
        return a, b

    def _race_stale_snapshot(self, operation, mode):
        """B fixes its snapshot, A runs and commits, and only then B starts the operation."""
        b_ready, a_done = threading.Event(), threading.Event()

        def run_b(_session):
            frappe.db.get_value("Member", self.member, "docstatus")
            b_ready.set()
            assert a_done.wait(WAIT)
            return operation()

        b = _Session4630(self.site, run_b, mode)
        a = _Session4630(self.site, lambda _s: operation(), mode)
        b.start()
        self.assertTrue(b_ready.wait(WAIT), repr(b.error))
        a.start()
        try:
            self._join(a)
        finally:
            a_done.set()
        self._join(b)
        return a, b

    @staticmethod
    def _pause_after_membership_check(pause):
        real = Membership.set_renewal_date  # validate() calls it shortly after the check

        def set_renewal_date(doc):
            if doc.is_new():
                pause()
            return real(doc)

        # Mock justified: call-through spy that only pauses one session; the real code runs.
        return mock.patch.object(Membership, "set_renewal_date", set_renewal_date)

    @staticmethod
    def _pause_after_request_check(pause):
        """Pause directly after the endpoint's own read of the open requests, before anything it does next."""
        cls = frappe.db.__class__  # type() would give the LocalProxy
        real = cls.get_value  # `frappe.db.exists` reads through it too

        def get_value(db, doctype, *args, **kwargs):
            value = real(db, doctype, *args, **kwargs)
            if doctype == REQUEST:
                pause()
            return value

        # Mock justified: call-through spy that only pauses one session; the real query runs.
        return mock.patch.object(cls, "get_value", get_value)

    @staticmethod
    def _pause_after_execution_took_its_first_locks(pause):
        real = TerminationExecutionService._check_idempotency_with_lock

        def checked(service, request):
            executed = real(service, request)
            pause()
            return executed

        # Mock justified: call-through spy that only pauses one session; the real code runs.
        return mock.patch.object(TerminationExecutionService, "_check_idempotency_with_lock", checked)

    @staticmethod
    def _pause_before_execution(pause):
        real = TerminationExecutionService.execute

        def execute(service, request):
            pause()
            return real(service, request)

        # Mock justified: call-through spy that only pauses one session; the real code runs.
        return mock.patch.object(TerminationExecutionService, "execute", execute)

    @staticmethod
    def _pause_before_expulsion_report(pause):
        real = TerminationApprovalService._add_to_expulsion_report

        def add(service):
            pause()
            return real(service)

        # Mock justified: call-through spy that only pauses one session; the real code runs.
        return mock.patch.object(TerminationApprovalService, "_add_to_expulsion_report", add)

    # -- Membership -----------------------------------------------------------------------

    def _assert_one_membership(self, race, *args):
        for mode in self._isolation_modes():
            self._cleanup_rows_4630()  # also after a failed round, so it cannot fail the next one
            with self.subTest(innodb_snapshot_isolation=mode):
                a, b = race(*args, mode)
                self.assertIsNone(a.error, repr(a.error))
                self.assertEqual(self._open_rows("Membership"), [a.result])
                self._assert_loser_refused(b, mode, "already has an active membership")

    def test_membership_checked_while_another_session_holds_the_check(self):
        self._assert_one_membership(
            self._race_paused_after_check, self._submit_membership, self._pause_after_membership_check
        )

    def test_membership_checked_with_a_snapshot_older_than_the_other_commit(self):
        self._assert_one_membership(self._race_stale_snapshot, self._submit_membership)

    def test_allow_multiple_memberships_still_permits_a_second_one(self):
        def allowed(_session):
            frappe.flags.allow_multiple_memberships = True
            return self._submit_membership()

        for body in (lambda _s: self._submit_membership(), allowed):
            session = _Session4630(self.site, body)
            session.start()
            self._join(session)
            self.assertIsNone(session.error, repr(session.error))
        self.assertEqual(len(self._open_rows("Membership")), 2)

    # -- disciplinary termination request -------------------------------------------------

    def _assert_one_request(self, race, *args):
        for mode in self._isolation_modes():
            self._cleanup_rows_4630()  # also after a failed round, so it cannot fail the next one
            with self.subTest(innodb_snapshot_isolation=mode):
                a, b = race(*args, mode)
                self.assertIsNone(a.error, repr(a.error))
                self.assertTrue(a.result["success"], a.result)
                self.assertEqual(self._open_rows(REQUEST), [a.result["request_id"]])
                self._assert_loser_refused(b, mode, "already a pending disciplinary")

    def test_request_checked_while_another_session_holds_the_check(self):
        self._assert_one_request(
            self._race_paused_after_check, self._initiate, self._pause_after_request_check
        )

    def test_request_checked_with_a_snapshot_older_than_the_other_commit(self):
        self._assert_one_request(self._race_stale_snapshot, self._initiate)

    # -- lock order between the writers of a termination request ---------------------------

    def _create_request_4630(self, **fields):
        request = frappe.get_doc(
            {"doctype": REQUEST, "member": self.member, "termination_reason": "Leaves 4630", **fields}
        )
        request.flags.skip_termination_validation = True
        mark_doc_in_status_flow(request, "termination_approval")
        request.insert()
        frappe.db.commit()
        return request.name

    def _approved_voluntary_request(self):
        return self._create_request_4630(
            termination_type="Voluntary",
            member_request_date=today(),
            termination_date=today(),
            request_date=today(),
            status="Approved",
            approved_by="Administrator",
            approval_date=frappe.utils.now(),
        )

    def _pending_expulsion_request(self):
        return self._create_request_4630(
            termination_type="Expulsion",
            disciplinary_documentation="Statement",
            secondary_approver="Administrator",
            status="Pending",
        )

    def _press_form_button(self, name, method, args=None):
        """What the request form sends: `run_doc_method` locks the request row before the app's method."""
        set_request(method="POST", path="/api/method/run_doc_method")
        frappe.local.response = frappe._dict(docs=[])
        run_doc_method(method, docs=frappe.get_doc(REQUEST, name).as_json(), args=args)

    def _execute(self, name):
        return TerminationExecutionService().execute(frappe.get_doc(REQUEST, name))

    def _sync_terminated_member(self):
        """The MijnRood sync: insert an Approved request and execute it in one transaction."""
        change = {"field": "current_membership_status_id", "old": 1, "new": 2}
        event = frappe._dict(name="EVT-4630", linked_member=self.member)
        return termination_sync_service.get_termination_sync_service()._check_and_handle_termination(
            event, {}, {"id": 4630}, [change]
        )

    def _assert_no_deadlock(self, *sessions):
        for session in sessions:
            text = f"{session.error!r} {session.result!r}"
            self.assertNotIn("(1213,", text)  # with the bracket: a record's name can contain 1213 too

    def test_execution_and_initiation_for_one_member_do_not_deadlock(self):
        for mode in self._isolation_modes():
            for first in ("execution", "initiation"):
                self._cleanup_rows_4630()
                request = self._approved_voluntary_request()

                def execute(name=request):
                    return self._execute(name)

                with self.subTest(innodb_snapshot_isolation=mode, first=first):
                    if first == "execution":
                        a, b = self._race_paused_after_check(
                            execute, self._pause_after_execution_took_its_first_locks, mode, self._initiate
                        )
                    else:
                        a, b = self._race_paused_after_check(
                            self._initiate, self._pause_after_request_check, mode, execute
                        )
                    self._assert_no_deadlock(a, b)
                    self.assertIsNone(a.error, repr(a.error))
                    if mode != "ON":  # with ON the session that waited may get a 1020 instead
                        self.assertIsNone(b.error, repr(b.error))
                        frappe.db.rollback()
                        self.assertEqual(frappe.db.get_value(REQUEST, request, "status"), "Executed")

    def _assert_form_button_wins(self, create_request, pause_patch, method, args, status, report_entries):
        """The button's session holds the request row and still needs a lock that the initiation holds. The
        initiation must give way at once, as a lock error: staff see "try again" and nothing is written."""
        for mode in self._isolation_modes():
            self._cleanup_rows_4630()
            request = create_request()
            with self.subTest(innodb_snapshot_isolation=mode):
                button, initiation = self._race_paused_after_check(
                    lambda name=request: self._press_form_button(name, method, args),
                    pause_patch,
                    mode,
                    self._initiate,
                )
                self._assert_no_deadlock(button, initiation)
                self.assertIsNone(button.error, repr(button.error))
                self.assertIsInstance(initiation.error, frappe.QueryTimeoutError, initiation.result)
                self.assertEqual(self._open_rows(REQUEST), [])
                self.assertEqual(frappe.db.get_value(REQUEST, request, "status"), status)
                # The approval swallows an error of its report entry, so check that the entry is there.
                entries = frappe.db.count("Expulsion Report Entry", {"member_id": self.member})
                self.assertEqual(entries, report_entries)

    def test_form_execute_and_initiation_for_one_member_do_not_deadlock(self):
        self._assert_form_button_wins(
            self._approved_voluntary_request,
            self._pause_before_execution,
            "execute_termination",
            None,
            "Executed",
            report_entries=0,
        )

    def test_form_approve_and_initiation_for_one_member_do_not_deadlock(self):
        self._assert_form_button_wins(
            self._pending_expulsion_request,
            self._pause_before_expulsion_report,
            "approve_request",
            {"decision": "approved", "notes": "Agreed 4630"},
            "Approved",
            report_entries=1,
        )

    def test_initiations_for_two_members_do_not_deadlock(self):
        """A check that finds nothing locks an index gap that other members' new rows fall into. So the
        naming (`tabSeries`, held to commit) must come first: a session waiting for its number may not
        hold that gap already, or the session that has the number cannot insert."""
        for mode in self._isolation_modes():
            self._cleanup_rows_4630()
            has_counter, resume_a = threading.Event(), threading.Event()

            def run_a(_session, has_counter=has_counter, resume_a=resume_a):
                # The counter every `format:` name uses: A is the session that got its number first.
                frappe.db.sql("SELECT `current` FROM `tabSeries` WHERE `name` = '' FOR UPDATE")
                has_counter.set()
                assert resume_a.wait(WAIT)
                return self._initiate()

            a = _Session4630(self.site, run_a, mode)
            b = _Session4630(self.site, lambda _s: self._initiate(self.other_member), mode)
            with self.subTest(innodb_snapshot_isolation=mode):
                a.start()
                self.assertTrue(has_counter.wait(WAIT), repr(a.error))
                b.start()
                try:
                    self.assertTrue(self._wait_until_blocked_or_done(b), "B must wait for the counter")
                finally:
                    resume_a.set()
                    self._join(a, b)
                self._assert_no_deadlock(a, b)
                self.assertTrue(a.result and a.result["success"], a.error or a.result)
                if mode != "ON":
                    self.assertTrue(b.result and b.result["success"], b.error or b.result)

    def test_mijnrood_termination_and_initiation_for_one_member_do_not_deadlock(self):
        ids = {"get_active_status_ids": {1}, "get_terminated_status_ids": {2}, "get_termination_type_map": {}}
        for mode in self._isolation_modes():
            self._cleanup_rows_4630()
            # Mock justified: External service configuration (the MijnRood status mapping), not logic.
            mapping = [
                mock.patch.object(termination_sync_service, name, return_value=value)
                for name, value in ids.items()
            ]
            with self.subTest(innodb_snapshot_isolation=mode), mapping[0], mapping[1], mapping[2]:
                a, b = self._race_paused_after_check(
                    self._sync_terminated_member, self._pause_before_execution, mode, self._initiate
                )
                self._assert_no_deadlock(a, b)
                self.assertTrue(a.result and a.result["success"], a.error or a.result)

    def test_two_executions_of_one_request_execute_it_once(self):
        """The idempotency check still reads the committed row after the wait moved to the Member lock."""
        real = TerminationExecutionService.execute_system_updates
        for mode in self._isolation_modes():
            self._cleanup_rows_4630()
            request = self._approved_voluntary_request()
            runs = []

            def counted(service, doc, runs=runs):
                runs.append(doc.name)
                return real(service, doc)

            # Mock justified: call-through counter; the real updates run.
            counter = mock.patch.object(TerminationExecutionService, "execute_system_updates", counted)
            with self.subTest(innodb_snapshot_isolation=mode), counter:
                a, b = self._race_paused_after_check(
                    lambda name=request: self._execute(name),
                    self._pause_after_execution_took_its_first_locks,
                    mode,
                )
                self._assert_no_deadlock(a, b)
                self.assertIs(a.result, True, repr(a.error))
                if mode != "ON":
                    self.assertIs(b.result, True, repr(b.error))
                self.assertEqual(runs, [request])

    def test_an_execution_that_cannot_lock_the_member_can_be_retried(self):
        request = self._approved_voluntary_request()
        session = self._run_against_a_held_member_row(lambda: self._execute(request))
        self.assertIsInstance(session.error, frappe.QueryTimeoutError, session.result)
        self.assertEqual(
            frappe.db.get_value(REQUEST, request, ["status", "execution_date"]), ("Approved", None)
        )
        retry = _Session4630(self.site, lambda _s: self._execute(request))
        retry.start()
        self._join(retry)
        self.assertIs(retry.result, True, repr(retry.error))

    def test_member_is_indexed_in_both_doctypes(self):
        """Without the index the locking checks lock every row of the table."""
        for doctype in ("membership", "membership_termination_request"):
            with self.subTest(doctype=doctype):
                path = frappe.get_module_path("Verenigingen", "doctype", doctype, f"{doctype}.json")
                with open(path) as handle:
                    fields = json.load(handle)["fields"]
                member = next(field for field in fields if field["fieldname"] == "member")
                self.assertEqual(member.get("search_index"), 1)

    # -- lock scope and lock errors -------------------------------------------------------

    def _run_against_a_held_member_row(self, operation):
        """Run `operation` in a session with a 1 s lock wait while this one holds self.member's row."""
        frappe.db.rollback()
        frappe.db.get_value("Member", self.member, "name", for_update=True)
        session = _Session4630(self.site, lambda _s: operation(), lock_wait=1)
        try:
            session.start()
            self._join(session)
        finally:
            frappe.db.rollback()
        return session

    def test_a_lock_timeout_leaves_both_operations_as_a_lock_error(self):
        """The endpoint turns every other exception into {"success": False} with HTTP 200, which would
        commit whatever the request had written; a lock error must reach the transaction's owner."""
        for operation in (self._submit_membership, self._initiate):
            with self.subTest(operation=operation.__name__):
                session = self._run_against_a_held_member_row(operation)
                self.assertIsInstance(session.error, frappe.QueryTimeoutError, session.result)

    def test_another_members_lock_does_not_hold_up_either_operation(self):
        for operation in (self._submit_membership, self._initiate):
            with self.subTest(operation=operation.__name__):
                session = self._run_against_a_held_member_row(lambda op=operation: op(self.other_member))
                self.assertIsNone(session.error, repr(session.error))

    def test_a_blocked_operation_does_not_hold_the_naming_series(self):
        """Lock order is Member, then `tabSeries` (the order of application approval, which locks the
        Member before it inserts). The reverse deadlocks with it, and would stall every other insert
        numbered from the same counter for as long as the Member row is held. Snapshot isolation is OFF
        because with ON any insert that waited meets a moved counter (1020), whatever the lock order."""
        mode = self._isolation_modes()[0]
        for operation in (self._submit_membership, self._initiate):
            with self.subTest(operation=operation.__name__):
                frappe.db.rollback()
                frappe.db.get_value("Member", self.member, "name", for_update=True)
                blocked = _Session4630(self.site, lambda _s, op=operation: op(), mode)
                try:
                    blocked.start()
                    self.assertTrue(self._wait_until_blocked_or_done(blocked), repr(blocked.error))
                    bystander = _Session4630(
                        self.site, lambda _s, op=operation: op(self.other_member), mode, lock_wait=2
                    )
                    bystander.start()
                    self._join(bystander)
                    self.assertIsNone(bystander.error, repr(bystander.error))
                finally:
                    frappe.db.rollback()
                    self._join(blocked)  # always: it would commit after the cleanup
                self.assertIsNone(blocked.error, repr(blocked.error))
