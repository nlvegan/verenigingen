# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
#4147: the dues-schedule auto-creator must let a 1213/1205 escape its per-member handlers.

The member loop's field-sync handler (``except Exception as sync_error``) and its outer
``except Exception`` only re-raised a job timeout, so a lock error from Member ``on_update``
(re-raised since #4122) or from a read was logged, counted as one member's error, and the job
went on and COMMITTED: a Member whose later hooks never ran (1205) or a dead transaction (1213).
Rule (#3002, #4017/#4074/#4121): re-raise ``NON_RESUMABLE_DB_ERRORS`` ahead of the broad handler.
The standing 1205-swallow ruling (#4329) is for best-effort alert writes only; a Member save is
not one, so 1205 propagates here too.

Fault injection: ``driver_fault`` (tests/fixtures/driver_lock_fault.py) raises the real MariaDB
error below ``frappe.db.sql``; nothing in the job is mocked. ``frappe.db.commit`` is replaced
by a recorder that does not commit, so the test transaction stays rollback-able and the
"nothing was committed after the fault" claim can be checked. Members, memberships and
templates are real rows.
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
        self.victim = self.members[0]
        self.bystander = self.members[1]

    def _schedules_of_4147(self, member):
        return frappe.get_all("Membership Dues Schedule", filters={"member": member}, pluck="name")

    def _run_job_4147(self, fault_kwargs, run):
        """Run ``run()`` under a driver fault; returns (firings, raised, commit_snapshots, result).

        Commits are recorded, not performed; each snapshot is {member: [schedule names]} at that moment."""
        snapshots = []
        raised = result = None
        with (
            patch.object(
                frappe.db,
                "commit",
                side_effect=lambda *a, **k: snapshots.append(
                    {m: self._schedules_of_4147(m) for m in self.members}
                ),
            ),
            driver_fault(**fault_kwargs) as firings,
        ):
            try:
                result = run()
            except Exception as e:  # the type is asserted by the callers
                raised = e
        return firings, raised, snapshots, result

    def _run_auto_creator_4147(self, fault_kwargs):
        return self._run_job_4147(
            fault_kwargs,
            lambda: creator.auto_create_missing_dues_schedules_enhanced(
                preview_mode=False, send_emails=False
            ),
        )

    def _assert_escapes_4147(self, code, error_class, firings, raised, snapshots):
        self.assertTrue(firings, "the injected fault never fired")
        self.assertIsInstance(raised, error_class, f"{code} was swallowed by the loop: {raised!r}")
        self.assertFalse(
            any(snap[self.victim] for snap in snapshots),
            "the faulted member's schedule was committed after the lock error",
        )

    def _assert_continues_4147(self, firings, raised, result):
        self.assertTrue(firings, "the injected fault never fired")
        self.assertIsNone(raised, f"an ordinary error must not abort the job: {raised!r}")
        self.assertIn(self.bystander, [s["member"] for s in result["created_schedules"]])
        self.assertTrue(self._schedules_of_4147(self.bystander))

    def _membership_type_read_fault_4147(self, code):
        # frappe.get_doc("Membership Type") is read by the loop body itself, i.e. the OUTER handler.
        return dict(code=code, match="FROM `tabMembership Type` WHERE")

    def _set_template_4147(self):
        template = frappe.get_all(
            "Membership Dues Schedule", filters={"is_template": 1}, pluck="name", limit=1
        )
        self.assertTrue(template, "fixture: no template schedule on the site")
        for member in self.members:
            membership_type = frappe.db.get_value(
                "Membership", {"member": member, "docstatus": 1}, "membership_type"
            )
            frappe.db.set_value("Membership Type", membership_type, "dues_schedule_template", template[0])
        return template[0]


class TestAutoCreatorLockErrors4147(_AutoCreatorFixture4147):
    def _member_save_fault_4147(self, code):
        # Only the real Member.save() inside the field-sync step: its UPDATE on tabMember for the victim.
        return dict(code=code, frames={"save"}, write_only=True, match=self.victim)

    # -- field-sync handler (member_doc.save()) --

    def test_deadlock_in_the_member_save_escapes_the_sync_handler(self):
        out = self._run_auto_creator_4147(self._member_save_fault_4147(DEADLOCK))
        self._assert_escapes_4147(DEADLOCK, frappe.QueryDeadlockError, out[0], out[1], out[2])

    def test_lock_timeout_in_the_member_save_escapes_the_sync_handler(self):
        out = self._run_auto_creator_4147(self._member_save_fault_4147(LOCK_TIMEOUT))
        self._assert_escapes_4147(LOCK_TIMEOUT, frappe.QueryTimeoutError, out[0], out[1], out[2])

    def test_ordinary_error_in_the_member_save_is_logged_and_the_job_continues(self):
        """Control: a 1064 keeps today's path: an Error Log row (the app passes title and message swapped, so the label lands in `error`), the job goes on, the bystander is created."""
        before = frappe.db.count("Error Log", {"error": SYNC_ERROR_TITLE})
        firings, raised, _, result = self._run_auto_creator_4147(self._member_save_fault_4147(ORDINARY))
        self._assert_continues_4147(firings, raised, result)
        self.assertGreater(frappe.db.count("Error Log", {"error": SYNC_ERROR_TITLE}), before)

    # -- outer handler --

    def test_deadlock_in_the_loop_body_escapes_the_outer_handler(self):
        out = self._run_auto_creator_4147(self._membership_type_read_fault_4147(DEADLOCK))
        self.assertTrue(out[0], "the injected fault never fired")
        self.assertIsInstance(
            out[1], frappe.QueryDeadlockError, f"swallowed by the outer handler: {out[1]!r}"
        )

    def test_lock_timeout_in_the_loop_body_escapes_the_outer_handler(self):
        out = self._run_auto_creator_4147(self._membership_type_read_fault_4147(LOCK_TIMEOUT))
        self.assertTrue(out[0], "the injected fault never fired")
        self.assertIsInstance(out[1], frappe.QueryTimeoutError, f"swallowed by the outer handler: {out[1]!r}")

    def test_ordinary_error_in_the_loop_body_is_reported_and_the_job_continues(self):
        """Control: a 1064 on the first Membership Type read becomes that member's error; the other member is created."""
        firings, raised, _, result = self._run_auto_creator_4147(
            self._membership_type_read_fault_4147(ORDINARY)
        )
        self.assertTrue(firings, "the injected fault never fired")
        self.assertIsNone(raised)
        self.assertEqual(result["error_count"], 1)
        self.assertEqual(result["created_count"], 1)

    # -- template-read handlers --

    def _template_read_fault_4147(self, code, template):
        return dict(
            code=code,
            predicate=lambda text, args: text.lstrip().lower().startswith("select")
            and "`tabMembership Dues Schedule`" in text
            and template in str(args),
        )

    def test_deadlock_in_the_template_read_escapes(self):
        template = self._set_template_4147()
        out = self._run_auto_creator_4147(self._template_read_fault_4147(DEADLOCK, template))
        self.assertTrue(out[0], "the injected fault never fired")
        self.assertIsInstance(
            out[1], frappe.QueryDeadlockError, f"swallowed by a template handler: {out[1]!r}"
        )

    def test_lock_timeout_in_the_template_read_escapes(self):
        template = self._set_template_4147()
        out = self._run_auto_creator_4147(self._template_read_fault_4147(LOCK_TIMEOUT, template))
        self.assertTrue(out[0], "the injected fault never fired")
        self.assertIsInstance(
            out[1], frappe.QueryTimeoutError, f"swallowed by a template handler: {out[1]!r}"
        )

    def test_the_scheduled_entry_point_propagates_a_lock_error(self):
        """The whole scheduled job, not only the enhanced function it wraps."""
        out = self._run_job_4147(
            self._member_save_fault_4147(DEADLOCK), creator.auto_create_missing_dues_schedules_scheduled
        )
        self._assert_escapes_4147(DEADLOCK, frappe.QueryDeadlockError, out[0], out[1], out[2])

    def test_a_full_run_creates_both_and_reports_them(self):
        """Control without a fault: both members get a schedule."""
        with patch.object(frappe.db, "commit"):
            result = creator.auto_create_missing_dues_schedules_enhanced(
                preview_mode=False, send_emails=False
            )
        for member in self.members:
            self.assertEqual(len(self._schedules_of_4147(member)), 1)
            self.assertIn(member, [s["member"] for s in result["created_schedules"]])


class TestSelectiveCreatorLockErrors4147(_AutoCreatorFixture4147):
    def _run_selective_4147(self, fault_kwargs):
        return self._run_job_4147(
            fault_kwargs, lambda: creator.create_dues_schedules_for_members(json.dumps(self.members))
        )

    def test_deadlock_in_the_selective_loop_escapes(self):
        out = self._run_selective_4147(self._membership_type_read_fault_4147(DEADLOCK))
        self.assertTrue(out[0], "the injected fault never fired")
        self.assertIsInstance(
            out[1], frappe.QueryDeadlockError, f"swallowed by the selective loop: {out[1]!r}"
        )

    def test_lock_timeout_in_the_selective_loop_escapes(self):
        out = self._run_selective_4147(self._membership_type_read_fault_4147(LOCK_TIMEOUT))
        self.assertTrue(out[0], "the injected fault never fired")
        self.assertIsInstance(
            out[1], frappe.QueryTimeoutError, f"swallowed by the selective loop: {out[1]!r}"
        )

    def test_ordinary_error_in_the_selective_loop_is_reported_and_the_run_continues(self):
        firings, raised, _, result = self._run_selective_4147(self._membership_type_read_fault_4147(ORDINARY))
        self.assertTrue(firings, "the injected fault never fired")
        self.assertIsNone(raised)
        self.assertEqual(result["error_count"], 1)
        self.assertEqual(result["created_count"], 1)

    def test_deadlock_in_the_selective_template_read_escapes(self):
        template = self._set_template_4147()
        out = self._run_selective_4147(
            dict(
                code=DEADLOCK,
                predicate=lambda text, args: text.lstrip().lower().startswith("select")
                and "`tabMembership Dues Schedule`" in text
                and template in str(args),
            )
        )
        self.assertTrue(out[0], "the injected fault never fired")
        self.assertIsInstance(
            out[1], frappe.QueryDeadlockError, f"swallowed by a template handler: {out[1]!r}"
        )
