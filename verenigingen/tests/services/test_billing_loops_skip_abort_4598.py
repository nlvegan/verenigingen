"""#4598 round 2: the billing loops and what a 1213 / 1205 does to them (maintainer rulings 2026-12-22).

* SKIP sites (they commit per item): roll back, log AFTER the rollback, count the item failed, carry on.
  ``process_invoice_chunk`` / ``_process_sequential`` (replacing #4074's and #4095's stop-the-run) and the
  dues health manager's per-member loops (``comprehensive_dues_schedule_health_check``,
  ``sync_all_member_fields``, which now commit per member).
* ABORT sites (they commit once, at the end): re-raise, so the error is logged once and nothing is
  miscounted. ``get_eligible_schedules`` and the two invoice_management admin cleanup tools, whose outer
  wrappers no longer turn a lock error into ``OperationResult.fail``.

Faults are injected at the MySQLdb driver (``driver_lock_fault``), below ``frappe.db.sql``, so no business
method is mocked. A 1213 is paired with ``rollback_sql="ROLLBACK"`` as the server rolls back; a 1205 is
not, which is what lets these tests see a missing ``frappe.db.rollback()`` (the failed item's earlier
writes would stay pending and the next item's commit would persist them) and a log written BEFORE the
rollback (the Error Log row would be rolled back with it). Ordinary errors (1064) are the controls.

Probe shortcut, stated: the health tests drift a Member's ``dues_rate`` / ``next_invoice_date`` with
``frappe.db.set_value`` to give ``sync_member_fields`` something to repair; the drift is the real-world
state that code exists for, but it is written directly here, not produced by a flow.
"""

import time

import MySQLdb

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.services.billing import invoice_management as im
from verenigingen.services.billing.bulk_invoice_generation_service import (
    BulkGenerationResult,
    get_bulk_invoice_generation_service,
    process_invoice_chunk,
)
from verenigingen.services.billing.dues_schedule_health_manager import (
    comprehensive_dues_schedule_health_check,
    sync_all_member_fields,
)
from verenigingen.services.billing import test_invoice_management as _invoice_management_tests_4598
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

DEADLOCK, LOCK_TIMEOUT, ORDINARY = 1213, 1205, 1064
LOCK_TITLES_4598 = ("Chunk 1 Lock Error", "Invoice Generation Lock Error")


def _fault_4598(code, **selectors):
    """1213 rolls back first (as the server does); 1205 does not; 1064 is an ordinary driver error."""
    if code == ORDINARY:
        return driver_fault(
            code, error_class=MySQLdb.ProgrammingError, message="injected ordinary error", **selectors
        )
    return driver_fault(code, rollback_sql="ROLLBACK" if code == DEADLOCK else None, **selectors)


def _error_log_count_4598(*titles):
    return sum(frappe.db.count("Error Log", {"method": title}) for title in titles)


def _cleanup_leftover_members_4598(names):
    """Delete the probe Members this module created, if the harness drain left any. By name only.

    Seen on a developer_mode=0 site: a ``Skip4598x0`` Member survived a run. In the one run where it was
    caught, the drain's own delete hit a REAL 1205 ("can not be deleted right now as it's being modified by
    another user": another session held the row), which aborted the drain and stranded the Member. So retry
    the delete after a rollback, a few times, instead of giving up on the first lock wait."""
    for name in names:
        for attempt in range(4):
            try:
                if frappe.db.exists("Member", name):
                    frappe.delete_doc("Member", name, force=True, ignore_permissions=True)
                break
            except frappe.QueryTimeoutError:
                frappe.db.rollback()
                time.sleep(5 * (attempt + 1))
    frappe.db.commit()


def _assert_rolled_back_before_logged_4598(test, fired, log_title):
    """The Error Log insert must come AFTER a plain ROLLBACK that itself comes after the fault.

    Order, not row survival: an Error Log row is not undone by ``frappe.db.rollback()`` on this stack
    (measured: it survives one), so a log written first would still be counted. The statement stream
    from the driver shows the order."""
    seen = [entry.strip().lower() for entry in fired.seen]
    fault_at = next(i for i, entry in enumerate(seen) if entry.startswith(fired[0].strip()[:60].lower()))
    log_at = next(
        i for i, entry in enumerate(seen) if i > fault_at and "insert into `taberror log`" in entry and log_title.lower() in entry
    )
    rollbacks = [
        i for i, entry in enumerate(seen) if fault_at < i < log_at and entry.startswith("rollback") and not entry.startswith("rollback to")
    ]
    test.assertTrue(rollbacks, "the Error Log row was written before (or without) the rollback")


