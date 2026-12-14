# Copyright (c) 2026, Veganisme.org and contributors
# For license information, please see license.txt

"""#1294 (maintainer ruling 2026-12-04, additive): linking a Member to an EXISTING user adds the
Verenigingen Member profile on top of what the user holds. It never empties roles/role_profiles.

Real flow: ``create_user_for_member`` / ``create_organization_user_for_member`` reach
``add_member_roles_to_user`` through their "linked_existing" branch. Fixtures build the user
through the User doc (roles and profiles as an admin would assign them), not Has Role shortcuts.
"""

import frappe

from verenigingen.services.member.account.member_role_service import MemberRoleService
from verenigingen.services.member.account.member_user_account_service import MemberUserAccountService
from verenigingen.services.member.account.user_role_profile_calculator import (
    read_sync_granted_profiles,
    sync_user_role_profile,
)
from verenigingen.tests.utils.base import VereningingenTestCase

STAFF_PROFILE = "Verenigingen Staff"  # no System Manager, so the #3218 staff path does not apply
MEMBER_PROFILE = "Verenigingen Member"
HAND_BUILTIN_PROFILE = "Verenigingen Volunteer"  # a built-in the sync would withdraw if it thought it its own


class TestExistingUserMemberLinkAdditive1294(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        if not frappe.get_meta("User").has_field("role_profiles"):
            self.skipTest("requires Frappe v16 User.role_profiles child table")
        self.svc_1294 = MemberUserAccountService()
        self.tag_1294 = frappe.generate_hash(length=6)
        self.member_1294 = self.create_test_member(
            first_name="Addtv",
            last_name=f"Link{self.tag_1294}",
            email=f"addtv1294.{self.tag_1294}@test.invalid",
            status="Active",
        )

    def _existing_user_1294(self, email, roles=(), profiles=()):
        user = self.create_test_user(email, roles=list(roles) or None)
        if profiles:
            user.set("role_profiles", [{"role_profile": p} for p in profiles])
            user.save()
        return user

    @staticmethod
    def _roles_1294(user_name):
        return set(frappe.get_all("Has Role", filters={"parent": user_name, "parenttype": "User"}, pluck="role"))

    @staticmethod
    def _profiles_1294(user_name):
        return set(
            frappe.get_all("User Role Profile", filters={"parent": user_name, "parenttype": "User"}, pluck="role_profile")
        )

    def _link_1294(self, via, user):
        if via == "own_email":
            return self.svc_1294.create_user_for_member(self.member_1294, silent=True)
        return self.svc_1294.create_organization_user_for_member(
            self.member_1294, email=user.name, first_name="Org"
        )

    def _assert_additive_link_1294(self, via):
        user = self._existing_user_1294(
            self.member_1294.email if via == "own_email" else f"addtv1294.org.{self.tag_1294}@test.invalid",
            profiles=[STAFF_PROFILE, "HR"],
        )
        before_roles = self._roles_1294(user.name)
        self.assertTrue({"Accounts User"} <= before_roles or before_roles, "fixture: profiles supplied roles")
        before_profiles = self._profiles_1294(user.name)
        self.assertEqual(before_profiles, {STAFF_PROFILE, "HR"})  # control: real rows to lose

        name, action = self._link_1294(via, user)

        self.assertEqual((name, action), (user.name, "linked_existing"))
        self.assertEqual(self._profiles_1294(user.name), before_profiles | {MEMBER_PROFILE})
        self.assertTrue(before_roles <= self._roles_1294(user.name), "an existing role was stripped")
        self.assertIn("Verenigingen Member", self._roles_1294(user.name))
        return user

    def test_create_user_for_member_keeps_profiles_and_roles_of_existing_user(self):
        self._assert_additive_link_1294("own_email")

    def test_create_organization_user_keeps_profiles_and_roles_of_existing_user(self):
        self._assert_additive_link_1294("org")

    def test_existing_user_with_only_direct_roles_keeps_them(self):
        user = self._existing_user_1294(self.member_1294.email, roles=["Accounts User", "Sales User"])
        self.svc_1294.create_user_for_member(self.member_1294, silent=True)
        self.assertTrue({"Accounts User", "Sales User", "Verenigingen Member"} <= self._roles_1294(user.name))
        frappe.get_doc("User", user.name).save()  # a plain later save keeps them too
        self.assertTrue({"Accounts User", "Sales User", "Verenigingen Member"} <= self._roles_1294(user.name))

    def test_missing_member_profile_fallback_is_additive_too(self):
        user = self._existing_user_1294(f"addtv1294.fb.{self.tag_1294}@test.invalid", profiles=[STAFF_PROFILE])
        from verenigingen.services.member.account.user_role_profile_calculator import _restore_direct_roles

        _restore_direct_roles(user.name, ["Stock User"])  # direct: no profile supplies it
        self.assertIn("Stock User", self._roles_1294(user.name))  # control
        before = self._roles_1294(user.name)
        MemberRoleService().add_member_roles_to_user(
            user.name, role_profile_name="NoSuchProfile-1294", linked_existing=True
        )
        self.assertTrue(before <= self._roles_1294(user.name))
        self.assertIn("Verenigingen Member", self._roles_1294(user.name))
        self.assertIn(STAFF_PROFILE, self._profiles_1294(user.name))

    def test_later_sync_strips_neither_hand_profiles_nor_the_member_profile(self):
        user = self._existing_user_1294(
            self.member_1294.email, profiles=[STAFF_PROFILE, HAND_BUILTIN_PROFILE]
        )
        self.svc_1294.create_user_for_member(self.member_1294, silent=True)
        self.assertIn(MEMBER_PROFILE, read_sync_granted_profiles(user.name) or [])  # recorded as the sync's own
        result = sync_user_role_profile(user.name)
        self.assertTrue(result.get("success"), result)
        held = self._profiles_1294(user.name)
        self.assertTrue({STAFF_PROFILE, HAND_BUILTIN_PROFILE, MEMBER_PROFILE} <= held, held)

    def test_later_sync_keeps_hand_profile_when_member_role_had_to_be_granted_directly(self):
        # An unprofiled direct role makes attaching the profile unsafe: the role path is taken.
        user = self._existing_user_1294(self.member_1294.email, profiles=[HAND_BUILTIN_PROFILE])
        from verenigingen.services.member.account.user_role_profile_calculator import _restore_direct_roles

        _restore_direct_roles(user.name, ["Accounts User"])
        self.assertIn("Accounts User", self._roles_1294(user.name))  # control
        self.svc_1294.create_user_for_member(self.member_1294, silent=True)
        self.assertNotIn(MEMBER_PROFILE, self._profiles_1294(user.name))  # control: role path was taken
        sync_user_role_profile(user.name)
        self.assertIn(HAND_BUILTIN_PROFILE, self._profiles_1294(user.name))
        self.assertIn("Accounts User", self._roles_1294(user.name))
        self.assertIn("Verenigingen Member", self._roles_1294(user.name))

    def test_new_user_still_gets_only_the_member_profile(self):
        # Control: a brand-new account (no existing user with that email) is unchanged.
        name, action = self.svc_1294.create_user_for_member(self.member_1294, send_welcome_email=False, silent=True)
        self.track_doc("User", name)
        self.assertEqual(action, "created_new")
        self.assertEqual(self._profiles_1294(name), {MEMBER_PROFILE})

    def test_administrator_is_still_refused(self):
        with self.assertErrorLog("Member roles NOT applied"):
            result = MemberRoleService().add_member_roles_to_user("Administrator", linked_existing=True)
        self.expectErrorLog("Member roles NOT applied")
        self.assertIsNone(result)

    def _assert_disabled_link_1294(self, via):
        email = self.member_1294.email if via == "own_email" else f"addtv1294.dis.{self.tag_1294}@test.invalid"
        user = self._existing_user_1294(email, profiles=[STAFF_PROFILE])
        frappe.db.set_value("User", user.name, "enabled", 0)
        self.assertEqual(frappe.db.get_value("User", user.name, "enabled"), 0)  # control
        frappe.local.message_log = []

        self._link_1294(via, user)

        self.assertEqual(frappe.db.get_value("User", user.name, "enabled"), 0)
        self.assertIn(MEMBER_PROFILE, self._profiles_1294(user.name))
        self.assertIn(STAFF_PROFILE, self._profiles_1294(user.name))
        self.assertTrue(
            any("is disabled" in str(m) and user.name in str(m) for m in frappe.local.message_log),
            frappe.local.message_log,
        )

    def test_disabled_existing_user_stays_disabled_and_staff_is_told_own_email(self):
        self._assert_disabled_link_1294("own_email")

    def test_disabled_existing_user_stays_disabled_and_staff_is_told_org(self):
        self._assert_disabled_link_1294("org")

    def test_enabled_existing_user_gets_no_disabled_warning(self):
        user = self._existing_user_1294(self.member_1294.email, profiles=[STAFF_PROFILE])
        frappe.local.message_log = []
        self._link_1294("own_email", user)
        self.assertFalse(any("is disabled" in str(m) for m in frappe.local.message_log))
