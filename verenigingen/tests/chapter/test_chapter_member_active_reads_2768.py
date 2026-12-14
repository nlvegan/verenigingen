"""#2768: reads that mean "is a CURRENT member of this chapter" need enabled=1 AND status != 'Pending'.

The rule is Membership Goal._chapter_member_names' (#1531/#1533/#1536): a suspended (Inactive) row still
counts until the member is terminated; a Pending row and an enabled=0 row do not. Filtering on Active
would drop every REACTIVATED member, because unsuspend never flips the row back (#3714).

The rows are left in their state by the REAL writers, not by a db.set_value shortcut:
request_to_join (enabled=1/Pending), the Member suspend writer (enabled=1/Inactive),
remove_member(permanent=False) (enabled=0/Active) and a plain add (enabled=1/Active).
A control row (Active) is asserted in every test so each assertion has a real row to find.
"""

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

SINCE_2768 = "2001-02-03"  # a member_since no other fixture uses, so the goal window isolates our rows


class TestChapterMemberActiveReads2768(EnhancedTestCase):
    def _chapter_member_2768(self, state):
        from verenigingen.events.subscribers.member_subscribers import _update_chapter_membership_status

        chapter = self.ensure_test_chapter(f"Act2768{state}{frappe.generate_hash()[:6]}")
        member = self.create_test_member(
            first_name="Act", last_name="Reads", email=f"act2768-{state}-{frappe.generate_hash()[:8]}@test.invalid"
        )
        member.db_set({"accepts_optional_communications": 1, "member_since": SINCE_2768})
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
        expected = {
            "active": (1, "Active"),
            "pending": (1, "Pending"),
            "suspended": (1, "Inactive"),
            "removed": (0, "Active"),
        }[state]
        self.assertEqual((row.enabled, row.status), expected, "fixture: " + state)
        return chapter, frappe.get_doc("Member", member.name)

    def _member_in_chapter_2768(self, chapter, state):
        from verenigingen.events.subscribers.member_subscribers import _update_chapter_membership_status

        member = self.create_test_member(
            first_name="Act", last_name="Reads", email=f"act2768-{state}-{frappe.generate_hash()[:8]}@test.invalid"
        )
        member.db_set("accepts_optional_communications", 1)
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        if state == "pending":
            chapter_doc.member_manager.request_to_join(member.name, notify=False)
        else:
            chapter_doc.append("members", {"member": member.name, "enabled": 1})
            chapter_doc.save()
        if state == "suspended":
            _update_chapter_membership_status(member, "Suspended")
        return frappe.get_doc("Member", member.name)

    def _each_state_2768(self, states, check):
        """check(chapter, member) -> bool 'counted as a current member' (Active and suspended count)."""
        for state in states:
            chapter, member = self._chapter_member_2768(state)
            self.assertEqual(check(chapter, member), state in ("active", "suspended"), state)

    def test_volunteer_skills_member_ids_exclude_pending(self):
        from verenigingen.templates.pages.volunteer.skills import get_chapter_member_ids

        self._each_state_2768(
            ("active", "pending", "suspended"),
            lambda chapter, member: member.name in get_chapter_member_ids([chapter.name]),
        )

    def test_member_portal_activity_names_exclude_pending(self):
        from verenigingen.templates.pages.member_portal import get_member_activity

        def named(chapter, member):
            return any(chapter.name in a["description"] for a in get_member_activity(member.name))

        self._each_state_2768(("active", "pending", "suspended"), named)

    def test_member_email_sync_adds_to_chapter_group_unless_pending(self):
        from verenigingen.email.email_group_sync import sync_member_on_change

        def in_group(chapter, member):
            title = f"{chapter.name} - All Members"
            group = frappe.get_doc({"doctype": "Email Group", "title": title}).insert()
            sync_member_on_change(member)
            return bool(frappe.db.exists("Email Group Member", {"email_group": group.name, "email": member.email}))

        self._each_state_2768(("active", "pending", "suspended"), in_group)

    def test_email_sync_removes_a_pending_member_from_the_chapter_group(self):
        from verenigingen.email.email_group_sync import add_to_email_group, sync_member_on_change

        chapter, member = self._chapter_member_2768("pending")
        group = frappe.get_doc({"doctype": "Email Group", "title": f"{chapter.name} - All Members"}).insert()
        add_to_email_group(member.email, group.name)
        sync_member_on_change(member)
        self.assertFalse(frappe.db.exists("Email Group Member", {"email_group": group.name, "email": member.email}))

    def test_manual_sync_keeps_active_and_suspended_and_removes_pending(self):
        """sync_email_groups_manually is the LIVE path (scheduler + admin button); sync_member_on_change is
        unwired (hooks/doc_events.py "DELIBERATELY NOT RESTORED")."""
        from verenigingen.email.email_group_sync import add_to_email_group, sync_email_groups_manually

        chapter, active = self._chapter_member_2768("active")
        group_title = f"{chapter.name} - All Members"
        group = frappe.get_doc({"doctype": "Email Group", "title": group_title}).insert()
        pending = self._member_in_chapter_2768(chapter, "pending")
        suspended = self._member_in_chapter_2768(chapter, "suspended")
        add_to_email_group(pending.email, group.name)  # a stale entry the sync must remove
        sync_email_groups_manually()
        in_group = {
            m: bool(frappe.db.exists("Email Group Member", {"email_group": group.name, "email": m.email}))
            for m in (active, pending, suspended)
        }
        self.assertEqual(
            (in_group[active], in_group[pending], in_group[suspended]), (True, False, True), in_group
        )

    def test_goal_chapter_expansion_counts_suspended_not_pending(self):
        def expansion(chapter, member):
            goal = frappe.new_doc("Membership Goal")
            goal.start_date, goal.end_date = SINCE_2768, add_days(SINCE_2768, 1)
            frappe.db.sql(  # keep the window to THIS member: earlier loop iterations share SINCE_2768
                "UPDATE `tabMember` SET member_since = NULL WHERE member_since = %s AND name != %s",
                (SINCE_2768, member.name),
            )
            return goal.calculate_chapter_expansion() == 1

        self._each_state_2768(("active", "pending", "suspended"), expansion)

    def test_get_member_chapters_active_only_excludes_pending_and_removed(self):
        from verenigingen.utils.member_utils import get_member_chapters

        self._each_state_2768(
            ("active", "pending", "suspended", "removed"),
            lambda chapter, member: chapter.name in get_member_chapters(member.name, active_only=True),
        )
