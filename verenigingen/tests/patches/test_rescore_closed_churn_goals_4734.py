"""#4734: closed churn goals get the status that belongs to their stored churn and target."""

from unittest.mock import patch

import frappe
from frappe.modules import patch_handler
from frappe.utils import add_days, now, today

from verenigingen.patches.v2_2 import rescore_closed_churn_goals_4734 as rescore_patch
from verenigingen.setup import patch_fragments
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.doctype.membership_goal.membership_goal import MembershipGoal

FIELDS = ["current_value", "achievement_percentage", "status", "last_updated", "modified"]


class TestRescoreClosedChurnGoals4734(EnhancedTestCase):
    def _old_goal(self, value, target, percentage, status, end=-3, closed=-1, goal_type="Churn Reduction"):
        """A goal as the old scoring left it: ``closed`` is the day (from today) of its last calculation."""
        goal = frappe.get_doc(
            {
                "doctype": "Membership Goal",
                "goal_name": f"MG4734P-{self.uid}-{frappe.generate_hash(length=4)}",
                "goal_type": goal_type,
                "target_value": target,
                "start_date": add_days(today(), -9),
                "end_date": add_days(today(), end),
            }
        ).insert()
        self.track_doc("Membership Goal", goal.name)
        stored = {"current_value": value, "achievement_percentage": percentage, "status": status}
        frappe.db.set_value(
            "Membership Goal", goal.name, {**stored, "last_updated": add_days(now(), closed)}
        )
        return goal.name

    def _run(self):
        recount = AssertionError("the patch recounted members")
        with patch.object(MembershipGoal, "calculate_current_value", side_effect=recount):
            rescore_patch.execute()

    def _row(self, name):
        return frappe.db.get_value("Membership Goal", name, FIELDS, as_dict=True)

    def test_closed_churn_goals_are_rescored_from_their_stored_figures(self):
        goals = {
            self._old_goal(10, 5, 200, "Achieved"): (50, "Missed"),
            self._old_goal(0, 5, 0, "Missed"): (100, "Achieved"),
            self._old_goal(3, 5, 60, "Missed"): (100, "Achieved"),
            self._old_goal(0, 0, 0, "Missed"): (100, "Achieved"),
            self._old_goal(5, 5, 100, "Achieved"): (100, "Achieved"),
        }
        before = {name: self._row(name) for name in goals}
        for _run in ("first", "second"):
            self._run()
            for name, (percentage, status) in goals.items():
                expected = {**before[name], "achievement_percentage": percentage, "status": status}
                self.assertEqual(self._row(name), expected)

    def test_other_goals_are_left_alone(self):
        names = [
            self._old_goal(10, 5, 200, "Achieved", end=3),  # running: the daily job rechecks it
            self._old_goal(10, 5, 200, "Achieved", closed=-4),  # closed early: the daily job rechecks it
            self._old_goal(10, 5, 200, "Draft"),
            self._old_goal(10, 5, 200, "In Progress"),
            self._old_goal(10, 5, 150, "Achieved", goal_type="Retention Rate"),  # 200% if it were rescored
            self._old_goal(0, 5, 100, "Achieved", goal_type="Member Count Growth"),
        ]
        before = [self._row(name) for name in names]
        self._run()
        self.assertEqual([self._row(name) for name in names], before)

    def test_the_patch_is_registered(self):
        patch_fragments.install()
        self.assertIn(rescore_patch.__name__, patch_handler.get_patches_from_app("verenigingen"))
