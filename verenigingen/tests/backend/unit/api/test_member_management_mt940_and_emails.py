# -*- coding: utf-8 -*-
# Copyright (c) 2026, Your Organization and Contributors
# See license.txt

"""
Coverage-focused integration tests for the previously-uncovered surfaces of
verenigingen/api/member_management.py:

  Member-data permission helpers + email endpoint:
        can_view_members_without_chapter (admin / plain / board-with-role),
        get_chapter_member_emails + can_approve_members (admin path, deny path,
        nonexistent-chapter validation).

All tests use real Member/Chapter/Volunteer documents and assert DB
state + the OperationResult shape the caller actually receives.
"""

import frappe

from verenigingen.api import member_management
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.portal_self_service_mixin import PortalSelfServiceTestMixin
from verenigingen.utils.operation_result import OperationResult


def _ok(result):
    if isinstance(result, OperationResult):
        return result.success
    return result.get("success") is True


def _data(result):
    if isinstance(result, OperationResult):
        return result.data
    return result.get("data")


class TestMemberManagementMemberDataGates(PortalSelfServiceTestMixin, EnhancedTestCase):
    """can_view_members_without_chapter, get_chapter_member_emails,
    can_approve_members."""

    def setUp(self):
        super().setUp()
        self.chapter = self.factory.create_chapter(
            chapter_name=f"MMEmail-{self.uid}", region="Test Region MME"
        )

    def _make_member(self, **kwargs):
        kwargs.setdefault(
            "email", f"mme-{self.uid}-{frappe.generate_hash(length=6)}@example.com"
        )
        return self.factory.create_member(first_name="MME", last_name="Member", **kwargs)

    def _add_chapter_member(self, member_name, status="Active", enabled=1):
        chapter_doc = frappe.get_doc("Chapter", self.chapter.name)
        chapter_doc.append(
            "members",
            {
                "member": member_name,
                "status": status,
                "enabled": enabled,
                "chapter_join_date": frappe.utils.today(),
            },
        )
        chapter_doc.save()

    def _make_board_admin_member(self):
        """member -> volunteer -> active board seat (Admin permissions_level), linked
        User. Returns (member, user)."""
        member = self._make_member()
        volunteer = self.factory.create_volunteer(member_name=member.name)
        role = self.factory.ensure_throwaway_chapter_role(
            f"MME Board Role {self.uid}", attributes={"permissions_level": "Admin"}
        )
        chapter_doc = frappe.get_doc("Chapter", self.chapter.name)
        chapter_doc.append(
            "board_members",
            {
                "volunteer": volunteer.name,
                "chapter_role": role.name,
                "from_date": frappe.utils.today(),
                "is_active": 1,
            },
        )
        chapter_doc.save()
        user = self._link_member_to_user(member, roles=("Verenigingen Member",))
        return member, user

    # ----- can_view_members_without_chapter ----------------------------
    def test_can_view_admin_is_true(self):
        # setUp runs as Administrator (an ADMIN_ROLES holder).
        self.assertTrue(member_management.can_view_members_without_chapter())

    def test_can_view_plain_member_is_false(self):
        plain = self._make_member()
        user = self._link_member_to_user(plain, roles=("Verenigingen Member",))
        with self._as_user(user.name):
            self.assertFalse(member_management.can_view_members_without_chapter())

    def test_can_view_no_member_record_is_false(self):
        user = self.factory.create_user_with_roles(
            email=f"mme-nomember-{self.uid}@example.com", roles=["Verenigingen Member"]
        )
        with self._as_user(user.name):
            self.assertFalse(member_management.can_view_members_without_chapter())

    def test_can_view_board_admin_member_is_true(self):
        _member, user = self._make_board_admin_member()
        with self._as_user(user.name):
            self.assertTrue(member_management.can_view_members_without_chapter())

    # ----- can_approve_members -----------------------------------------
    def test_can_approve_admin_is_true(self):
        self.assertTrue(member_management.can_approve_members())

    def test_can_approve_plain_member_is_false(self):
        plain = self._make_member()
        user = self._link_member_to_user(plain, roles=("Verenigingen Member",))
        with self._as_user(user.name):
            self.assertFalse(member_management.can_approve_members())

    # ----- get_chapter_member_emails (member_management version) --------
    def test_get_chapter_member_emails_admin(self):
        m1 = self._make_member(email=f"mme-a-{self.uid}@example.com")
        m2 = self._make_member(email=f"mme-b-{self.uid}@example.com")
        # The endpoint requires Member.membership_status in (Active, Pending).
        m1.db_set("membership_status", "Active")
        m2.db_set("membership_status", "Active")
        self._add_chapter_member(m1.name, status="Active")
        self._add_chapter_member(m2.name, status="Active")

        result = member_management.get_chapter_member_emails(self.chapter.name)

        self.assertTrue(_ok(result))
        emails = _data(result)["emails"]
        self.assertIn(m1.email, emails)
        self.assertIn(m2.email, emails)
        self.assertEqual(_data(result)["total_members"], len(_data(result)["members"]))
        self.assertEqual(_data(result)["chapter"]["name"], self.chapter.name)

    def test_get_chapter_member_emails_nonexistent_chapter_fails(self):
        # @handle_api_error converts the ValidationError raise into a failure result.
        result = member_management.get_chapter_member_emails(f"NO-CHAPTER-{self.uid}")
        self.assertFalse(_ok(result))

    def test_get_chapter_member_emails_denied_for_plain_member(self):
        # get_chapter_member_emails requires MEDIUM (member-email export); a plain
        # member (LOW profile) is denied by the security ladder, which RAISES a
        # PermissionError before the endpoint body runs. Assert the denial mechanism.
        from verenigingen.utils.error_handling import PermissionError as VPermissionError

        plain = self._make_member()
        user = self._link_member_to_user(plain, roles=("Verenigingen Member",))
        with self._as_user(user.name):
            self.expectErrorLog()
            with self.assertRaises(VPermissionError):
                member_management.get_chapter_member_emails(self.chapter.name)
