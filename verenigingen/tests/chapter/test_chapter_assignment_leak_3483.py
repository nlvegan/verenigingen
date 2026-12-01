"""#3483: the comprehensive chapter-assignment class must not leave "Test Chapter N" behind.

`backend/comprehensive/test_chapter_assignment_comprehensive.py` inserted fixed-name chapters
("Test Chapter 1".."3", postal ranges that all contain 1234) and never removed them. Each chapter's
cost center is created under the Verenigingen Settings company of the moment, so in a CI shard where that
was `_Test Company 2` the leftovers carried a `... - _TC2` cost center. Every later approval of an
applicant in postal code 1234AB was placed in them too, and its invoice (company `_Test Company`) died with
"Cost Center: Test Chapter 3 - Chapter - _TC2 does not belong to the Company: _Test Company".

Driven through the leaker's own lifecycle (`setUpClass`, then its class cleanups), not a fabricated
chapter. Probe shortcut, stated: the settings company is pointed at `_Test Company 2` with set_single_value
(uncommitted) to stand in for whichever earlier module left it there in the failing shard.
"""

import unittest

import frappe

OTHER_COMPANY = "_Test Company 2"


class TestChapterAssignmentClassLeavesNothing(unittest.TestCase):
    def setUp(self):
        if not frappe.db.exists("Company", OTHER_COMPANY):
            self.skipTest(f"{OTHER_COMPANY} is absent on this site")
        self.addCleanup(frappe.db.rollback)

    def test_chapters_and_their_cost_centers_are_gone_after_the_class_finishes(self):
        from verenigingen.tests.backend.comprehensive.test_chapter_assignment_comprehensive import (
            TestChapterAssignmentComprehensive as Leaker,
        )

        frappe.db.set_single_value("Verenigingen Settings", "company", OTHER_COMPANY)
        Leaker.setUpClass()
        chapters = list(Leaker.test_chapters)
        cost_centers = [frappe.db.get_value("Chapter", c, "cost_center") for c in chapters]

        # Control: the leak is real while the class runs (chapters exist, their cost centers belong to
        # the other company), so "gone afterwards" below is about the cleanup and not an empty fixture.
        self.assertEqual(len(chapters), 3)
        for chapter, cost_center in zip(chapters, cost_centers, strict=True):
            self.assertTrue(frappe.db.exists("Chapter", chapter), chapter)
            self.assertEqual(frappe.db.get_value("Cost Center", cost_center, "company"), OTHER_COMPANY)

        # A real Volunteer for a seeded member, as the board-membership tests create: it links the member
        # and blocks its deletion, so the cleanup must remove it first.
        member = frappe.get_doc("Member", Leaker.test_members[0])
        volunteer = frappe.get_doc(
            {
                "doctype": "Volunteer",
                "member": member.name,
                "volunteer_name": member.full_name or member.name,
                "status": "Active",
            }
        ).insert()
        members = list(Leaker.test_members)
        self.assertEqual(len(members), 5)

        Leaker.doClassCleanups()

        for name in members:
            self.assertFalse(frappe.db.exists("Member", name), f"{name} leaked")
        self.assertFalse(frappe.db.exists("Volunteer", volunteer.name), f"{volunteer.name} leaked")

        for chapter, cost_center in zip(chapters, cost_centers, strict=True):
            self.assertFalse(frappe.db.exists("Chapter", chapter), f"{chapter} leaked")
            self.assertFalse(frappe.db.exists("Cost Center", cost_center), f"{cost_center} leaked")