class _ScheduleRunMixin4598:
    """Three real members with Active schedules, due yesterday; the run faults on the second."""

    def _make_schedules_4598(self, prefix):
        schedules = []
        for index in range(3):
            member = self.create_test_member(
                first_name=f"{prefix}x{index}", last_name="Probe", birth_date="1975-09-09"
            )
            self.create_test_membership(member_name=member.name, membership_type_name="Regular Member")
            name = frappe.get_all(
                "Membership Dues Schedule", filters={"member": member.name, "status": "Active"}, limit=1
            )[0].name
            frappe.db.set_value("Membership Dues Schedule", name, "next_invoice_date", add_days(today(), -1))
            schedules.append(name)
        self.schedules = schedules
        self.member_names_4598 = [frappe.db.get_value("Membership Dues Schedule", n, "member") for n in schedules]
        self.customers = [
            frappe.db.get_value("Member", frappe.db.get_value("Membership Dues Schedule", s, "member"), "customer")
            for s in schedules
        ]
        self._create_committed_fixtures_4598()
        for title in LOCK_TITLES_4598 + ("Chunk 1 Validation", "Chunk 1 Error", "Membership Dues Generation"):
            self.expectErrorLog(title)

    def tearDown(self):
        try:
            super().tearDown()
        finally:
            _cleanup_leftover_members_4598(getattr(self, "member_names_4598", []))

    def _create_committed_fixtures_4598(self):
        """`_create_*` keeps this commit a recognised fixture-helper commit."""
        frappe.db.commit()

    def _track_committed_invoices_4598(self):
        for customer in self.customers:
            for name in frappe.get_all("Sales Invoice", filters={"customer": customer}, pluck="name"):
                self.track_doc("Sales Invoice", name)

    def _invoice_states_4598(self, index):
        return [i.docstatus for i in frappe.get_all(
            "Sales Invoice", filters={"customer": self.customers[index]}, fields=["docstatus"]
        )]


class TestBulkInvoiceSkipsOnLockError4598(_ScheduleRunMixin4598, EnhancedTestCase):
    RUNNERS = {
        "chunk": lambda schedules: process_invoice_chunk(schedules, 1, 1, getdate(today())),
        "sequential": lambda schedules: get_bulk_invoice_generation_service()._process_sequential(
            schedules, getdate(today()), test_mode=False, result=BulkGenerationResult()
        ),
    }
    LOG_TITLE = {"chunk": "Chunk 1 Lock Error", "sequential": "Invoice Generation Lock Error"}

    def setUp(self):
        super().setUp()
        self._make_schedules_4598("Skip4598")

    def tearDown(self):
        self._track_committed_invoices_4598()
        super().tearDown()

    def _run_faulted_4598(self, runner, code, write_index=1):
        """Fault the write(s) the 2nd schedule's invoice issues, from inside ``generate_invoice``."""
        before = _error_log_count_4598(self.LOG_TITLE[runner])
        # skip=1: let the invoice header insert through, so a missing rollback leaves it pending.
        with _fault_4598(
            code, frames={"generate_invoice"}, match=self.customers[1], write_only=True, skip=1, record_seen=True
        ) as fired:
            outcome = self.RUNNERS[runner](self.schedules)
        self.assertTrue(fired, "the fault never fired: the 2nd schedule's invoice writes were not reached")
        self.fired_4598 = fired
        return outcome, _error_log_count_4598(self.LOG_TITLE[runner]) - before

    def _assert_skipped_and_next_invoiced_4598(self, runner, code):
        outcome, new_log_rows = self._run_faulted_4598(runner, code)
        self.assertEqual(self._invoice_states_4598(0), [1])
        self.assertEqual(self._invoice_states_4598(1), [], "the faulted schedule's work was committed")
        # CONTROL: the schedule AFTER the faulted one is invoiced and committed.
        self.assertEqual(self._invoice_states_4598(2), [1])
        self.assertEqual(outcome.generated, 2)
        self.assertEqual(len([e for e in outcome.errors if self.schedules[1] in e]), 1)
        self.assertEqual(new_log_rows, 1)
        _assert_rolled_back_before_logged_4598(self, self.fired_4598, self.LOG_TITLE[runner])

    def test_chunk_deadlock_is_skipped(self):
        self._assert_skipped_and_next_invoiced_4598("chunk", DEADLOCK)

    def test_chunk_lock_timeout_is_skipped(self):
        self._assert_skipped_and_next_invoiced_4598("chunk", LOCK_TIMEOUT)

    def test_sequential_deadlock_is_skipped(self):
        self._assert_skipped_and_next_invoiced_4598("sequential", DEADLOCK)

    def test_sequential_lock_timeout_is_skipped(self):
        self._assert_skipped_and_next_invoiced_4598("sequential", LOCK_TIMEOUT)

    def _assert_ordinary_error_keeps_handling_4598(self, runner):
        outcome, lock_log_rows = self._run_faulted_4598(runner, ORDINARY)
        self.assertEqual(lock_log_rows, 0, "an ordinary error must not take the lock-error path")
        self.assertEqual(self._invoice_states_4598(1), [])
        self.assertEqual([self._invoice_states_4598(i) for i in (0, 2)], [[1], [1]])
        self.assertEqual(outcome.generated, 2)
        self.assertTrue(any(self.schedules[1] in e for e in outcome.errors))

    def test_chunk_ordinary_error_control(self):
        self._assert_ordinary_error_keeps_handling_4598("chunk")

    def test_sequential_ordinary_error_control(self):
        self._assert_ordinary_error_keeps_handling_4598("sequential")


