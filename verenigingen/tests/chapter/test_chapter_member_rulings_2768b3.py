"""#2768 batch 3: the maintainer rulings of 2026-12-03 on the five Chapter Member reads batch 2 left open.

1. A chapter's board MAY see a Pending applicant of that chapter (disabled rows do not count).
2. The join guard (request_to_join): Pending blocks as awaiting approval; a current membership blocks; a
   current membership blocks. (The "suspended member is refused" check is deferred to the PR that adds a
   real suspend/reinstate writer; until then it would falsely block reinstated members.)
3. The dues dashboard INCLUDES Pending applicants.
4. members_without_chapter lists a member whose only row is Pending.
5. Termination analytics / compliance report count a termination under the chapter(s) the member belonged
   to WHEN IT RAN, read from Member.chapter_membership_history (the Chapter Member row is disabled by then).

Every Chapter Member row comes from a REAL writer (request_to_join, a plain add, remove_member). Probe shortcut, stated: for item 5 the termination is run through the real chapter writer
``disable_chapter_memberships_safe`` (what DisableChapterMembershipsOperation calls) with the request's
termination_date, not through the whole execution service, and the request's status is then set to
"Executed" with ``db.set_value``.
"""

import frappe
from frappe.utils import add_days, now, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

STATES = ("active", "pending", "suspended", "removed")
EXPECTED_ROW = {"active": (1, "Active"), "pending": (1, "Pending"), "suspended": (1, "Inactive"), "removed": (0, "Active")}


