# Copyright (c) 2026, Verenigingen and contributors
# See license.txt

"""
Chapter-scoped MembershipGoal calculations (#1516, #1530, #1531, #1533).

Member.current_chapter_display is an HTML-fieldtype field with no DB column;
any frappe.get_all/db.count filter naming it raises MySQLdb.OperationalError
unconditionally. Three sites in MembershipGoal.calculate_member_growth() and
calculate_new_members() used it to scope a goal to a chapter, so ANY
chapter-scoped "Member Count Growth" or "New Member Acquisition" goal crashed
on save/recalculation.

The real per-member chapter relation is the Chapter Member child table
(parent=chapter, member=Member.name, enabled, status). These tests build
real Members with real Chapter Member rows -- including a member of ANOTHER
chapter as a control, and a member active in BOTH chapters at once to prove
per-chapter counting doesn't silently pick one (the "pick first chapter"
wrong fix).

A follow-up review round (#1530, #1531) found two more bugs in the first fix:
"Membership Termination Request".status was filtered as "Completed", which
is not a valid Select option (the real terminal value is "Executed"), so
lost_members was always 0; and the chapter-scope helper was Active-only,
which -- because termination DISABLES a Chapter Member row (enabled=0,
status=Inactive) rather than deleting it -- silently excluded every
terminated member from both sides of member growth. Those tests use the
REAL termination flow (TerminationExecutionService, via
_terminate_member_from_chapter() below), not a hand-set status, per the
review's explicit requirement.

A second follow-up (#1533) found that the #1530/#1531 fix's "status !=
Pending" filter double-counts a member moved between chapters by staff
(remove from A + add to B, assign_member_to_chapter_with_cleanup): the removal
disables the source row (enabled=0) WITHOUT flipping status to
"Inactive" the way termination does -- so the source row stays
status="Active", enabled=0, and "status != Pending" still matched it,
counting the member as a new member of BOTH chapters and never as a loss
for the source. Maintainer ruling on #1533: a chapter attributes each
member to ONE chapter -- a move counts only for the destination; the
source drops the member (neither new nor lost there). These tests use the
REAL staff move (chapter.assign_member_to_chapter_with_cleanup) and
ChapterMembershipManager.leave_chapter, not a hand-set enabled/status
combination.
"""

from unittest.mock import patch

import frappe
from frappe.client import set_value as client_set_value
from frappe.utils import add_days, get_datetime, getdate, now, today
from rq.timeouts import JobTimeoutException

from verenigingen.services.chapter.chapter_membership_manager import ChapterMembershipManager
from verenigingen.services.termination import TerminationExecutionService
from verenigingen.tests.fixtures.driver_lock_fault import db_fault_below
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.chapter.chapter import assign_member_to_chapter_with_cleanup
from verenigingen.verenigingen.doctype.membership_goal.membership_goal import (
    MembershipGoal,
    update_all_goals,
)
from verenigingen.verenigingen.page.membership_analytics.membership_analytics import get_goals_progress