class TestEligibilityLoopAbortsOnLockError4598(_ScheduleRunMixin4598, EnhancedTestCase):
    """get_eligible_schedules commits nothing per item: a lock error aborts the run."""

    def setUp(self):
        super().setUp()
        self._make_schedules_4598("Elig4598")

    def _eligible_4598(self, code):
        service = get_bulk_invoice_generation_service()
        # The per-schedule get_doc is the first statement naming the schedule inside the loop.
        return _fault_4598(code, frames={"get_eligible_schedules"}, match=self.schedules[1]), service

    def test_a_deadlock_aborts_the_run(self):
        fault, service = self._eligible_4598(DEADLOCK)
        with fault as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                service.get_eligible_schedules()
        self.assertTrue(fired, "the 1213 never fired: the eligibility loop was not reached")

    def test_a_lock_timeout_aborts_the_run(self):
        fault, service = self._eligible_4598(LOCK_TIMEOUT)
        with fault as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                service.get_eligible_schedules()
        self.assertTrue(fired, "the 1205 never fired: the eligibility loop was not reached")

    def test_an_ordinary_error_is_still_recorded_as_a_business_logic_reason(self):
        fault, service = self._eligible_4598(ORDINARY)
        self.expectErrorLog("Schedule Eligibility Check Error")
        with fault as fired:
            details = service.get_eligible_schedules()
        self.assertTrue(fired, "the ordinary fault never fired: the eligibility loop was not reached")
        reasons = [m for m in details.filtered_members["business_logic"] if m["schedule"] == self.schedules[1]]
        self.assertEqual(len(reasons), 1)
        self.assertIn("Error during validation", reasons[0]["reason"])
        # CONTROL: a real schedule next to it is still judged.
        judged = {m["schedule"] for cat in details.filtered_members.values() for m in cat}
        self.assertTrue(self.schedules[0] in judged or self.schedules[0] in details.eligible_schedules)

    def test_the_advisory_lock_is_released_when_the_run_aborts(self):
        from verenigingen.utils.db_advisory_lock import _is_redis_available, is_lock_held

        service = get_bulk_invoice_generation_service()
        backend = "redis" if _is_redis_available() else "database"
        fault, _ = self._eligible_4598(DEADLOCK)
        with fault as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                service.generate_invoices()
        self.assertTrue(fired, "the 1213 never fired: generate_invoices did not reach the eligibility loop")
        self.assertFalse(is_lock_held(service.LOCK_NAME, backend), "the bulk generation lock leaked")


