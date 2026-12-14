"""#3177: test_membership_type_change must not leave Dues Schedules or Amendment Requests behind.

Through the real flow (the module's own approve test, run as a throwaway probe), compare the
row NAMES of the affected doctypes before and after it finishes. The approve test applies a
type change, which commits, so the per-test rollback cannot reach what it built: the dues
schedule templates that ``Membership Type.after_insert`` makes for each type, and the
Contribution Amendment Request itself, were never tracked and so never drained.

Cost Center and the class-level Chapter are deliberately NOT watched: those are the Chapter
side-row defect (#2209) and the untracked class-level Chapter (#3427 / #1342), tracked there.
"""

import io
import unittest

import frappe

import verenigingen.tests.member.test_membership_type_change as type_change_module

WATCHED_3177 = ("Membership Dues Schedule", "Contribution Amendment Request")


def _row_names_3177():
    return {dt: set(frappe.get_all(dt, pluck="name")) for dt in WATCHED_3177}


class TestMembershipTypeChangeLeaves3177(unittest.TestCase):
    def test_applied_type_change_leaves_no_schedules_or_requests(self):
        class ApplyProbe(type_change_module.TestMembershipTypeChange):
            pass

        before = _row_names_3177()
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
            unittest.TestSuite([ApplyProbe("test_approve_membership_type_change")])
        )
        self.assertTrue(result.wasSuccessful(), stream.getvalue())
        after = _row_names_3177()
        leaked = {dt: sorted(after[dt] - before[dt]) for dt in WATCHED_3177 if after[dt] - before[dt]}
        self.assertEqual(leaked, {}, "the type-change test left committed rows behind")