class TestMembershipGoalChapterScope(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.chapter_a = self.factory.create_chapter(chapter_name=f"MGChapterA-{self.uid}")
        self.chapter_b = self.factory.create_chapter(chapter_name=f"MGChapterB-{self.uid}")
        self.start_date = add_days(today(), -30)
        self.end_date = today()

    def _seat_chapter_member(self, chapter_name, member_name, status="Active", enabled=1):
        chapter_doc = frappe.get_doc("Chapter", chapter_name)
        chapter_doc.append(
            "members",
            {
                "member": member_name,
                "status": status,
                "enabled": enabled,
                "chapter_join_date": today(),
            },
        )
        chapter_doc.save()

    def _make_mg_member(self, **kwargs):
        kwargs.setdefault("email", f"mg-{self.uid}-{frappe.generate_hash(length=6)}@example.com")
        kwargs.setdefault("member_since", today())
        return self.factory.create_member(first_name="MGTest", last_name="Member", **kwargs)

    def _make_goal(self, goal_type, chapter):
        return frappe.get_doc(
            {
                "doctype": "Membership Goal",
                "goal_name": f"MG-{goal_type}-{chapter}-{self.uid}-{frappe.generate_hash(length=4)}",
                "goal_type": goal_type,
                "target_value": 10,
                "applies_to_all_chapters": 0,
                "chapter": chapter,
                "start_date": self.start_date,
                "end_date": self.end_date,
            }
        ).insert()

    def _new_goal_for_rates(self):
        """An UNSAVED Membership Goal for calculate_churn_rate()/
        calculate_retention_rate() -- both are global (non-chapter) counts
        that only read start_date/end_date, so no insert/validate is needed."""
        goal = frappe.new_doc("Membership Goal")
        goal.start_date = self.start_date
        goal.end_date = self.end_date
        return goal

    def _terminate_member_from_chapter(self, member_name, termination_date):
        """Run a REAL termination through TerminationExecutionService (not a
        hand-set status -- #1530 was found precisely because a prior fix
        trusted a status string instead of the real flow). This sets
        Membership Termination Request.status to whatever the service
        actually writes ("Executed"), disables the member's enabled Chapter
        Member row(s) (termination_integration.py::
        disable_chapter_memberships_safe: enabled=0, status="Inactive"), and
        moves Member.status to "Quit" (status_mapping["Voluntary"] in
        termination_integration.py::update_member_status_safe).
        """
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": member_name,
                "termination_type": "Voluntary",
                "termination_reason": "Test termination",
                "termination_date": termination_date,
                "requested_by": frappe.session.user,
                "request_date": today(),
                "status": "Approved",
                "approved_by": frappe.session.user,
                "approval_date": now(),
            }
        )
        request.insert()
        # No .submit(): Membership Termination Request's own DocType JSON has
        # no is_submittable, so a .submit() call here would be new
        # docstatus/submittable drift (caught by the pre-push
        # submittability-drift-validator ratchet) for no functional reason --
        # TerminationExecutionService._validate_preconditions only checks the
        # status SELECT field ("Approved"), never docstatus.
        #
        # Mocking frappe.db.begin/commit/rollback mirrors
        # test_termination_execution_service.py's own pattern: the service
        # manages its own savepoint/commit/rollback (Pattern 5 in CLAUDE.md),
        # which conflicts with EnhancedTestCase's transaction if allowed to
        # actually run mid-test.
        with patch("frappe.db.begin"), patch("frappe.db.commit"), patch("frappe.db.rollback"):
            result = TerminationExecutionService().execute(request)
        self.assertTrue(result, "Real termination execution must succeed")
        request.reload()
        return request

    def test_member_growth_does_not_crash_and_excludes_other_chapter(self):
        member_a = self._make_mg_member()
        self._seat_chapter_member(self.chapter_a.name, member_a.name, status="Active")

        # Control: a member of a DIFFERENT chapter, joined in the same
        # window, must NOT count towards chapter_a's goal.
        member_b = self._make_mg_member()
        self._seat_chapter_member(self.chapter_b.name, member_b.name, status="Active")

        goal = self._make_goal("Member Count Growth", self.chapter_a.name)

        self.assertEqual(goal.current_value, 1)

    def test_new_members_does_not_crash_and_excludes_other_chapter(self):
        member_a = self._make_mg_member()
        self._seat_chapter_member(self.chapter_a.name, member_a.name, status="Active")

        member_b = self._make_mg_member()
        self._seat_chapter_member(self.chapter_b.name, member_b.name, status="Active")

        goal = self._make_goal("New Member Acquisition", self.chapter_a.name)

        self.assertEqual(goal.current_value, 1)

    def test_pending_chapter_member_not_counted(self):
        """A Chapter Member row still at status="Pending" is a chapter
        join/switch request the chapter board has not yet approved -- the
        per-chapter analogue of the unscoped branch's own exclusion of
        Member.status == "Rejected" (a never-approved applicant was never
        acquired). This is NOT the same thing as "not yet Active": #1531
        established that an Inactive (terminated) row DOES count -- only
        Pending is excluded, because the chapter never approved it in the
        first place."""
        member = self._make_mg_member()
        self._seat_chapter_member(self.chapter_a.name, member.name, status="Pending")

        goal = self._make_goal("New Member Acquisition", self.chapter_a.name)

        self.assertEqual(goal.current_value, 0)

    def test_member_growth_counts_real_terminated_member_as_lost(self):
        """#1531: termination DISABLES the Chapter Member row (enabled=0,
        status="Inactive") rather than deleting it
        (termination_integration.py::disable_chapter_memberships_safe), so an
        Active-only chapter-membership list can never see the very member a
        lost-members query is trying to count. Uses the REAL termination
        flow (#1530's own bug -- an invalid "Completed" status filter --
        would otherwise mask this one: lost_members would read 0 for the
        wrong reason)."""
        old_since = add_days(self.start_date, -60)  # outside the goal window

        lost_member = self._make_mg_member(member_since=old_since)
        self._seat_chapter_member(self.chapter_a.name, lost_member.name, status="Active")
        self._terminate_member_from_chapter(lost_member.name, termination_date=today())

        # Control: a member terminated from a DIFFERENT chapter in the same
        # window must not count as lost for chapter_a's goal.
        foreign_lost = self._make_mg_member(member_since=old_since)
        self._seat_chapter_member(self.chapter_b.name, foreign_lost.name, status="Active")
        self._terminate_member_from_chapter(foreign_lost.name, termination_date=today())

        # Control: a chapter_a termination OUTSIDE the goal window must not
        # count.
        out_of_window_member = self._make_mg_member(member_since=old_since)
        self._seat_chapter_member(self.chapter_a.name, out_of_window_member.name, status="Active")
        self._terminate_member_from_chapter(
            out_of_window_member.name, termination_date=add_days(self.start_date, -5)
        )

        goal = self._make_goal("Member Count Growth", self.chapter_a.name)

        # member_since is outside the window for all three seeded members,
        # so new_members == 0 for each; only lost_member's in-window,
        # in-chapter termination should be counted -> net growth -1.
        self.assertEqual(goal.current_value, -1)

    def test_new_members_counts_member_who_joined_and_left_within_window(self):
        """#1531: a member who joined AND was terminated from the chapter
        within the same goal window must still count as a new member
        acquired -- their Chapter Member row is Inactive by the time the
        goal recalculates, so an Active-only list would miss them even
        though they plainly did join in the window."""
        member = self._make_mg_member(member_since=today())
        self._seat_chapter_member(self.chapter_a.name, member.name, status="Active")
        self._terminate_member_from_chapter(member.name, termination_date=today())

        goal = self._make_goal("New Member Acquisition", self.chapter_a.name)

        self.assertEqual(goal.current_value, 1)

    def test_member_in_multiple_chapters_counted_for_each(self):
        """A member with an active row in BOTH chapters must be counted by
        EACH chapter's own goal -- a pick-first-chapter implementation would
        miss it for whichever chapter didn't win the pick."""
        member = self._make_mg_member()
        self._seat_chapter_member(self.chapter_a.name, member.name, status="Active")
        self._seat_chapter_member(self.chapter_b.name, member.name, status="Active")

        goal_a = self._make_goal("New Member Acquisition", self.chapter_a.name)
        goal_b = self._make_goal("New Member Acquisition", self.chapter_b.name)

        self.assertEqual(goal_a.current_value, 1)
        self.assertEqual(goal_b.current_value, 1)

    def test_churn_rate_increases_after_real_termination(self):
        """#1530's invalid "Completed" status filter also affects
        calculate_churn_rate() (global, not chapter-scoped), so it silently
        read 0% churn regardless of real terminations. Compares BEFORE vs
        AFTER a real termination rather than an absolute value: churn_rate
        is a GLOBAL count, so an absolute expected value would be fragile
        against whatever else exists on the site. The direction is
        guaranteed regardless of any pre-existing site data: one real
        Executed termination both increases the numerator (churned) and
        decreases the denominator (total_members no longer counts the
        terminated member, whose status is no longer "Active"), so
        churn_rate strictly increases."""
        old_since = add_days(self.start_date, -10)
        self._make_mg_member(member_since=old_since, status="Active")  # keeps total_members >= 1 throughout
        terminated_member = self._make_mg_member(member_since=old_since, status="Active")

        goal = self._new_goal_for_rates()
        before = goal.calculate_churn_rate()

        self._terminate_member_from_chapter(terminated_member.name, termination_date=today())

        after = goal.calculate_churn_rate()
        self.assertGreater(after, before)

    def test_retention_rate_decreases_after_real_termination(self):
        """Same #1530 fix, calculate_retention_rate() side -- see
        test_churn_rate_increases_after_real_termination for why this
        compares before/after rather than an absolute value. Terminating one
        of >=2 pre-window members simultaneously raises the numerator's
        subtrahend (terminated) and lowers the denominator (start_members,
        since the terminated member's status is no longer "!= Quit"); the
        algebra (retention = (S-T)/S) makes the after-value strictly lower
        whenever S >= 2 AND before > 0.

        The `S >= 2` half is guaranteed by the two seeded members regardless
        of whatever else exists on the site -- but `before > 0` is NOT:
        calculate_retention_rate() clamps its result with max(0, ...), so if
        enough REAL terminations already exist site-wide in this exact
        window (leaked test data, or genuine production-like data on a
        shared site) to already floor `before` at 0, `after` cannot go any
        lower and assertLess would fail -- not because the #1530 fix is
        wrong, but because the site's pre-existing state left no room to
        observe a decrease. Assert that precondition explicitly, so that
        failure mode surfaces as a clear, actionable precondition failure
        instead of a confusing false "regression"."""
        old_since = add_days(self.start_date, -10)
        self._make_mg_member(
            member_since=old_since, status="Active"
        )  # keeps start_members >= 2 with the next
        terminated_member = self._make_mg_member(member_since=old_since, status="Active")

        goal = self._new_goal_for_rates()
        before = goal.calculate_retention_rate()
        self.assertGreater(
            before,
            0,
            "precondition: retention_rate is already clamped to 0 before this test's own "
            "termination -- too much pre-existing terminated/site data in this window to "
            "observe a decrease; not a #1530/#1531/#1533 regression",
        )

        self._terminate_member_from_chapter(terminated_member.name, termination_date=today())

        after = goal.calculate_retention_rate()
        self.assertLess(after, before)

    def test_transfer_attributes_member_to_destination_only(self):
        """#1533 (maintainer ruling): a chapter attributes each member to
        ONE chapter. A transfer counts only for the destination; the
        source drops the member (neither new nor lost there). Uses the REAL
        staff move (the "Assign Chapter" action, chapter.assign_member_to_
        chapter_with_cleanup), which disables the source row (enabled=0) WITHOUT
        touching its status (stays "Active") -- the exact same row shape a
        standalone leave_chapter() produces (see
        test_voluntary_leave_without_transfer_counts_nowhere)."""
        member = self._make_mg_member(member_since=today())
        self._seat_chapter_member(self.chapter_a.name, member.name, status="Active")

        result = assign_member_to_chapter_with_cleanup(member.name, self.chapter_b.name)
        self.assertTrue(result.get("success"), msg=result)

        # Confirm the real flow produces the documented row shape -- the
        # premise this fix depends on.
        source_row = frappe.db.get_value(
            "Chapter Member",
            {"member": member.name, "parent": self.chapter_a.name},
            ["status", "enabled"],
            as_dict=True,
        )
        self.assertEqual(source_row.status, "Active")
        self.assertEqual(source_row.enabled, 0)

        goal_source = self._make_goal("New Member Acquisition", self.chapter_a.name)
        goal_dest = self._make_goal("New Member Acquisition", self.chapter_b.name)

        self.assertEqual(
            goal_source.current_value, 0, "source chapter must NOT count the transferred-out member"
        )
        self.assertEqual(
            goal_dest.current_value, 1, "destination chapter must count the transfer as acquired"
        )

    def test_transfer_out_does_not_count_as_lost_but_termination_still_does(self):
        """Control: a transfer-out must not appear as a loss for the source
        chapter (no Membership Termination Request is ever created for a
        transfer), but a REAL termination in the SAME goal/chapter/window
        must still count as lost -- proving the fix distinguishes the two
        enabled=0 row shapes (transfer/leave vs termination) rather than
        excluding every disabled row (the #1531 regression this must not
        reintroduce)."""
        old_since = add_days(self.start_date, -60)  # outside the goal window

        transferred_member = self._make_mg_member(member_since=old_since)
        self._seat_chapter_member(self.chapter_a.name, transferred_member.name, status="Active")
        result = assign_member_to_chapter_with_cleanup(transferred_member.name, self.chapter_b.name)
        self.assertTrue(result.get("success"), msg=result)

        terminated_member = self._make_mg_member(member_since=old_since)
        self._seat_chapter_member(self.chapter_a.name, terminated_member.name, status="Active")
        self._terminate_member_from_chapter(terminated_member.name, termination_date=today())

        goal = self._make_goal("Member Count Growth", self.chapter_a.name)

        # member_since is outside the window for both seeded members, so
        # new_members == 0; the transfer contributes nothing (neither new
        # nor lost), and only the real termination counts as lost -> -1.
        self.assertEqual(goal.current_value, -1)

    def test_voluntary_leave_without_transfer_counts_nowhere(self):
        """A member who leaves chapter A but does NOT join any other
        chapter (stays a general Member) hits the exact same
        remove_member(permanent=False) code as a transfer's source side --
        ChapterMembershipManager.leave_chapter() called standalone, not
        through the staff move (assign_member_to_chapter_with_cleanup) -- producing the
        identical row shape (status unchanged, enabled disabled). Per the
        #1533 ruling this member ends up attributed NOWHERE: not lost for A
        (no termination was ever created) and not new anywhere else (no
        destination chapter exists to attribute them to)."""
        member = self._make_mg_member(member_since=today())
        self._seat_chapter_member(self.chapter_a.name, member.name, status="Active")

        result = ChapterMembershipManager.leave_chapter(
            member_id=member.name,
            chapter_name=self.chapter_a.name,
            leave_reason="Test voluntary leave",
        )
        self.assertTrue(result.get("success"), msg=result)

        row = frappe.db.get_value(
            "Chapter Member",
            {"member": member.name, "parent": self.chapter_a.name},
            ["status", "enabled"],
            as_dict=True,
        )
        self.assertEqual(row.status, "Active")
        self.assertEqual(row.enabled, 0)

        goal = self._make_goal("New Member Acquisition", self.chapter_a.name)
        self.assertEqual(goal.current_value, 0)


