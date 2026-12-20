"""#2471 / #3250: a Volunteer delete is refused while a Chapter Board Member row names it, so a
test teardown has to vacate the seats BEFORE it deletes the Volunteer.

``VereningingenTestCase`` drains tracked docs in reverse creation order with the Chapters last.
Once the refusal exists the Volunteer's delete fails, the Chapter is then link-blocked by that
Volunteer, and BOTH leak onto the site; a later module's chapter suggestion (match on city) picks the
leaked Chapter (seen in the merge queue as ``test_approval_reviewer_chapter_attribution_2943``).

The probe runs a throwaway case through a committing production call (``request_to_join``) and compares
ROW NAMES before and after. ``EnhancedTestCase`` already vacates (``_drain_tracked_documents``).
"""

import io
import unittest
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.region_fixtures import ensure_test_region
from verenigingen.tests.utils.base import VereningingenTestCase

WATCHED_2471 = ("Chapter", "Volunteer")


def _names_2471():
    names = {dt: set(frappe.get_all(dt, pluck="name")) for dt in WATCHED_2471}
    names["Chapter Board Member"] = set(frappe.get_all("Chapter Board Member", pluck="name"))
    return names


def _seat_and_commit_2471(case):
    chapter = case.create_test_chapter(chapter_name=f"Seat2471 Chapter {frappe.generate_hash(length=6)}")
    board_member = case.create_test_member(email=f"seat2471.{frappe.generate_hash(length=6)}@test.invalid")
    volunteer = case.create_test_volunteer(member_name=board_member.name)
    role_name = f"Seat2471Role{frappe.generate_hash(length=6)}"
    case.create_test_chapter_role(role_name=role_name)
    case.add_board_member_to_chapter(chapter, volunteer, role_name, email=board_member.email)
    applicant = case.create_test_member(email=f"seat2471.a.{frappe.generate_hash(length=6)}@test.invalid")
    result = chapter.member_manager.request_to_join(applicant.name, notify=False)
    case.assertTrue(result["success"], result)
    # The premise of the probe: the seat is committed, so the teardown's rollback cannot take it.
    case.assertTrue(frappe.db.exists("Chapter Board Member", {"parent": chapter.name, "volunteer": volunteer.name}))
    return chapter


def _probe_class_2471():
    """Built on demand, not at module level: the runner would otherwise also run them bare."""

    class SeatProbeBase2471(VereningingenTestCase):
        def test_seat_then_commit(self):
            _seat_and_commit_2471(self)

    return SeatProbeBase2471


class TestDrainVacatesBoardSeats2471(unittest.TestCase):
    def _leaked(self, probe_cls):
        stream = io.StringIO()
        ensure_test_region()
        before = _names_2471()
        # Mock justified: CI has no RQ workers, this bench does; see test_chapter_volunteer_side_rows_leak_2209.
        with patch("frappe.enqueue"):
            result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
                unittest.defaultTestLoader.loadTestsFromTestCase(probe_cls)
            )
        self.assertTrue(result.wasSuccessful(), stream.getvalue())
        after = _names_2471()
        class_chapter = getattr(probe_cls, "_test_chapter_name", None)  # setUpClass's own, not this test's
        leaked = {dt: sorted(n for n in after[dt] - before[dt] if n != class_chapter) for dt in after}
        return {dt: names for dt, names in leaked.items() if names}

    def test_base_case_leaves_no_seated_volunteer_or_chapter(self):
        self.assertEqual(self._leaked(_probe_class_2471()), {})