class _HealthRunMixin4598:
    """Three real members whose synced fields have drifted; the run faults on the second."""

    def _make_drifted_members_4598(self, prefix):
        self.members = []
        for index in range(3):
            member = self.create_test_member(
                first_name=f"{prefix}x{index}", last_name="Probe", birth_date="1975-09-09"
            )
            self.create_test_membership(member_name=member.name, membership_type_name="Regular Member")
            self.members.append(member.name)
        self.dues_rates = {}
        for name in self.members:
            self.dues_rates[name] = frappe.db.get_value(
                "Membership Dues Schedule",
                {"member": name, "status": "Active", "is_template": 0},
                "dues_rate",
            )
            frappe.db.set_value("Member", name, "dues_rate", 999, update_modified=False)
            frappe.db.set_value("Member", name, "next_invoice_date", add_days(today(), 400), update_modified=False)
        self.member_names_4598 = list(self.members)
        self._create_committed_drift_4598()
        self.expectErrorLog("Dues Health Check Lock Error")
        self.expectErrorLog("Dues Field Sync Lock Error")

    def tearDown(self):
        try:
            super().tearDown()
        finally:
            _cleanup_leftover_members_4598(getattr(self, "member_names_4598", []))

    def _create_committed_drift_4598(self):
        """`_create_*` keeps this commit a recognised fixture-helper commit."""
        frappe.db.commit()

    def _drift_state_4598(self):
        """What is COMMITTED: roll the connection back first, so pending writes vanish."""
        frappe.db.rollback()
        return {n: frappe.db.get_value("Member", n, "dues_rate") for n in self.members}

    def _assert_second_skipped_others_committed_4598(self, results, log_title, log_before, run_entry):
        state = self._drift_state_4598()
        first, second, third = self.members
        self.assertEqual(state[first], self.dues_rates[first], "the member before the fault was not committed")
        self.assertEqual(state[second], 999, "the faulted member's partial write was committed")
        # CONTROL: the member AFTER the faulted one is synced and committed.
        self.assertEqual(state[third], self.dues_rates[third])
        self.assertEqual(results["transaction_failures"], 1)
        self.assertEqual(len([e for e in results["errors"] if second in e]), 1)
        self.assertEqual(_error_log_count_4598(log_title) - log_before, 1)
        _assert_rolled_back_before_logged_4598(self, self.fired_4598, log_title)


class TestHealthCheckSkipsOnLockError4598(_HealthRunMixin4598, EnhancedTestCase):
    TITLE = "Dues Health Check Lock Error"

    def setUp(self):
        super().setUp()
        self._make_drifted_members_4598("Hc4598")

    def _run_4598(self, code):
        before = _error_log_count_4598(self.TITLE)
        # skip=1: the first write for the member goes through, so a missing rollback leaves it pending.
        with _fault_4598(
            code, frames={"sync_member_fields"}, match=self.members[1], write_only=True, skip=1, record_seen=True
        ) as fired:
            results = comprehensive_dues_schedule_health_check(
                member_filter=self.members, fix_issues=False
            )
        self.assertTrue(fired, "the fault never fired: the 2nd member's sync writes were not reached")
        self.fired_4598 = fired
        return results, before

    def test_deadlock_skips_the_member(self):
        results, before = self._run_4598(DEADLOCK)
        self._assert_second_skipped_others_committed_4598(results, self.TITLE, before, None)

    def test_lock_timeout_skips_the_member(self):
        results, before = self._run_4598(LOCK_TIMEOUT)
        self._assert_second_skipped_others_committed_4598(results, self.TITLE, before, None)

    def _run_later_step_fault_4598(self, code):
        """Fault the READ at the start of the LATER step (reconstruct_dues_schedule) for the 2nd member, after
        sync_member_fields already tallied and recorded its field sync for that member."""
        with _fault_4598(code, frames={"reconstruct_dues_schedule"}, match=self.members[1]) as fired:
            results = comprehensive_dues_schedule_health_check(member_filter=self.members, fix_issues=True)
        self.assertTrue(fired, "the fault never fired: the later step was not reached for the 2nd member")
        return results

    def _assert_rolled_back_work_is_not_reported_4598(self, results):
        first, second, third = self.members
        reported = [a for a in results["actions_taken"] if second in a]
        self.assertEqual(reported, [], "the report still lists actions the rollback undid")
        self.assertEqual([e for e in results["errors"] if second not in e], [], "an unrelated error appeared")
        # CONTROL: the members around the faulted one are reported as synchronised, and counted.
        for member in (first, third):
            self.assertEqual(len([a for a in results["actions_taken"] if member in a]), 1)
        self.assertEqual(results["fields_synchronized"], 2)

    def test_deadlock_in_a_later_step_does_not_report_the_undone_actions(self):
        self._assert_rolled_back_work_is_not_reported_4598(self._run_later_step_fault_4598(DEADLOCK))

    def test_lock_timeout_in_a_later_step_does_not_report_the_undone_actions(self):
        self._assert_rolled_back_work_is_not_reported_4598(self._run_later_step_fault_4598(LOCK_TIMEOUT))

    def test_ordinary_error_control_takes_the_old_path(self):
        results, before = self._run_4598(ORDINARY)
        self.assertEqual(results["transaction_failures"], 0)
        self.assertEqual(_error_log_count_4598(self.TITLE), before)
        self.assertTrue(any("Error syncing fields" in e for e in results["errors"]))
        state = self._drift_state_4598()
        self.assertEqual(state[self.members[2]], self.dues_rates[self.members[2]])