class TestUpdateAllGoals4640(EnhancedTestCase):
    """The daily scheduler job recalculates open goals and leaves Draft, Achieved and Missed ones alone.

    It never found a goal before #4640 (QueryBuilder added docstatus=1, which no Membership Goal has).
    """

    STALE = 987

    def _stale_goal_4640(self, status, start, end, goal_type="New Member Acquisition", target=1000000):
        """A real goal whose stored figures no longer match what a recalculation gives."""
        goal = frappe.get_doc(
            {
                "doctype": "Membership Goal",
                "goal_name": f"MG4640-{status}-{self.uid}",
                "goal_type": goal_type,
                "target_value": target,
                "start_date": add_days(today(), start),
                "end_date": add_days(today(), end),
            }
        ).insert()
        self.track_doc("Membership Goal", goal.name)
        # The state the job meets later on: time has passed since the last save.
        frappe.db.set_value("Membership Goal", goal.name, {"status": status, "current_value": self.STALE})
        return goal.name

    def _run_job_4640(self):
        with patch("frappe.db.commit"):  # Mock justified: keep the job's writes in the test transaction
            return update_all_goals()

    def _stored_4640(self, name):
        return frappe.db.get_value("Membership Goal", name, ["status", "current_value"])

    def test_job_recalculates_open_goals(self):
        goals = {
            self._stale_goal_4640("Active", 3650, 3660): "Active",
            self._stale_goal_4640("Active", -3, 3): "In Progress",
            self._stale_goal_4640("In Progress", -9, -5): "Missed",
        }
        self._run_job_4640()
        for name, expected in goals.items():
            status, value = self._stored_4640(name)
            self.assertEqual(status, expected)
            self.assertNotEqual(value, self.STALE, "the job did not recalculate an open goal")

    def test_job_leaves_closed_and_draft_goals_alone(self):
        goals = {self._stale_goal_4640(s, -9, -5): s for s in ("Draft", "Achieved", "Missed")}
        self._run_job_4640()
        for name, status in goals.items():
            self.assertEqual(self._stored_4640(name), (status, self.STALE))

    def test_job_does_not_rewrite_a_final_churn_goal(self):
        name = self._stale_goal_4640("Achieved", -9, -5, "Churn Reduction")
        modified = frappe.db.get_value("Membership Goal", name, "modified")
        self._run_job_4640()
        self.assertEqual(self._stored_4640(name), ("Achieved", self.STALE))
        self.assertEqual(frappe.db.get_value("Membership Goal", name, "modified"), modified)

    def test_job_closes_a_churn_goal_only_after_its_end_date(self):
        """Target 1000000%: any churn is below it, so only the dates decide."""
        goals = {
            self._stale_goal_4640("In Progress", -9, 3, "Churn Reduction"): "In Progress",
            self._stale_goal_4640("In Progress", -9, 0, "Churn Reduction"): "In Progress",
            self._stale_goal_4640("In Progress", -9, -1, "Churn Reduction"): "Achieved",
        }
        self._run_job_4640()
        for name, expected in goals.items():
            self.assertEqual(self._stored_4640(name)[0], expected)

    def test_job_rechecks_rate_goals_closed_before_their_period_was_over(self):
        """The old code closed them early. Zero churn is not 987, so a recalculation shows."""
        goals = {}
        for end, last_updated, expected in (
            (3, -4, "In Progress"),
            (-1, -4, "Achieved"),
            (-1, -1, "Achieved"),  # closed ON the end date is still too early
        ):
            name = self._stale_goal_4640("Achieved", -9, end, "Churn Reduction")
            frappe.db.set_value("Membership Goal", name, "last_updated", add_days(now(), last_updated))
            goals[name] = expected
        self._run_job_4640()
        for name, expected in goals.items():
            status, value = self._stored_4640(name)
            self.assertEqual(status, expected)
            self.assertNotEqual(value, self.STALE)

    def _three_open_goals_4734(self):
        names = [self._stale_goal_4640("In Progress", -3, 3) for _ in range(3)]
        for name in names:
            self._delete_error_logs_4734(name)  # goal names are reused after a rollback
            self.addCleanup(self._delete_error_logs_4734, name)
        # The goal to break must not be the last one the job reaches.
        return frappe.get_all("Membership Goal", filters={"name": ["in", names]}, pluck="name")

    @staticmethod
    def _delete_error_logs_4734(name):
        # Error Log is MyISAM: a rollback does not remove these rows.
        frappe.db.delete("Error Log", {"method": ["like", f"%{name}%"]})
        frappe.db.delete("Error Log", {"error": ["like", f"%Document: Membership Goal {name}%"]})

    def _goal_error_logs_4734(self, name):
        return frappe.get_all("Error Log", {"method": ["like", f"%{name}%"]}, ["method", "error"])

    def test_one_broken_goal_does_not_stop_or_inflate_the_run(self):
        broken, *others = self._three_open_goals_4734()
        frappe.db.set_value("Membership Goal", broken, "chapter", "Gone Chapter 4734")
        open_goals = frappe.db.count("Membership Goal", {"status": ["in", ["Active", "In Progress"]]})

        result = self._run_job_4640()

        self.assertIn(broken, result["failed"])
        self.assertEqual(result["updated"], open_goals - len(result["failed"]))
        self.assertEqual(self._stored_4640(broken), ("In Progress", self.STALE))
        for name in others:
            self.assertNotIn(name, result["failed"])
            self.assertNotEqual(self._stored_4640(name)[1], self.STALE)
        logs = self._goal_error_logs_4734(broken)
        self.assertEqual(len(logs), 1)
        self.assertIn("Gone Chapter 4734", logs[0].error)

    def test_a_calculation_error_does_not_stop_the_run(self):
        names = self._three_open_goals_4734()
        real = MembershipGoal.calculate_current_value

        def fail_for_first(goal):
            if goal.name == names[0]:
                raise ZeroDivisionError("calculation fails #4734")
            return real(goal)

        with patch.object(
            MembershipGoal, "calculate_current_value", autospec=True, side_effect=fail_for_first
        ):
            result = self._run_job_4640()

        self.assertEqual([n for n in result["failed"] if n in names], [names[0]])
        self.assertNotEqual(self._stored_4640(names[2])[1], self.STALE)
        self.assertIn("calculation fails #4734", self._goal_error_logs_4734(names[0])[0].error)

    def test_a_goal_that_fails_after_its_row_was_written_is_undone(self):
        names = self._three_open_goals_4734()
        with patch.object(
            MembershipGoal, "on_update", create=True, side_effect=frappe.ValidationError("late #4734")
        ):
            result = self._run_job_4640()
        self.assertTrue(set(names) <= set(result["failed"]))
        for name in names:
            self.assertEqual(self._stored_4640(name), ("In Progress", self.STALE))

    def test_lock_errors_and_job_timeouts_end_the_run(self):
        """The scheduler marks a run Failed only when the job raises."""
        name = self._three_open_goals_4734()[1]
        for code, error in ((1213, frappe.QueryDeadlockError), (1205, frappe.QueryTimeoutError)):
            with self.subTest(code=code):
                with db_fault_below({"update_all_goals"}, code, match=name) as fired:
                    with self.assertRaises(error):
                        self._run_job_4640()
                self.assertTrue(fired, "the injected lock error never fired")
        with patch.object(
            MembershipGoal, "calculate_current_value", side_effect=JobTimeoutException("300s")
        ) as calculation:
            with self.assertRaises(JobTimeoutException):
                self._run_job_4640()
        self.assertEqual(calculation.call_count, 1)
        self.assertEqual(self._goal_error_logs_4734(name), [])


