# -*- coding: utf-8 -*-
"""
#3902 (maintainer ruling 2026-12-06): when a user's direct link (``Volunteer.user``) and
their Member link (``Volunteer.member`` -> ``Member.user``) point at DIFFERENT Volunteers,
the direct ``Volunteer.user`` link wins, on EVERY page. The #2206 helper
``utils.member_utils.get_volunteer_name_for_user`` is the one resolver; the volunteer
dashboard and profile pages used to re-inline the lookup in the opposite order.

Conflict fixture (real rows, same shape on every path): user U is Volunteer A's ``user``;
the Member whose ``user`` is U is linked to Volunteer B (``Volunteer.member``). Volunteer B
is created BEFORE ``Member.user`` is set, so ``Volunteer.user`` (fetch_from member.user)
stays empty on B and B is reachable only through the member link.

PROBE SHORTCUTS: ``Volunteer.user`` / ``Member.user`` are written with ``db.set_value``
(what staff do through the form fields); the pages are then driven through their real
``get_context``.
"""

import frappe

from verenigingen.services.volunteer.volunteer_expense_portal_utils import (
    get_user_volunteer_record as expense_portal_volunteer_record,
    get_volunteer_organizations,
)
from verenigingen.templates.pages.volunteer import (
    dashboard as volunteer_dashboard,
    profile as volunteer_profile,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.member_utils import get_volunteer_record_for_user


class TestVolunteerResolverOneHelper3902(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.conflict_user = self.create_test_user_with_roles(
            email=f"vol3902-{frappe.generate_hash(length=6)}0@example.com",
            roles=["Verenigingen Member"],
        ).name
        frappe.clear_cache(user=self.conflict_user)

        # Volunteer B: reachable only through Member.user -> Volunteer.member
        self.member_b = self.create_test_member()
        self.volunteer_b = self.create_test_volunteer(member=self.member_b, volunteer_name="Vol3902 B")
        frappe.db.set_value("Member", self.member_b.name, "user", self.conflict_user, update_modified=False)

        # Volunteer A: the direct Volunteer.user link
        self.member_a = self.create_test_member()
        self.volunteer_a = self.create_test_volunteer(member=self.member_a, volunteer_name="Vol3902 A")
        frappe.db.set_value("Volunteer", self.volunteer_a.name, "user", self.conflict_user)

        self.assertFalse(frappe.db.get_value("Volunteer", self.volunteer_b.name, "user"))
        self.assertEqual(frappe.db.get_value("Member", self.member_b.name, "user"), self.conflict_user)
        self.assertEqual(frappe.db.get_value("Volunteer", self.volunteer_b.name, "member"), self.member_b.name)

    def _as_conflict_user(self, fn, *args):
        original_user = frappe.session.user
        frappe.set_user(self.conflict_user)
        try:
            return fn(*args)
        finally:
            frappe.set_user(original_user)

    def _page_context(self, page):
        def run():
            ctx = frappe._dict()
            page.get_context(ctx)
            return ctx

        return self._as_conflict_user(run)

    def test_dashboard_page_shows_the_direct_volunteer_user_link(self):
        ctx = self._page_context(volunteer_dashboard)
        self.assertIsNone(ctx.get("error_message"))
        self.assertEqual(ctx.volunteer["name"], self.volunteer_a.name)
        self.assertEqual(ctx.volunteer_profile["name"], self.volunteer_a.name)

    def test_profile_page_shows_the_direct_volunteer_user_link(self):
        ctx = self._page_context(volunteer_profile)
        self.assertIsNone(ctx.get("error_message"))
        self.assertEqual(ctx.volunteer.name, self.volunteer_a.name)
        self.assertEqual(ctx.volunteer_profile["name"], self.volunteer_a.name)

    def test_every_page_resolves_the_same_volunteer(self):
        """Both pages (real get_context) and the expense portal land on Volunteer A."""
        expense = self._as_conflict_user(expense_portal_volunteer_record)
        dash = self._page_context(volunteer_dashboard).volunteer
        prof = self._page_context(volunteer_profile).volunteer
        self.assertEqual({expense["name"], dash["name"], prof["name"]}, {self.volunteer_a.name})

    def test_dashboard_and_profile_organizations_belong_to_the_resolved_volunteer(self):
        """Teams are per-Volunteer: only A is on this team, so a page resolving B shows none."""
        team = self.create_test_team(team_name="Vol3902Team")
        self.create_test_team_member(team.name, self.volunteer_a.name)
        for page in (volunteer_dashboard, volunteer_profile):
            ctx = self._page_context(page)
            self.assertEqual([t["name"] for t in ctx.organizations["teams"]], [team.name], page.__name__)

    def test_page_volunteer_context_keeps_the_fields_the_pages_read(self):
        expected_name = frappe.db.get_value("Volunteer", self.volunteer_a.name, "volunteer_name")
        for page in (volunteer_dashboard, volunteer_profile):
            volunteer = self._page_context(page).volunteer
            self.assertEqual(volunteer["volunteer_name"], expected_name, page.__name__)
            self.assertEqual(volunteer["member"], self.member_a.name, page.__name__)

    def test_member_link_only_user_still_resolves_on_both_pages(self):
        """Control: with no Volunteer.user row for the caller, the member link still works."""
        member_only_user = self.create_test_user_with_roles(
            email=f"vol3902m-{frappe.generate_hash(length=6)}0@example.com",
            roles=["Verenigingen Member"],
        ).name
        frappe.db.set_value("Member", self.member_a.name, "user", member_only_user, update_modified=False)
        self.assertFalse(frappe.db.get_value("Volunteer", {"user": member_only_user}))
        original_user = frappe.session.user
        frappe.set_user(member_only_user)
        try:
            dash = get_volunteer_record_for_user(member_only_user)
            prof = get_volunteer_record_for_user(member_only_user)
        finally:
            frappe.set_user(original_user)
        self.assertEqual(dash["name"], self.volunteer_a.name)
        self.assertEqual(prof.name, self.volunteer_a.name)

    # ---- get_volunteer_organizations: ONE function, in the service layer ----

    def test_pages_no_longer_carry_their_own_organizations_copy(self):
        for page in (volunteer_dashboard, volunteer_profile):
            self.assertIs(page.get_volunteer_organizations, get_volunteer_organizations, page.__name__)

    def test_organizations_carry_the_union_of_keys_every_template_reads(self):
        chapter = self.create_test_chapter()
        chapter_doc = frappe.get_doc("Chapter", chapter.name)
        chapter_doc.append("members", {"member": self.member_a.name, "enabled": 1})
        chapter_doc.save()
        team = self.create_test_team(team_name="Vol3902Keys")
        self.create_test_team_member(team.name, self.volunteer_a.name)

        orgs = get_volunteer_organizations(self.volunteer_a.name)
        chapter_row = next(c for c in orgs["chapters"] if c["name"] == chapter.name)
        team_row = next(t for t in orgs["teams"] if t["name"] == team.name)
        for key in ("name", "chapter_name", "city", "join_date"):
            self.assertIn(key, chapter_row)
        for key in ("name", "team_name", "role", "joined_date", "chapter"):
            self.assertIn(key, team_row)
        self.assertEqual(
            team_row["role"], frappe.db.get_value("Team Member", {"parent": team.name}, "role_type")
        )
        self.assertTrue(team_row["role"])
        self.assertIsNotNone(chapter_row["join_date"])
        self.assertIsNotNone(team_row["joined_date"])

    def test_organizations_are_listed_newest_first(self):
        """Two chapter rows and two team rows, each inserted NEWEST first. frappe's default
        order is `creation desc`, so an unordered query would return the OLDEST first."""
        old_chapter, new_chapter = self.create_test_chapter(), self.create_test_chapter()
        for chapter, join_date in ((new_chapter, "2024-06-01"), (old_chapter, "2020-01-01")):
            chapter_doc = frappe.get_doc("Chapter", chapter.name)
            chapter_doc.append(
                "members", {"member": self.member_a.name, "enabled": 1, "chapter_join_date": join_date}
            )
            chapter_doc.save()
        old_team = self.create_test_team(team_name="Vol3902Old")
        new_team = self.create_test_team(team_name="Vol3902New")
        self.create_test_team_member(new_team.name, self.volunteer_a.name, from_date="2024-06-01")
        self.create_test_team_member(old_team.name, self.volunteer_a.name, from_date="2020-01-01")

        orgs = get_volunteer_organizations(self.volunteer_a.name)
        chapters = [c["name"] for c in orgs["chapters"] if c["name"] in (old_chapter.name, new_chapter.name)]
        teams = [t["name"] for t in orgs["teams"]]
        self.assertEqual(chapters, [new_chapter.name, old_chapter.name])
        self.assertEqual(teams, [new_team.name, old_team.name])

    def test_missing_volunteer_has_empty_organizations_not_an_exception(self):
        self.assertEqual(get_volunteer_organizations("NO-SUCH-VOL-3902"), {"chapters": [], "teams": []})