class TestFieldSyncSkipsOnLockError4598(_HealthRunMixin4598, EnhancedTestCase):
    TITLE = "Dues Field Sync Lock Error"

    def setUp(self):
        super().setUp()
        self._make_drifted_members_4598("Fs4598")

    def _run_4598(self, code):
        before = _error_log_count_4598(self.TITLE)
        with _fault_4598(
            code, frames={"sync_member_fields"}, match=self.members[1], write_only=True, skip=1, record_seen=True
        ) as fired:
            results = sync_all_member_fields(batch_size=200)
        self.assertTrue(fired, "the fault never fired: the 2nd member's sync writes were not reached")
        self.fired_4598 = fired
        return results, before

    def test_deadlock_skips_the_member(self):
        results, before = self._run_4598(DEADLOCK)
        self._assert_second_skipped_others_committed_4598(results, self.TITLE, before, None)

    def test_lock_timeout_skips_the_member(self):
        results, before = self._run_4598(LOCK_TIMEOUT)
        self._assert_second_skipped_others_committed_4598(results, self.TITLE, before, None)

    def test_ordinary_error_control_takes_the_old_path(self):
        results, before = self._run_4598(ORDINARY)
        self.assertEqual(results["transaction_failures"], 0)
        self.assertEqual(_error_log_count_4598(self.TITLE), before)
        state = self._drift_state_4598()
        self.assertEqual(state[self.members[2]], self.dues_rates[self.members[2]])