class TestGoalScoring4734(EnhancedTestCase):
    """Churn succeeds at or below its target; churn and retention close only once the period is over."""

    RATE_METHOD = {
        "Churn Reduction": "calculate_churn_rate",
        "Retention Rate": "calculate_retention_rate",
        "Member Count Growth": "calculate_member_growth",
        "Revenue Growth": "calculate_revenue_growth",
        "New Member Acquisition": "calculate_new_members",
        "Chapter Expansion": "calculate_chapter_expansion",
    }
    # No member or termination on a test site falls in this period, except the ones made here.
    OLD_PERIOD = ("1950-01-01", "1950-12-31")

    def _goal_4734(self, goal_type, target, start, end):
        return frappe.get_doc(
            {
                "doctype": "Membership Goal",
                "goal_name": f"MG4734-{self.uid}-{frappe.generate_hash(length=4)}",
                "goal_type": goal_type,
                "target_value": target,
                "start_date": start,
                "end_date": end,
            }
        )

    def _scored_4734(self, goal_type, value, target, start=-9, end=-1):
        goal = self._goal_4734(goal_type, target, add_days(today(), start), add_days(today(), end))
        # Mock justified: the rates are site-wide counts; the scoring of a given value is under test.
        with patch.object(MembershipGoal, self.RATE_METHOD[goal_type], return_value=value):
            goal.update_achievement()
        return goal

    def _old_member_4734(self):
        return self.factory.create_member(
            first_name="MG4734",
            last_name="Member",
            email=f"mg4734-{self.uid}-{frappe.generate_hash(length=6)}@example.com",
            member_since="1940-01-01",
        )

    def _terminated_in_old_period_4734(self, member):
        frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": member.name,
                "termination_type": "Voluntary",
                "termination_reason": "Test termination",
                "termination_date": "1950-06-01",
                "requested_by": frappe.session.user,
                "request_date": today(),
                "status": "Executed",
            }
        ).insert()
        # What carrying it out does: the rates count from the date of leaving (#4938).
        frappe.db.set_value("Member", member.name, {"status": "Quit", "member_end_date": "1950-06-01"})

    def test_ended_churn_goal_is_scored_as_lower_is_better(self):
        for value, target, percentage, status in (
            (0, 5, 100, "Achieved"),
            (5, 5, 100, "Achieved"),
            (3, 5, 100, "Achieved"),
            (10, 5, 50, "Missed"),
            (5.01, 5, 99.8, "Missed"),
            (0, 0, 100, "Achieved"),
            (3, 0, 0, "Missed"),
            (0, -1, 0, "Missed"),
        ):
            with self.subTest(churn=value, target=target):
                goal = self._scored_4734("Churn Reduction", value, target)
                self.assertAlmostEqual(goal.achievement_percentage, percentage, places=1)
                self.assertEqual(goal.status, status)

    def test_ended_retention_goal_is_still_higher_is_better(self):
        self.assertEqual(self._scored_4734("Retention Rate", 95, 90).status, "Achieved")
        below = self._scored_4734("Retention Rate", 45, 90)
        self.assertEqual((below.achievement_percentage, below.status), (50, "Missed"))

    def test_a_rate_exactly_at_the_target_is_achieved(self):
        """The rate is a division: 3 of 125 members gives 2.4000000000000057, not 2.4 (#4938)."""
        for goal_type, value, target in (
            ("Churn Reduction", 100 - 122 / 125 * 100, 2.4),
            ("Retention Rate", 23 / 40 * 100, 57.5),
        ):
            with self.subTest(goal_type):
                goal = self._scored_4734(goal_type, value, target)
                self.assertEqual((goal.achievement_percentage, goal.status), (100, "Achieved"))

    def test_only_churn_and_retention_wait_for_the_end_of_the_period(self):
        for goal_type in self.RATE_METHOD:
            waits = goal_type in ("Churn Reduction", "Retention Rate")
            for end in (3, 0):  # the end date itself still counts
                with self.subTest(goal_type=goal_type, end=end):
                    goal = self._scored_4734(goal_type, 90, 90, end=end)
                    self.assertEqual(goal.achievement_percentage, 100)
                    self.assertEqual(goal.status, "In Progress" if waits else "Achieved")
            self.assertEqual(self._scored_4734(goal_type, 90, 90, end=-1).status, "Achieved")

    def test_churn_goal_from_real_members(self):
        """No mock: one stayer alone is 0% churn; one loss next to one stayer is above a 5% target."""
        self._old_member_4734()
        goal = self._goal_4734("Churn Reduction", 5, *self.OLD_PERIOD).insert()
        self.assertEqual((goal.current_value, goal.achievement_percentage), (0, 100))
        self.assertEqual(goal.status, "Achieved")

        self._terminated_in_old_period_4734(self._old_member_4734())
        goal.save()
        self.assertEqual((goal.current_value, goal.status), (0, "Achieved"), "a closed goal was rescored")

        goal.target_value = 4
        goal.save()
        self.assertGreater(goal.current_value, 5)
        self.assertEqual(goal.status, "Missed")

    def test_churn_goal_is_missed_when_every_member_left(self):
        """Without remaining members the rate has no denominator; that must not read as zero churn."""
        member = self._old_member_4734()
        self._terminated_in_old_period_4734(member)
        before = {"status": "Active", "member_since": ["<", self.OLD_PERIOD[0]]}
        self.assertEqual(frappe.db.count("Member", before), 0)

        goal = self._goal_4734("Churn Reduction", 5, *self.OLD_PERIOD).insert()
        self.assertEqual((goal.current_value, goal.status), (100, "Missed"))

    def _dashboard_4734(self, goal, value):
        """Status and current value that the page shows. Reading the page stores nothing (#4914)."""
        stored = self._figures_4734(goal)
        with patch.object(MembershipGoal, self.RATE_METHOD[goal.goal_type], return_value=value):
            rows = get_goals_progress(goal.goal_year)
        self.assertEqual(self._figures_4734(goal), stored)
        row = next(r for r in rows if r.name == goal.name)
        return row.status, row.current_value

    def _inserted_4734(self, goal_type, value, target, end):
        goal = self._goal_4734(goal_type, target, add_days(today(), -9), add_days(today(), end))
        with patch.object(MembershipGoal, self.RATE_METHOD[goal_type], return_value=value):
            goal.insert()
        return goal

    def test_dashboard_does_not_close_a_running_rate_goal(self):
        for goal_type in ("Churn Reduction", "Retention Rate"):
            with self.subTest(goal_type=goal_type):
                goal = self._inserted_4734(goal_type, 90, 90, end=3)
                self.assertEqual(self._dashboard_4734(goal, 90), ("In Progress", 90))

    def test_dashboard_keeps_the_final_status_of_an_ended_rate_goal(self):
        """Someone can be registered as left after the period, which changes the rate; not the final status."""
        for goal_type, drifted in (("Churn Reduction", 99), ("Retention Rate", 10)):
            with self.subTest(goal_type=goal_type):
                goal = self._inserted_4734(goal_type, 90, 90, end=-1)
                self.assertEqual(goal.status, "Achieved")
                self.assertEqual(self._dashboard_4734(goal, drifted), ("Achieved", 90))

    def test_dashboard_rechecks_a_rate_goal_achieved_before_its_end_date(self):
        """Stored by the old code: Achieved while running, so it is not a final status."""
        goal = self._inserted_4734("Retention Rate", 90, 90, end=-1)
        frappe.db.set_value("Membership Goal", goal.name, "last_updated", add_days(now(), -4))
        self.assertEqual(self._dashboard_4734(goal, 10), ("Missed", 10))

    FIGURES = ("status", "current_value", "achievement_percentage", "last_updated")

    def _figures_4734(self, goal):
        return frappe.db.get_value("Membership Goal", goal.name, self.FIGURES)

    def _edit_4734(self, goal, value, **changes):
        """Save as the dashboard's Edit dialog does, which sends every field it shows, dates as text."""
        shown = ("goal_name", "goal_type", "target_value", "goal_year", "description")
        values = {field: goal.get(field) for field in shown}
        values |= {"start_date": str(getdate(goal.start_date)), "end_date": str(getdate(goal.end_date))}
        with patch.object(MembershipGoal, "calculate_current_value", return_value=value):
            client_set_value("Membership Goal", goal.name, frappe.as_json(values | changes))
        return self._figures_4734(goal)

    def test_editing_the_text_of_a_closed_rate_goal_does_not_rescore_it(self):
        for goal_type, drifted in (("Churn Reduction", 99), ("Retention Rate", 10)):
            with self.subTest(goal_type=goal_type):
                goal = self._inserted_4734(goal_type, 90, 90, end=-1)
                closed = self._figures_4734(goal)
                self.assertEqual(closed[0], "Achieved")
                self.assertEqual(self._edit_4734(goal, drifted, description="new text"), closed)
                # Status and figures are computed: sending them does not change a closed goal either.
                self.assertEqual(self._edit_4734(goal, drifted, status="Active", current_value=1), closed)
                measured = frappe.db.get_value("Membership Goal", goal.name, "last_updated")
                self._edit_4734(goal, drifted, last_updated=add_days(now(), 5))
                self.assertEqual(frappe.db.get_value("Membership Goal", goal.name, "last_updated"), measured)

    def test_changing_a_scoring_field_of_a_closed_rate_goal_rescores_it(self):
        chapter = self.factory.create_chapter(chapter_name=f"MG4734-{self.uid}").name
        for changes in (
            {"goal_type": "Retention Rate", "target_value": 200},
            {"goal_type": "Retention Rate"},
            {"target_value": 80},
            {"start_date": add_days(today(), -8)},
            {"end_date": add_days(today(), -2)},
            {"applies_to_all_chapters": 0},
            {"chapter": chapter},
            {"applies_to_all_types": 0},
            {"membership_type": self.ensure_membership_type("MG4734 Type").name},
        ):
            with self.subTest(changes=changes):
                goal = self._inserted_4734("Churn Reduction", 90, 90, end=-1)
                self.assertEqual(self._edit_4734(goal, 99, **changes)[1], 99)

    def test_a_running_rate_goal_is_rescored_on_every_save(self):
        goal = self._inserted_4734("Churn Reduction", 90, 90, end=3)
        self.assertEqual(self._edit_4734(goal, 99, description="new text")[:2], ("In Progress", 99))

    def test_an_achieved_growth_goal_stays_achieved_on_every_path(self):
        """The figures are still refreshed; only the status is final."""
        for goal_type in set(self.RATE_METHOD) - {"Churn Reduction", "Retention Rate"}:
            for end in (3, -1):
                with self.subTest(goal_type=goal_type, end=end):
                    goal = self._inserted_4734(goal_type, 95, 90, end=end)
                    self.assertEqual(goal.status, "Achieved")
                    self.assertEqual(self._dashboard_4734(goal, 10), ("Achieved", 10))
                    self.assertEqual(self._edit_4734(goal, 20, description="new text")[:2], ("Achieved", 20))
                    with patch("frappe.db.commit"):  # Mock justified: keep the job in the test transaction
                        update_all_goals()
                    self.assertEqual(self._figures_4734(goal)[0], "Achieved")

                    reopened = self._edit_4734(goal, 20, target_value=100)
                    self.assertEqual(reopened[0], "In Progress" if end > 0 else "Missed")

    def test_a_growth_goal_is_final_once_achieved_or_ended(self):
        missed = self._inserted_4734("New Member Acquisition", 10, 90, end=-1)
        self.assertEqual(missed.status, "Missed")
        self.assertEqual(self._edit_4734(missed, 95, description="new text")[0], "Missed")
        self.assertEqual(self._edit_4734(missed, 95, target_value=80)[0], "Achieved")

        running = self._inserted_4734("New Member Acquisition", 10, 90, end=3)
        self.assertEqual(self._edit_4734(running, 10, status="Achieved")[0], "In Progress")

    def test_a_closed_goal_can_still_be_set_to_draft(self):
        for goal_type in ("Churn Reduction", "New Member Acquisition"):
            goal = self._inserted_4734(goal_type, 90, 90, end=-1)
            self.assertEqual(self._edit_4734(goal, 90, status="Draft")[0], "Draft")

    def test_a_rate_goal_closed_on_its_end_date_is_not_final(self):
        goal = self._inserted_4734("Churn Reduction", 90, 90, end=-1)
        for days, final in ((-1, False), (0, True)):
            goal.last_updated = get_datetime(add_days(now(), days))
            self.assertIs(goal.has_final_status(), final)
