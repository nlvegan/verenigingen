"""#2768 batch 2: analytics counts, the dues-coverage report and the chapter e-mail segments must count a
Chapter Member row as a CURRENT membership iff ``enabled = 1 AND status != 'Pending'`` (#1531/#1533/#1536).

Active and suspended (Inactive) rows count; a Pending applicant and the enabled=0 row left by
``remove_member(permanent=False)`` do not. Every row comes from a REAL writer (request_to_join, the Member
suspend writer, remove_member, a plain add); every assertion has an Active control row to find.
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

SINCE_2768B2 = "2002-03-04"  # a member_since no other fixture uses
STATES = ("active", "pending", "suspended", "removed")
COUNTED = ("active", "suspended")


class TestChapterMemberReads2768B2(EnhancedTestCase):
    def _member_in_state(self, chapter, state):
        from verenigingen.events.subscribers.member_subscribers import _update_chapter_membership_status

        member = self.create_test_member(
            first_name="Ana",
            last_name="Reads",
            email=f"ana2768b2-{state}-{frappe.generate_hash()[:8]}@test.invalid",
        )
        member.db_set({"accepts_optional_communications": 1, "member_since": SINCE_2768B2})
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        if state == "pending":
            chapter_doc.member_manager.request_to_join(member.name, notify=False)
        else:
            chapter_doc.append("members", {"member": member.name, "enabled": 1})
            chapter_doc.save()
        if state == "suspended":
            _update_chapter_membership_status(member, "Suspended")
        if state == "removed":
            frappe.get_doc("Chapter", chapter.name).member_manager.remove_member(
                member.name, permanent=False, notify=False
            )
        row = frappe.db.get_value(
            "Chapter Member", {"parent": chapter.name, "member": member.name}, ["enabled", "status"], as_dict=True
        )
        expected = {"active": (1, "Active"), "pending": (1, "Pending"), "suspended": (1, "Inactive"), "removed": (0, "Active")}
        self.assertEqual((row.enabled, row.status), expected[state], "fixture: " + state)
        return frappe.get_doc("Member", member.name)

    def _chapter_with_all_states(self):
        chapter = self.ensure_test_chapter(f"Rd2768b2{frappe.generate_hash()[:6]}")
        members = {s: self._member_in_state(chapter, s) for s in STATES}
        # A second suspended member: the buggy readers each count exactly 2 of {active, suspended, removed}
        # by different routes, so the expected total (3) must not coincide with any wrong answer.
        self._member_in_state(chapter, "suspended")
        return chapter, members

    def _assert_counts_exactly_current(self, found_names, members, what):
        for state, member in members.items():
            self.assertEqual(member.name in found_names, state in COUNTED, f"{what}: {state}")

    def test_analytics_chapter_filter_selects_current_members(self):
        from verenigingen.verenigingen.page.membership_analytics.membership_analytics import (
            build_filter_conditions,
        )

        chapter, members = self._chapter_with_all_states()
        conditions, params = build_filter_conditions({"chapter": chapter.name})
        found = frappe.db.sql_list(f"SELECT m.name FROM `tabMember` m WHERE 1=1 {conditions}", params)
        self._assert_counts_exactly_current(set(found), members, "analytics chapter filter")

    def test_analytics_chapter_segmentation_counts_current_members(self):
        from verenigingen.verenigingen.page.membership_analytics.membership_analytics import (
            get_chapter_segmentation,
        )

        chapter, members = self._chapter_with_all_states()
        row = next((r for r in get_chapter_segmentation(2002, "") if r["name"] == chapter.name), None)
        self.assertEqual(row["total_members"] if row else 0, len(COUNTED) + 1)

    def test_analytics_chapter_breakdown_counts_current_members(self):
        from verenigingen.verenigingen.page.membership_analytics.membership_analytics import (
            get_volunteer_participation_by_chapter,
        )

        chapter, members = self._chapter_with_all_states()
        rows = get_volunteer_participation_by_chapter(2002, "")
        row = next((r for r in rows if r["chapter"] == chapter.name), None)
        self.assertEqual(row["total_members"] if row else 0, len(COUNTED) + 1)

    def test_dues_coverage_chapter_filter_selects_current_members(self):
        from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
            membership_dues_coverage_analysis as report,
        )

        chapter, members = self._chapter_with_all_states()
        found = {r["member"] for r in report.get_data({"chapter": chapter.name})}
        self._assert_counts_exactly_current(found, members, "dues coverage chapter filter")

    def test_chapter_email_segments_count_current_members(self):
        from verenigingen.email.simplified_email_manager import SimplifiedEmailManager

        chapter, members = self._chapter_with_all_states()
        result = SimplifiedEmailManager(frappe.get_doc("Chapter", chapter.name)).send_to_chapter_segment(chapter.name, "all", test_mode=True)
        self.assertEqual(result["recipients_count"], len(COUNTED) + 1)
        preview = SimplifiedEmailManager(frappe.get_doc("Chapter", chapter.name)).get_segment_preview(chapter.name, "all")
        sample = {r["email"] for r in preview["sample_recipients"]}
        self._assert_counts_exactly_current(
            {m.name for m in members.values() if m.email in sample}, members, "email preview sample"
        )