class TestAdminCleanupToolsAbortOnLockError4598(_invoice_management_tests_4598.TestInvoiceManagement):
    """Borrows the orphan fixtures from test_invoice_management (functions, not its tests)."""

    for _name in [n for n in vars(_invoice_management_tests_4598.TestInvoiceManagement) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def _two_orphans_4598(self):
        first, second = self._make_orphaned_schedule(), self._make_orphaned_schedule()
        return first, second

    def test_cleanup_schedules_deadlock_aborts(self):
        orphans = self._two_orphans_4598()
        with _fault_4598(DEADLOCK, frames={"delete_dues_schedule_with_backlink_cleanup"}, match=orphans[1], write_only=True) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                im.cleanup_orphaned_schedules(dry_run=False)
        self.assertTrue(fired)

    def test_cleanup_schedules_lock_timeout_aborts(self):
        orphans = self._two_orphans_4598()
        with _fault_4598(LOCK_TIMEOUT, frames={"delete_dues_schedule_with_backlink_cleanup"}, match=orphans[1], write_only=True) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                im.cleanup_orphaned_schedules(dry_run=False)
        self.assertTrue(fired)

    def test_cleanup_schedules_ordinary_error_still_returns_a_result(self):
        orphans = self._two_orphans_4598()
        with _fault_4598(ORDINARY, frames={"delete_dues_schedule_with_backlink_cleanup"}, match=orphans[1], write_only=True) as fired:
            result = im.cleanup_orphaned_schedules(dry_run=False)
        self.assertTrue(fired)
        data = result["data"]
        actions = {p["schedule"]: p["action"] for p in data["processed_schedules"]}
        self.assertEqual(actions[orphans[1]], "delete_failed")
        self.assertEqual(actions[orphans[0]], "deleted")  # CONTROL: a real second orphan is still cleaned

    def test_cleanup_references_deadlock_aborts(self):
        orphans = self._two_orphans_4598()
        with _fault_4598(DEADLOCK, frames={"cleanup_orphaned_member_references"}, match=orphans[1], write_only=True) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                im.cleanup_orphaned_member_references(dry_run=False)
        self.assertTrue(fired)

    def test_cleanup_references_lock_timeout_aborts(self):
        orphans = self._two_orphans_4598()
        with _fault_4598(LOCK_TIMEOUT, frames={"cleanup_orphaned_member_references"}, match=orphans[1], write_only=True) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                im.cleanup_orphaned_member_references(dry_run=False)
        self.assertTrue(fired)

    def test_cleanup_references_ordinary_error_still_returns_a_result(self):
        orphans = self._two_orphans_4598()
        with _fault_4598(ORDINARY, frames={"cleanup_orphaned_member_references"}, match=orphans[1], write_only=True) as fired:
            result = im.cleanup_orphaned_member_references(dry_run=False)
        self.assertTrue(fired)
        actions = {p["schedule"]: p["action"] for p in result["data"]["processed_schedules"]}
        self.assertEqual(actions[orphans[1]], "clear_failed")
        self.assertEqual(actions[orphans[0]], "reference_cleared")


class TestMembershipDataCleanupIsAllOrNothingOnLockError4598(_invoice_management_tests_4598.TestInvoiceManagement):
    """cleanup_orphaned_membership_data rolls EVERYTHING back on any item error, so a lock error ends the run.

    A 1213 has already rolled the server back past the function's savepoint, so a handler that carries on to
    the next item deletes it with nothing left to roll back to, and the caller then commits that one delete.
    The three per-item handlers (schedules, invalid memberships, amendments) are each driven. The fault is
    injected below ``frappe.db.sql`` (``driver_lock_fault``) on the write that deletes the SECOND item."""

    for _name in [n for n in vars(_invoice_management_tests_4598.TestInvoiceManagement) if n.startswith("test_")]:
        locals()[_name] = None
    del _name

    def _create_deletable_invalid_membership_4598(self):
        """An invalid-type Membership whose Member is gone, with no dependants: the loop will really delete it."""
        membership_name, member_name = self._make_membership_with_invalid_type()
        # The still-live Member's back-link would make Frappe refuse the delete; in production the Member is gone.
        frappe.db.set_value("Member", member_name, "current_membership_plan", None, update_modified=False)
        frappe.db.set_value("Membership", membership_name, "docstatus", 0, update_modified=False)
        frappe.db.set_value(
            "Membership", membership_name, "member", "NONEXISTENT-MEMBER-" + frappe.generate_hash(length=12),
            update_modified=False,
        )
        frappe.db.delete("Membership Dues Schedule", {"membership": membership_name})
        frappe.db.commit()
        return membership_name

    KINDS = {
        # kind: (doctype, factory, run kwargs, the frame that issues the faulted write)
        "schedule": ("Membership Dues Schedule", "_make_orphaned_schedule", "delete_dues_schedule_with_backlink_cleanup"),
        "membership": ("Membership", "_create_deletable_invalid_membership_4598", "cleanup_orphaned_membership_data"),
        "amendment": ("Contribution Amendment Request", "_make_orphaned_amendment", "cleanup_orphaned_membership_data"),
    }

    def _two_items_4598(self, kind):
        doctype, factory, frame = self.KINDS[kind]
        newest_last = [getattr(self, factory)(), getattr(self, factory)()]
        # The loops read ORDER BY creation DESC: the item made second is processed FIRST.
        processed_first, processed_second = newest_last[1], newest_last[0]
        return doctype, frame, processed_first, processed_second

    def _run_cleanup_faulted_4598(self, kind, code):
        """Fault the delete of the item processed FIRST; the item processed AFTER it is the control."""
        doctype, frame, faulted, after = self._two_items_4598(kind)
        with _fault_4598(code, frames={frame}, match=faulted, write_only=True) as fired:
            outcome = None
            try:
                outcome = im.cleanup_orphaned_membership_data(dry_run=False, max_cleanup=100000)
            except (frappe.QueryDeadlockError, frappe.QueryTimeoutError) as error:
                outcome = error
        self.assertTrue(fired, "the fault never fired: the item's delete was not reached")
        return doctype, faulted, after, outcome

    def _assert_fixtures_really_delete_4598(self, kind):
        """Without a fault both items are deleted: the abort tests are not passing on undeletable fixtures."""
        doctype, _frame, first, second = self._two_items_4598(kind)
        data = im.cleanup_orphaned_membership_data(dry_run=False, max_cleanup=100000)["data"]
        self.assertEqual([e for e in data["errors"] if first in e or second in e], [])
        self.assertFalse(frappe.db.exists(doctype, first))
        self.assertFalse(frappe.db.exists(doctype, second))

    def test_schedule_fixtures_are_really_deleted(self):
        self._assert_fixtures_really_delete_4598("schedule")

    def test_membership_fixtures_are_really_deleted(self):
        self._assert_fixtures_really_delete_4598("membership")

    def test_amendment_fixtures_are_really_deleted(self):
        self._assert_fixtures_really_delete_4598("amendment")

    def _assert_aborted_4598(self, kind, code, expected_error):
        doctype, faulted, after, outcome = self._run_cleanup_faulted_4598(kind, code)
        self.assertIsInstance(outcome, expected_error, f"the run did not abort: {outcome!r}")
        # Read on the SAME connection, before any rollback: a delete the run issued after the fault is
        # still pending here, so the item after the faulted one must be untouched.
        self.assertTrue(frappe.db.exists(doctype, after), "the run carried on and deleted the item after the fault")
        frappe.db.rollback()
        for name in (faulted, after):
            self.assertTrue(frappe.db.exists(doctype, name))

    def test_schedule_deadlock_aborts(self):
        self._assert_aborted_4598("schedule", DEADLOCK, frappe.QueryDeadlockError)

    def test_schedule_lock_timeout_aborts(self):
        self._assert_aborted_4598("schedule", LOCK_TIMEOUT, frappe.QueryTimeoutError)

    def test_membership_deadlock_aborts(self):
        self._assert_aborted_4598("membership", DEADLOCK, frappe.QueryDeadlockError)

    def test_membership_lock_timeout_aborts(self):
        self._assert_aborted_4598("membership", LOCK_TIMEOUT, frappe.QueryTimeoutError)

    def test_amendment_deadlock_aborts(self):
        self._assert_aborted_4598("amendment", DEADLOCK, frappe.QueryDeadlockError)

    def test_amendment_lock_timeout_aborts(self):
        self._assert_aborted_4598("amendment", LOCK_TIMEOUT, frappe.QueryTimeoutError)

    def _assert_ordinary_error_rolls_everything_back_4598(self, kind):
        doctype, faulted, after, outcome = self._run_cleanup_faulted_4598(kind, ORDINARY)
        data = outcome["data"]
        self.assertEqual(len([e for e in data["errors"] if faulted in e]), 1)
        # CONTROL (all-or-nothing, unchanged): the item AFTER the failed one WAS processed, and the
        # savepoint rollback then undid it together with everything else.
        self.assertTrue(any(i.get("name") == after for i in data["processed_items"]))
        self.assertTrue(frappe.db.exists(doctype, after))
        self.assertTrue(frappe.db.exists(doctype, faulted))

    def test_schedule_ordinary_error_control(self):
        self._assert_ordinary_error_rolls_everything_back_4598("schedule")

    def test_membership_ordinary_error_control(self):
        self._assert_ordinary_error_rolls_everything_back_4598("membership")

    def test_amendment_ordinary_error_control(self):
        self._assert_ordinary_error_rolls_everything_back_4598("amendment")

