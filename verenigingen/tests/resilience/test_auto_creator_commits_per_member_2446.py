# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""
#2446 item 2: the dues-schedule auto-creator must commit per member and let a job timeout out.

``auto_create_missing_dues_schedules_scheduled`` runs from the daily scheduler (RQ ``default``
queue, 300 s timeout). Its member loop committed once at the end, and its ``except Exception``
swallowed ``JobTimeoutException`` (RQ raises it once), so a timeout landing in the loop was
counted as one member's error and the job ran on past its timeout. Fixed the way #2359 fixed
the invoice chunks: re-raise the timeout, and commit after every member so the schedules
created before it survive ``execute_job``'s rollback.

Instrument, stated: ``frappe.db.commit`` is replaced by a recorder that does NOT commit (the
test transaction must stay rollback-able) and snapshots the schedules that exist at that
moment. The timeout is injected at ``secure_document_operation`` (the insert) for the SECOND
of the two fixture members only, after its real insert; the first goes through untouched.
"""

from unittest.mock import patch

import frappe
from rq.timeouts import JobTimeoutException

from verenigingen.services.billing import dues_schedule_auto_creator as creator
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestAutoCreatorCommitsPerMember(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.members = []
        for first_name in ("Creator2446A", "Creator2446B"):
            member = self.create_test_member(first_name=first_name, last_name="Probe", birth_date="1975-09-09")
            self.create_test_membership(member_name=member.name, membership_type_name="Regular Member")
            # The membership auto-creates a schedule; remove it so the member is "without a schedule".
            for name in frappe.get_all("Membership Dues Schedule", filters={"member": member.name}, pluck="name"):
                frappe.delete_doc("Membership Dues Schedule", name, force=True, ignore_permissions=True)
            self.members.append(member.name)

    def _schedule_names_of(self, member):
        return set(frappe.get_all("Membership Dues Schedule", filters={"member": member}, pluck="name"))

    def _run(self, timeout_on_second):
        """Run the creator; returns (first_member, second_member, snapshots, raised)."""
        real = creator.secure_document_operation
        inserted = []

        def secure(*args, **kwargs):
            doc = kwargs["doc"]
            if doc.member in self.members:
                inserted.append(doc.member)
                if timeout_on_second and len(inserted) == 2:
                    # Time out AFTER the real insert, so the in-flight member has half-built
                    # state in the session that a wrong 'commit in a finally' would persist.
                    real(*args, **kwargs)
                    raise JobTimeoutException("t")
            return real(*args, **kwargs)

        snapshots = []
        raised = None
        with patch.object(creator, "secure_document_operation", secure), patch.object(
            frappe.db,
            "commit",
            side_effect=lambda *a, **k: snapshots.append(
                {m: self._schedule_names_of(m) for m in self.members}
            ),
        ):
            try:
                creator.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)
            except JobTimeoutException as e:
                raised = e
        self.assertEqual(len(inserted), 2, "fixture: both members must be reached")
        return inserted[0], snapshots, raised

    def test_a_job_timeout_in_the_loop_propagates(self):
        _, _, raised = self._run(timeout_on_second=True)
        self.assertIsNotNone(raised, "the loop's except Exception swallowed the job timeout")

    def test_the_first_member_is_committed_before_a_later_member_times_out(self):
        first, snapshots, _ = self._run(timeout_on_second=True)
        self.assertTrue(self._schedule_names_of(first), "fixture: the first member must have got a schedule")
        self.assertTrue(
            any(snap[first] for snap in snapshots),
            "no commit was issued after the first schedule was created; the timeout rollback takes it",
        )

    def test_the_member_that_timed_out_is_not_committed(self):
        """Control for the wrong fix 'commit in a finally': the in-flight member must roll back."""
        first, snapshots, _ = self._run(timeout_on_second=True)
        second = next(m for m in self.members if m != first)
        self.assertFalse(
            any(snap[second] for snap in snapshots), "the timed-out member's schedule was committed"
        )

    def _run_with_timeout_at(self, target_patch):
        raised = None
        with target_patch, patch.object(frappe.db, "commit"):
            try:
                creator.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)
            except JobTimeoutException as e:
                raised = e
        return raised

    def test_a_job_timeout_in_the_member_sync_step_propagates(self):
        """The sync handler logs and continues on any Exception; a timeout must still escape it."""
        from verenigingen.services.member.history import member_fee_change_history_service as svc

        def timing_out_service():
            raise JobTimeoutException("t")

        raised = self._run_with_timeout_at(
            patch.object(svc, "get_member_fee_change_history_service", timing_out_service)
        )
        self.assertIsNotNone(raised, "the member-sync handler swallowed the job timeout")

    def test_a_job_timeout_in_the_template_read_propagates(self):
        """The template-read handlers used to `pass` on any Exception."""
        template = frappe.get_all("Membership Dues Schedule", filters={"is_template": 1}, pluck="name", limit=1)
        self.assertTrue(template, "fixture: no template schedule on the site")
        for member in self.members:
            membership_type = frappe.db.get_value("Membership", {"member": member, "docstatus": 1}, "membership_type")
            frappe.db.set_value("Membership Type", membership_type, "dues_schedule_template", template[0])

        def timing_out_rate(_template):
            raise JobTimeoutException("t")

        raised = self._run_with_timeout_at(patch.object(creator, "_get_template_dues_rate", timing_out_rate))
        self.assertIsNotNone(raised, "a template-read handler swallowed the job timeout")

    def test_a_full_run_creates_both_and_reports_them(self):
        """Control: without a timeout both members get a schedule and the result accounting is unchanged."""
        with patch.object(frappe.db, "commit"):
            result = creator.auto_create_missing_dues_schedules_enhanced(preview_mode=False, send_emails=False)
        for member in self.members:
            self.assertEqual(len(self._schedule_names_of(member)), 1)
            self.assertIn(member, [s["member"] for s in result["created_schedules"]])