class TestChapterMemberRulings2768B3(EnhancedTestCase):
    def _member_in_state_2768b3(self, chapter_name, state):
        member = self.create_test_member(
            first_name="Rul",
            last_name=state,
            email=f"rul2768b3-{state}-{frappe.generate_hash()[:8]}@test.invalid",
        )
        chapter_doc = frappe.get_doc("Chapter", chapter_name)
        if state == "pending":
            chapter_doc.member_manager.request_to_join(member.name, notify=False)
        else:
            chapter_doc.append("members", {"member": member.name, "enabled": 1})
            chapter_doc.save()
        if state == "suspended":
            # Probe shortcut, stated: no live writer produces an enabled Inactive row on suspension (the
            # old subscriber is unreachable, #2768); the row state is set directly. The reads under test
            # only care that such a row counts as a current membership.
            frappe.db.set_value(
                "Chapter Member", {"parent": chapter_name, "member": member.name}, "status", "Inactive"
            )
        if state == "removed":
            frappe.get_doc("Chapter", chapter_name).member_manager.remove_member(
                member.name, permanent=False, notify=False
            )
        row = frappe.db.get_value(
            "Chapter Member", {"parent": chapter_name, "member": member.name}, ["enabled", "status"], as_dict=True
        )
        self.assertEqual((row.enabled, row.status), EXPECTED_ROW[state], "fixture: " + state)
        return frappe.get_doc("Member", member.name)

    def _chapter_with_states_2768b3(self):
        chapter = self.ensure_test_chapter(f"Rl2768b3{frappe.generate_hash()[:6]}")
        return chapter, {s: self._member_in_state_2768b3(chapter.name, s) for s in STATES}

    # ---- ruling 1 -------------------------------------------------------------------------------
    def test_board_sees_pending_applicant_but_not_a_disabled_row(self):
        from verenigingen.services.chapter.chapter_permission_service import ChapterPermissionService

        chapter, members = self._chapter_with_states_2768b3()
        board = self.create_test_board_member(chapter.name)
        other_chapter = self.ensure_test_chapter(f"Rl2768b3o{frappe.generate_hash()[:6]}")
        elsewhere = self._member_in_state_2768b3(other_chapter.name, "active")
        service = ChapterPermissionService()
        seen = {s: service._has_shared_chapter_access(board.member, m.name) for s, m in members.items()}
        self.assertEqual(seen, {"active": True, "pending": True, "suspended": True, "removed": False})
        self.assertFalse(service._has_shared_chapter_access(board.member, elsewhere.name), "other chapter")

    # ---- ruling 2 (the live guard, request_to_join; the uncalled validator was deleted) --------
    def test_join_request_refusals_follow_the_member_row_state(self):
        chapter, members = self._chapter_with_states_2768b3()
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        before = {
            s: frappe.db.get_value(
                "Chapter Member", {"parent": chapter.name, "member": m.name}, ["enabled", "status"], as_dict=True
            )
            for s, m in members.items()
        }
        result = {
            s: chapter_doc.member_manager.request_to_join(m.name, notify=False)
            for s, m in members.items()
            if s != "suspended"
        }
        self.assertEqual(result["pending"].get("action"), "already_pending")
        self.assertIn("pending approval", result["pending"]["message"])  # the live wording of "awaiting approval"
        self.assertEqual(result["active"].get("action"), "already_member")
        # control: a disabled row (left / removed member) can still re-request, and is reactivated as Pending
        self.assertTrue(result["removed"]["success"], result["removed"])
        after = {
            s: frappe.db.get_value(
                "Chapter Member", {"parent": chapter.name, "member": m.name}, ["enabled", "status"], as_dict=True
            )
            for s, m in members.items()
        }
        for state in ("active", "pending"):
            self.assertEqual(after[state], before[state], f"{state} row untouched")
        self.assertEqual((after["removed"].enabled, after["removed"].status), (1, "Pending"))

    # ---- batch-2 review nit: the MijnRood comparison's division -----------------------------
    def test_mijnrood_comparison_division_follows_the_current_membership_rule(self):
        from verenigingen.mijnrood_sync.doctype.mijnrood_sync_event.mijnrood_sync_event import (
            _get_member_comparison_data,
        )

        chapter, members = self._chapter_with_states_2768b3()
        division = {}
        for row_id, (state, member) in enumerate(members.items(), start=1):
            event = frappe.get_doc(
                {
                    "doctype": "MijnRood Sync Event",
                    "mijnrood_table": "members",
                    "event_type": "Changed",
                    "mijnrood_row_id": 920000 + row_id,
                    "status": "Pending",
                    "new_data": "{}",
                    "old_data": "{}",
                    "changed_fields": "[]",
                    "linked_member": member.name,
                }
            ).insert()
            division[state] = _get_member_comparison_data(event.name).get("division_id") or None
        # an Active and a suspended (enabled, Inactive) member are current members of the chapter; a
        # Pending applicant and the removed row are not
        self.assertEqual(
            division,
            {"active": chapter.name, "suspended": chapter.name, "pending": None, "removed": None},
        )

    # ---- ruling 3 -------------------------------------------------------------------------------
    def test_dues_dashboard_includes_pending_applicants_and_current_members_only(self):
        from verenigingen.templates.pages.chapter_dashboard import get_dues_payment_status

        chapter, _members = self._chapter_with_states_2768b3()
        # active + pending + suspended; the removed row (enabled=0) is the control
        self.assertEqual(get_dues_payment_status(chapter.name)["total_members"], 3)

    # ---- ruling 4 -------------------------------------------------------------------------------
    def test_members_without_chapter_lists_a_pending_only_member(self):
        from verenigingen.verenigingen.report.members_without_chapter import members_without_chapter as report

        chapter, members = self._chapter_with_states_2768b3()
        listed = {r["member_name"] for r in report.get_data({})}
        self.assertEqual(
            {s: m.name in listed for s, m in members.items()},
            {"active": False, "pending": True, "suspended": False, "removed": True},
        )

    # ---- ruling 5 -------------------------------------------------------------------------------
    def _termination_2768b3(self, member, ran_on, execute):
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": member.name,
                "termination_type": "Voluntary",
                "status": "Pending",
                "request_date": today(),
                "termination_date": ran_on,
                "termination_reason": "test reason",
            }
        ).insert()
        if execute:
            from verenigingen.services.termination.termination_integration import disable_chapter_memberships_safe

            disable_chapter_memberships_safe(member.name, ran_on, "Member terminated - Type: Voluntary")
            frappe.db.set_value(
                "Membership Termination Request", request.name, {"status": "Executed", "execution_date": now()}
            )
        return request

    def _terminated_scenario_2768b3(self):
        """active + suspended members terminated (rows then disabled); a member who LEFT earlier and a Pending
        applicant, both with a request that is not attributable to the chapter; an un-executed request for an
        Active member (still a member)."""
        chapter, members = self._chapter_with_states_2768b3()
        second = self.ensure_test_chapter(f"Rl2768b3s{frappe.generate_hash()[:6]}")
        second_doc = frappe.get_doc("Chapter", second.name)
        second_doc.append("members", {"member": members["active"].name, "enabled": 1})
        second_doc.save()
        waiting = self._member_in_state_2768b3(chapter.name, "active")
        ran_on = today()
        for entry in frappe.get_all(
            "Chapter Membership History", {"parent": members["removed"].name, "chapter_name": chapter.name}, pluck="name"
        ):
            frappe.db.set_value(
                "Chapter Membership History",
                entry,
                {"start_date": add_days(today(), -10), "end_date": add_days(today(), -5)},
            )
        requests = {
            "active": self._termination_2768b3(members["active"], ran_on, True),
            "suspended": self._termination_2768b3(members["suspended"], ran_on, True),
            "removed": self._termination_2768b3(members["removed"], ran_on, True),
            "pending": self._termination_2768b3(members["pending"], ran_on, False),
            "waiting": self._termination_2768b3(waiting, ran_on, False),
        }
        for state in ("active", "suspended"):
            enabled = frappe.db.get_value("Chapter Member", {"parent": chapter.name, "member": members[state].name}, "enabled")
            self.assertEqual(enabled, 0, f"fixture: the termination disabled the {state} row")
        return chapter, second, requests

    def test_termination_analytics_counts_under_the_chapter_at_termination(self):
        from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_analytics import (
            get_termination_trends,
        )

        chapter, second, _requests = self._terminated_scenario_2768b3()
        by_chapter = get_termination_trends("12_months")["chapter_analysis"]
        # active + suspended (terminated) + waiting (un-executed, still a member); not the member who left
        # earlier, not the Pending applicant
        self.assertEqual(by_chapter[chapter.name]["total"], 3)
        # the active member belonged to a second chapter too: counted under each
        self.assertEqual(by_chapter[second.name]["total"], 1)

    def test_termination_compliance_report_chapter_filter_uses_chapter_at_termination(self):
        from verenigingen.verenigingen.report.termination_compliance_report import (
            termination_compliance_report as report,
        )

        chapter, second, requests = self._terminated_scenario_2768b3()
        found = {r["request_id"] for r in report.get_data({"chapter": chapter.name})}
        self.assertEqual(
            {s: q.name in found for s, q in requests.items()},
            {"active": True, "suspended": True, "waiting": True, "removed": False, "pending": False},
        )
        found_second = {r["request_id"] for r in report.get_data({"chapter": second.name})}
        self.assertEqual(found_second & {q.name for q in requests.values()}, {requests["active"].name})

    # ---- round 3 --------------------------------------------------------------------------------
    def test_a_backdated_termination_through_the_history_fallback_is_still_attributed(self):
        """The chapter hook closes the history entry on the execution day. When it is missed,
        disable_chapter_memberships_safe closes it itself with the request's (backdated) termination_date, which
        can precede the execution day and even the entry's own start_date. Probe shortcut, stated: the hook is
        missed by patching ChapterMembershipHistoryManager.end_chapter_membership to a no-op for the run."""
        from unittest.mock import patch

        from verenigingen.services.termination.termination_integration import disable_chapter_memberships_safe
        from verenigingen.utils.chapter_membership_history_manager import ChapterMembershipHistoryManager
        from verenigingen.verenigingen.doctype.membership_termination_request.membership_termination_analytics import (
            get_termination_trends,
        )
        from verenigingen.verenigingen.report.termination_compliance_report import (
            termination_compliance_report as report,
        )

        chapter = self.ensure_test_chapter(f"Rl2768b3f{frappe.generate_hash()[:6]}")
        backdated = add_days(today(), -3)
        starts = {"long_before": add_days(today(), -30), "after_the_backdated_date": add_days(today(), -1)}
        requests = {}
        for label, start_date in starts.items():
            member = self._member_in_state_2768b3(chapter.name, "active")
            for entry in frappe.get_all(
                "Chapter Membership History", {"parent": member.name, "chapter_name": chapter.name}, pluck="name"
            ):
                frappe.db.set_value("Chapter Membership History", entry, "start_date", start_date)
            request = self._termination_2768b3(member, backdated, False)
            with patch.object(ChapterMembershipHistoryManager, "end_chapter_membership", return_value=True):
                disable_chapter_memberships_safe(member.name, backdated, "Member terminated - Type: Voluntary")
            frappe.db.set_value(
                "Membership Termination Request", request.name, {"status": "Executed", "execution_date": now()}
            )
            closed = frappe.db.get_value(
                "Chapter Membership History",
                {"parent": member.name, "chapter_name": chapter.name},
                ["status", "end_date"],
                as_dict=True,
            )
            self.assertEqual((closed.status, str(closed.end_date)), ("Quit", backdated), "fixture: " + label)
            requests[label] = request
        by_chapter = get_termination_trends("12_months")["chapter_analysis"]
        self.assertEqual(by_chapter.get(chapter.name, {}).get("total"), 2, by_chapter.keys())
        found = {r["request_id"] for r in report.get_data({"chapter": chapter.name})}
        self.assertEqual({r.name for r in requests.values()} - found, set())

    # ---- round 3: control for the wrong fix "the suspended branch also covers disabled Inactive rows" -------
    def test_a_left_member_with_a_disabled_inactive_row_can_still_re_request(self):
        """A termination leaves enabled=0, status Inactive. Unlike an enabled Inactive row (suspended) this
        member is not suspended and may ask to join again; the row comes back as Pending."""
        from verenigingen.services.termination.termination_integration import disable_chapter_memberships_safe

        chapter = self.ensure_test_chapter(f"Rl2768b3d{frappe.generate_hash()[:6]}")
        member = self._member_in_state_2768b3(chapter.name, "active")
        disable_chapter_memberships_safe(member.name, today(), "Member terminated - Type: Voluntary")
        key = {"parent": chapter.name, "member": member.name}
        self.assertEqual(
            tuple(frappe.db.get_value("Chapter Member", key, ["enabled", "status"])), (0, "Inactive"), "fixture"
        )
        result = frappe.get_doc("Chapter", chapter.name).member_manager.request_to_join(member.name, notify=False)
        self.assertTrue(result["success"], result)
        self.assertNotEqual(result.get("action"), "suspended")
        self.assertEqual(tuple(frappe.db.get_value("Chapter Member", key, ["enabled", "status"])), (1, "Pending"))
