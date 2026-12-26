# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
#4147: a 1213/1205 on ONE member must fail that member, not commit past it and not end the run.

The member loop's handlers only re-raised a job timeout, so a lock error from Member ``on_update``
(re-raised since #4122) or from a read was logged, counted as one member's error, and the job went
on and COMMITTED half a member (1205) or ran on a dead transaction (1213). Ruling (maintainer,
2026-12-22, as #4432): roll that member back, log it (Error Log row, counted as failed) and
CONTINUE; earlier members stay committed per member (#2446). The inner handlers (template reads,
field sync) re-raise lock errors to the per-member handler; they must not swallow them locally.

Fault injection: ``driver_fault`` (tests/fixtures/driver_lock_fault.py) raises the real MariaDB
error below ``frappe.db.sql``, ONCE, so the first member to reach the faulted statement is the
victim (processing order is recorded, and the bystander is asserted to come AFTER it). Nothing in
the job is mocked.

Commit simulation: the test transaction must stay rollback-able, so ``frappe.db.commit`` is
replaced by ``SAVEPOINT sim_commit`` and ``frappe.db.rollback`` by ``ROLLBACK TO SAVEPOINT
sim_commit``; i.e. "committed" means "survives the job's own rollback". Each commit also snapshots
the schedules that exist at that moment.
"""

import json
from unittest.mock import patch

import frappe

from verenigingen.services.billing import dues_schedule_auto_creator as creator
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

DEADLOCK = 1213
LOCK_TIMEOUT = 1205
ORDINARY = 1064  # syntax error: resumable, keeps today's handled path
SYNC_ERROR_TITLE = "Auto-Creator Field Sync Error"
LOCK_LOG_TITLE = "Dues schedule auto-creation: lock error"
SAVEPOINT = "sim_commit"


def _is_select_4147(text):
    return text.lstrip().lower().startswith("select")


class _AutoCreatorFixture4147(EnhancedTestCase):
    first_names = ("Lock4147A", "Lock4147B")

    def setUp(self):
        super().setUp()
        self.members = []
        for first_name in self.first_names:
            member = self.create_test_member(
                first_name=first_name, last_name="Probe", birth_date="1975-09-09"
            )
            self.create_test_membership(member_name=member.name, membership_type_name="Regular Member")
            # The membership auto-creates a schedule; remove it so the member is "without a schedule".
            for name in frappe.get_all(
                "Membership Dues Schedule", filters={"member": member.name}, pluck="name"
            ):
                frappe.delete_doc("Membership Dues Schedule", name, force=True, ignore_permissions=True)
            self.members.append(member.name)

    def _schedules_of_4147(self, member):
        return frappe.get_all("Membership Dues Schedule", filters={"member": member}, pluck="name")

    def _run_job_4147(self, faults, run):
        """Run ``run()`` under ``faults`` (a list of driver_fault kwargs, all installed).

        Returns a dict: firings (one per fault), raised, snapshots (per commit), result, order (members
        in processing order)."""
        order, snapshots, events = [], [], []
        real_log_error = frappe.log_error

        def spy_log_error(*args, **kwargs):
            # Spy only (the real call runs): Error Log is MyISAM, so a rollback never removes a row and the
            # "log AFTER the rollback" rule can only be seen in the order of calls.
            if kwargs.get("title") == LOCK_LOG_TITLE:
                events.append("log")
            return real_log_error(*args, **kwargs)

        real_warn = creator._warn_if_ambiguous_membership_type

        def recording_warn(member, *args, **kwargs):
            order.append(getattr(member, "member_name", member))
            return real_warn(member, *args, **kwargs)

        def sim_commit(*args, **kwargs):
            snapshots.append({m: self._schedules_of_4147(m) for m in self.members})
            frappe.db.sql(f"SAVEPOINT {SAVEPOINT}")

        def sim_rollback(*args, **kwargs):
            events.append("rollback")
            frappe.db.sql(f"ROLLBACK TO SAVEPOINT {SAVEPOINT}")

        out = {"raised": None, "result": None, "snapshots": snapshots, "order": order, "events": events}
        frappe.db.sql(f"SAVEPOINT {SAVEPOINT}")
        with (
            patch.object(frappe.db, "commit", sim_commit),
            patch.object(frappe.db, "rollback", sim_rollback),
            patch.object(creator, "_warn_if_ambiguous_membership_type", recording_warn),
            patch.object(frappe, "log_error", spy_log_error),
        ):
            from contextlib import ExitStack

            with ExitStack() as stack:
                out["firings"] = [stack.enter_context(driver_fault(**kw)) for kw in faults]
                try:
                    out["result"] = run()
                except Exception as e:  # the type is asserted by the callers
                    out["raised"] = e
        return out

    def _run_auto_creator_4147(self, *faults):
        return self._run_job_4147(
            faults,
            lambda: creator.auto_create_missing_dues_schedules_enhanced(
                preview_mode=False, send_emails=False
            ),
        )

    def _run_selective_4147(self, *faults):
        return self._run_job_4147(
            faults, lambda: creator.create_dues_schedules_for_members(json.dumps(self.members))
        )

    def _lock_log_rows_4147(self, member=None):
        filters = {"method": LOCK_LOG_TITLE}
        if member:
            filters["error"] = ["like", f"%{member}%"]
        return frappe.db.count("Error Log", filters)

    def _assert_member_failed_run_continued_4147(self, out, fault_index=0):
        """The faulted (first) member has no schedule, nothing of it was committed, one log row names it,
        and the bystander processed AFTER it is created."""
        self.assertTrue(out["firings"][fault_index], "the injected fault never fired")
        self.assertIsNone(
            out["raised"], f"a lock error on one member must not end the run: {out['raised']!r}"
        )
        victim, bystander = out["order"][0], out["order"][1]
        self.assertEqual({victim, bystander}, set(self.members), "fixture: both members must be reached")
        self.assertEqual(self._schedules_of_4147(victim), [], "the faulted member kept a schedule")
        self.assertEqual(
            len(self._schedules_of_4147(bystander)), 1, "the member after the fault was not created"
        )
        self.assertFalse(
            any(snap[victim] for snap in out["snapshots"]), "half of the faulted member was committed"
        )
        self.assertEqual(
            self._lock_log_rows_4147(victim), 1, "expected one Error Log row for the faulted member"
        )
        result = out["result"]
        self.assertEqual((result["created_count"], result["error_count"]), (1, 1))
        self.assertEqual(out["events"], ["rollback", "log"], "the log must be written after the rollback")
        return victim, bystander

    def _set_template_4147(self):
        """Point the members' Membership Type(s) at a template THIS test owns.

        It used to pick an arbitrary ``is_template=1`` row off the site (#4715). A schedule's
        ``minimum_amount`` is copied from its TEMPLATE row, not from the type, so a leftover template with
        minimum 75 failed the bystander even with the type's minimum zeroed. The type's minimum is zeroed
        BEFORE the template is built, so the template's own minimum syncs to 0 and its rate satisfies it.
        The factory tracks the template, so the harness drain removes it."""
        membership_types = {
            frappe.db.get_value("Membership", {"member": member, "docstatus": 1}, "membership_type")
            for member in self.members
        }
        # The members agreed on an amount for the frequency of the type's own template. In another frequency
        # the job makes no schedule (#4903), so the new template keeps it.
        billing_frequency = frappe.db.get_value(
            "Membership Dues Schedule",
            frappe.db.get_value("Membership Type", sorted(membership_types)[0], "dues_schedule_template"),
            "billing_frequency",
        )
        for membership_type in membership_types:
            frappe.db.set_value("Membership Type", membership_type, "minimum_amount", 0)
        template = self.ensure_dues_schedule_template(
            f"Lock4147 Template {frappe.generate_hash(length=8)}",
            {
                "membership_type": sorted(membership_types)[0],
                "dues_rate": 25.0,
                "minimum_amount": 0,
                "billing_frequency": billing_frequency,
            },
        )
        for membership_type in membership_types:
            frappe.db.set_value("Membership Type", membership_type, "dues_schedule_template", template.name)
        return template.name

    # faults
    def _member_save_fault_4147(self, code):
        # The real Member.save() inside the field-sync step: its UPDATE on tabMember (the first member to get there).
        return dict(code=code, frames={"save"}, write_only=True, match="Lock4147")

    def _membership_type_read_fault_4147(self, code):
        return dict(code=code, match="FROM `tabMembership Type` WHERE")

    def _template_read_fault_4147(self, code, template, skip=0):
        """The ``skip``-th (0-based) read of the template: 0 = frequency and amount, 1 = minimum (#4903)."""
        return dict(
            code=code,
            skip=skip,
            predicate=lambda text, args: _is_select_4147(text)
            and "`tabMembership Dues Schedule`" in text
            and template in str(args),
        )


class TestAutoCreatorLockErrors4147(_AutoCreatorFixture4147):
    def test_member_save_lock_errors_fail_one_member_and_continue_deadlock(self):
        self._assert_member_failed_run_continued_4147(
            self._run_auto_creator_4147(self._member_save_fault_4147(DEADLOCK))
        )

    def test_member_save_lock_errors_fail_one_member_and_continue_lock_timeout(self):
        self._assert_member_failed_run_continued_4147(
            self._run_auto_creator_4147(self._member_save_fault_4147(LOCK_TIMEOUT))
        )

    def test_loop_body_lock_errors_fail_one_member_and_continue_deadlock(self):
        self._assert_member_failed_run_continued_4147(
            self._run_auto_creator_4147(self._membership_type_read_fault_4147(DEADLOCK))
        )

    def test_loop_body_lock_errors_fail_one_member_and_continue_lock_timeout(self):
        self._assert_member_failed_run_continued_4147(
            self._run_auto_creator_4147(self._membership_type_read_fault_4147(LOCK_TIMEOUT))
        )

    def test_billing_frequency_template_read_lock_errors_fail_one_member_and_continue_deadlock(self):
        template = self._set_template_4147()
        self._assert_member_failed_run_continued_4147(
            self._run_auto_creator_4147(self._template_read_fault_4147(DEADLOCK, template, skip=0))
        )

    def test_billing_frequency_template_read_lock_errors_fail_one_member_and_continue_lock_timeout(self):
        template = self._set_template_4147()
        self._assert_member_failed_run_continued_4147(
            self._run_auto_creator_4147(self._template_read_fault_4147(LOCK_TIMEOUT, template, skip=0))
        )

    def test_dues_rate_template_read_lock_errors_fail_one_member_and_continue_deadlock(self):
        """The SECOND template read (the minimum): fault only the second read of the first member."""
        template = self._set_template_4147()
        self._assert_member_failed_run_continued_4147(
            self._run_auto_creator_4147(self._template_read_fault_4147(DEADLOCK, template, skip=1))
        )

    def test_dues_rate_template_read_lock_errors_fail_one_member_and_continue_lock_timeout(self):
        """The SECOND template read (the minimum): fault only the second read of the first member."""
        template = self._set_template_4147()
        self._assert_member_failed_run_continued_4147(
            self._run_auto_creator_4147(self._template_read_fault_4147(LOCK_TIMEOUT, template, skip=1))
        )

    def test_the_scheduled_entry_point_completes_and_reports_the_failure(self):
        out = self._run_job_4147(
            [self._member_save_fault_4147(DEADLOCK)], creator.auto_create_missing_dues_schedules_scheduled
        )
        self.assertTrue(out["firings"][0], "the injected fault never fired")
        self.assertIsNone(out["raised"])
        self.assertEqual(out["result"]["errors"], 1)
        self.assertEqual(out["result"]["created"], 1)
        self.assertEqual(self._schedules_of_4147(out["order"][0]), [])

    def test_a_lock_error_on_the_log_write_does_not_end_the_run(self):
        log_write_fault = dict(
            code=DEADLOCK,
            persistent=True,
            write_only=True,
            predicate=lambda text, args: "`tabError Log`" in text,
        )
        out = self._run_auto_creator_4147(self._member_save_fault_4147(DEADLOCK), log_write_fault)
        self.assertTrue(out["firings"][0] and out["firings"][1], "both faults must fire")
        self.assertIsNone(out["raised"], f"a lock error on the log write ended the run: {out['raised']!r}")
        victim, bystander = out["order"][0], out["order"][1]
        self.assertEqual(self._schedules_of_4147(victim), [])
        self.assertEqual(len(self._schedules_of_4147(bystander)), 1)
        self.assertEqual(out["result"]["error_count"], 1)

    # -- ordinary errors keep today's handling --

    def test_ordinary_error_in_the_member_save_is_logged_and_the_job_continues(self):
        """Control: a 1064 keeps today's path: sync Error Log row (the app passes title and message swapped,
        so the label lands in `error`), no rollback, the member keeps its schedule, the bystander is created.
        """
        before = frappe.db.count("Error Log", {"error": SYNC_ERROR_TITLE})
        out = self._run_auto_creator_4147(self._member_save_fault_4147(ORDINARY))
        self.assertTrue(out["firings"][0], "the injected fault never fired")
        self.assertIsNone(out["raised"])
        self.assertEqual(out["result"]["created_count"], 2)
        for member in self.members:
            self.assertEqual(len(self._schedules_of_4147(member)), 1)
        self.assertGreater(frappe.db.count("Error Log", {"error": SYNC_ERROR_TITLE}), before)
        self.assertEqual(
            self._lock_log_rows_4147(), 0, "an ordinary error must not be logged as a lock error"
        )

    def test_ordinary_error_in_the_loop_body_is_reported_and_the_job_continues(self):
        out = self._run_auto_creator_4147(self._membership_type_read_fault_4147(ORDINARY))
        self.assertTrue(out["firings"][0], "the injected fault never fired")
        self.assertIsNone(out["raised"])
        self.assertEqual((out["result"]["error_count"], out["result"]["created_count"]), (1, 1))
        self.assertEqual(self._lock_log_rows_4147(), 0)

    def _ordinary_template_control_4147(self, skip):
        template = self._set_template_4147()
        out = self._run_auto_creator_4147(self._template_read_fault_4147(ORDINARY, template, skip=skip))
        self.assertTrue(out["firings"][0], "the injected fault never fired")
        self.assertIsNone(out["raised"])
        self.assertEqual((out["result"]["created_count"], out["result"]["error_count"]), (1, 1))
        self.assertEqual(self._lock_log_rows_4147(), 0)

    def test_ordinary_error_in_the_billing_frequency_template_read_keeps_its_behaviour(self):
        """Control for the first template read: a 1064 is an error of that member, not a lock error, and the
        run goes on. It was swallowed before #4903, and the amount of a year was billed every month."""
        self._ordinary_template_control_4147(skip=0)

    def test_ordinary_error_in_the_dues_rate_template_read_keeps_its_behaviour(self):
        """Control for the second template read."""
        self._ordinary_template_control_4147(skip=1)

    def test_a_full_run_creates_both_and_reports_them(self):
        """Control without a fault: both members get a schedule."""
        out = self._run_auto_creator_4147()
        for member in self.members:
            self.assertEqual(len(self._schedules_of_4147(member)), 1)
        self.assertEqual((out["result"]["created_count"], out["result"]["error_count"]), (2, 0))


class TestSelectiveCreatorLockErrors4147(_AutoCreatorFixture4147):
    def _assert_selective_continued_4147(self, out):
        self.assertTrue(out["firings"][0], "the injected fault never fired")
        self.assertIsNone(
            out["raised"], f"a lock error on one member must not end the run: {out['raised']!r}"
        )
        victim, bystander = self.members  # the selective loop runs in the order given
        self.assertEqual(self._schedules_of_4147(victim), [], "the faulted member kept a schedule")
        self.assertEqual(len(self._schedules_of_4147(bystander)), 1)
        self.assertFalse(
            any(snap[victim] for snap in out["snapshots"]), "half of the faulted member was committed"
        )
        self.assertEqual(out["events"], ["rollback", "log"], "the log must be written after the rollback")
        self.assertEqual(self._lock_log_rows_4147(victim), 1)
        self.assertEqual((out["result"]["created_count"], out["result"]["error_count"]), (1, 1))

    def test_loop_body_lock_errors_fail_one_member_and_continue_deadlock(self):
        self._assert_selective_continued_4147(
            self._run_selective_4147(self._membership_type_read_fault_4147(DEADLOCK))
        )

    def test_loop_body_lock_errors_fail_one_member_and_continue_lock_timeout(self):
        self._assert_selective_continued_4147(
            self._run_selective_4147(self._membership_type_read_fault_4147(LOCK_TIMEOUT))
        )

    def test_template_read_lock_errors_fail_one_member_and_continue_deadlock(self):
        template = self._set_template_4147()
        self._assert_selective_continued_4147(
            self._run_selective_4147(self._template_read_fault_4147(DEADLOCK, template))
        )

    def test_template_read_lock_errors_fail_one_member_and_continue_lock_timeout(self):
        template = self._set_template_4147()
        self._assert_selective_continued_4147(
            self._run_selective_4147(self._template_read_fault_4147(LOCK_TIMEOUT, template))
        )

    def test_ordinary_error_in_the_selective_loop_is_reported_and_the_run_continues(self):
        out = self._run_selective_4147(self._membership_type_read_fault_4147(ORDINARY))
        self.assertTrue(out["firings"][0], "the injected fault never fired")
        self.assertIsNone(out["raised"])
        self.assertEqual((out["result"]["error_count"], out["result"]["created_count"]), (1, 1))
        self.assertEqual(self._lock_log_rows_4147(), 0)

    def test_ordinary_error_in_the_selective_template_read_is_reported_and_the_run_continues(self):
        template = self._set_template_4147()
        out = self._run_selective_4147(self._template_read_fault_4147(ORDINARY, template))
        self.assertTrue(out["firings"][0], "the injected fault never fired")
        self.assertIsNone(out["raised"])
        self.assertEqual((out["result"]["created_count"], out["result"]["error_count"]), (1, 1))
        self.assertEqual(self._lock_log_rows_4147(), 0)
