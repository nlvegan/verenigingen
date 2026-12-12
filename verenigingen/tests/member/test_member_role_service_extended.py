# Copyright (c) 2026, Veganisme.org and contributors
# For license information, please see license.txt

"""
Extended tests for MemberRoleService — exercises the real role/module
assignment behaviour that the smoke tests in test_member_service_coverage.py
do not pin:

- add_member_roles_to_user: assigns a role profile via the v16 role_profiles
  child table, clears pre-existing roles, falls back to individual role
  assignment when the requested profile does not exist.
- _assign_individual_member_roles: fallback path adds Verenigingen Member / All.
- set_member_user_modules: blocks every module except the member allow-list.

Runs against real User / Role / Role Profile docs as Administrator.
"""

import frappe

from verenigingen.services.member.account.member_role_service import (
    MemberRoleService,
    get_member_role_service,
)
from verenigingen.tests.utils.base import VereningingenTestCase


class TestMemberRoleServiceExtended(VereningingenTestCase):
    """Cover the role-profile / module assignment branches of MemberRoleService."""

    def setUp(self):
        super().setUp()
        self.service = MemberRoleService()
        self.h = frappe.generate_hash(length=6)

    def _make_user(self, roles=None):
        email = f"mrolesvc.{self.h}.{frappe.generate_hash(length=4)}@test.invalid"
        user = self.create_test_user(email, roles=roles)
        self.track_doc("User", user.name)
        return user

    def _profile_names(self, user_name):
        """Role profile names attached to the user via the v16 child table."""
        return frappe.get_all(
            "User Role Profile",
            filters={"parent": user_name, "parenttype": "User"},
            pluck="role_profile",
        )

    def _require_role_profiles(self):
        """add_member_roles_to_user assigns via the Frappe v16 ``role_profiles`` child
        table (and these tests read the ``User Role Profile`` child doctype). Both are
        absent on older Frappe (e.g. the CI runner), where the production append raises
        ``'NoneType' has no attribute 'options'``. Skip there; these run on the v16
        dev/prod sites. The version-agnostic fallback is covered by
        ``test_assign_individual_roles_directly``."""
        if not frappe.get_meta("User").has_field("role_profiles"):
            self.skipTest("requires Frappe v16 User.role_profiles child table")

    # ============================================================ add_member_roles_to_user

    def test_add_default_profile_assigns_via_child_table(self):
        # No explicit profile -> defaults to "Verenigingen Member" and writes it
        # to the role_profiles child table (the v16 canonical store).
        self._require_role_profiles()
        user = self._make_user()
        with self.assertNoErrorLog():
            result = self.service.add_member_roles_to_user(user.name)
        self.assertEqual(result, user.name)
        self.assertIn("Verenigingen Member", self._profile_names(user.name))

    def test_add_roles_clears_preexisting_roles(self):
        # The method intentionally clears ALL existing roles before applying the
        # member profile (member accounts should hold only member roles).
        self._require_role_profiles()
        # A non-staff pre-existing role (#3217: System Manager accounts are now refused).
        user = self._make_user(roles=["Accounts User"])
        self.assertIn("Accounts User", [r.role for r in user.roles])

        self.service.add_member_roles_to_user(user.name)

        refreshed = frappe.get_doc("User", user.name)
        roles_after = [r.role for r in refreshed.roles]
        self.assertNotIn("Accounts User", roles_after)
        self.assertIn("Verenigingen Member", roles_after)  # control: the profile WAS applied

    # ============================================================ #3217 staff guard

    def _has_role_names_3217(self, user_name):
        return sorted(frappe.get_all("Has Role", filters={"parent": user_name, "parenttype": "User"}, pluck="role"))

    def test_administrator_is_refused_and_keeps_roles(self):
        self._require_role_profiles()
        before = self._has_role_names_3217("Administrator")
        user_type = frappe.db.get_value("User", "Administrator", "user_type")
        self.assertTrue(before, "fixture: Administrator must have roles")

        with self.assertErrorLog("Member roles NOT applied"):
            result = self.service.add_member_roles_to_user("Administrator")
        self.expectErrorLog("Member roles NOT applied")

        self.assertIsNone(result)
        self.assertEqual(self._has_role_names_3217("Administrator"), before)
        self.assertEqual(frappe.db.get_value("User", "Administrator", "user_type"), user_type)

    # #3218 (maintainer ruling 2026-11-25, option a): a System Manager who is also a member gets
    # the member role profile as a SECOND profile and keeps every staff role. Fixtures set the
    # roles/profile through the User doc, as the real flow does, not through Has Role rows.

    def _assert_staff_gets_member_profile_3218(self, user, expected_kept_roles, expected_profiles):
        with self.assertNoErrorLog():
            result = self.service.add_member_roles_to_user(user.name)
        self.assertEqual(result, user.name)
        held = set(self._has_role_names_3218(user.name))
        for role in expected_kept_roles:
            self.assertIn(role, held, msg=f"staff role {role} was stripped")
        self.assertIn("Verenigingen Member", held)  # control: the member roles WERE applied
        for profile in expected_profiles:
            self.assertIn(profile, self._profile_names(user.name))

    def _has_role_names_3218(self, user_name):
        return frappe.get_all("Has Role", filters={"parent": user_name, "parenttype": "User"}, pluck="role")

    def _save_user_plain(self, user_name):
        frappe.get_doc("User", user_name).save()

    def test_direct_system_manager_gets_member_role_without_profile_and_survives_save(self):
        # Ruling "profile if safe, else role": no profile may be attached, or the next save drops System Manager.
        self._require_role_profiles()
        user = self._make_user(roles=["System Manager", "Accounts User"])
        self.assertFalse(self._profile_names(user.name), "fixture: no profile yet")
        held_before = self._has_role_names_3218(user.name)
        self.assertIn("System Manager", held_before)  # control: real Has Role rows pre-call
        with self.assertNoErrorLog():
            result = self.service.add_member_roles_to_user(user.name)
        self.assertEqual(result, user.name)
        self.assertFalse(self._profile_names(user.name))
        self._save_user_plain(user.name)
        held = set(self._has_role_names_3218(user.name))
        self.assertTrue({"System Manager", "Accounts User", "Verenigingen Member"} <= held)

    def test_profile_staff_keeps_first_profile_and_gets_member_as_second(self):
        self._require_role_profiles()
        user = self._make_user()
        user.set("role_profiles", [{"role_profile": "Verenigingen System Administrator"}])
        user.save(ignore_permissions=True)
        self.assertIn("System Manager", self._has_role_names_3218(user.name))  # control
        self._assert_staff_gets_member_profile_3218(
            user,
            ["System Manager", "Verenigingen Administrator"],
            ["Verenigingen System Administrator", "Verenigingen Member"],
        )
        self._save_user_plain(user.name)
        self.assertIn("System Manager", self._has_role_names_3218(user.name))

    def test_mixed_staff_with_unprofiled_direct_role_takes_role_path(self):
        self._require_role_profiles()
        user = self._make_user()
        user.set("role_profiles", [{"role_profile": "Verenigingen System Administrator"}])
        user.save(ignore_permissions=True)
        from verenigingen.services.member.account.user_role_profile_calculator import (
            _restore_direct_roles,
        )

        # Held directly, supplied by no profile (a User.save() would drop it, so a Has Role row).
        _restore_direct_roles(user.name, ["Accounts User"])
        self.assertIn("Accounts User", self._has_role_names_3218(user.name))  # control
        with self.assertNoErrorLog():
            self.assertEqual(self.service.add_member_roles_to_user(user.name), user.name)
        self.assertEqual(self._profile_names(user.name), ["Verenigingen System Administrator"])
        held = set(self._has_role_names_3218(user.name))
        self.assertTrue({"System Manager", "Accounts User", "Verenigingen Member"} <= held)

    def test_disabled_direct_role_staff_stays_disabled(self):
        # #3218 review: the staff path must never re-enable a disabled staff account.
        self._require_role_profiles()
        user = self._make_user(roles=["System Manager", "Accounts User"])
        frappe.db.set_value("User", user.name, "enabled", 0)
        self.assertEqual(frappe.db.get_value("User", user.name, "enabled"), 0)  # control
        with self.assertNoErrorLog():
            self.service.add_member_roles_to_user(user.name)
        self.assertIn("Verenigingen Member", self._has_role_names_3218(user.name))  # role WAS granted
        self.assertEqual(frappe.db.get_value("User", user.name, "enabled"), 0)

    def test_disabled_profile_staff_stays_disabled(self):
        self._require_role_profiles()
        user = self._make_user()
        user.set("role_profiles", [{"role_profile": "Verenigingen System Administrator"}])
        user.save()
        frappe.db.set_value("User", user.name, "enabled", 0)
        with self.assertNoErrorLog():
            self.service.add_member_roles_to_user(user.name)
        self.assertIn("Verenigingen Member", self._profile_names(user.name))  # profile WAS attached
        self.assertEqual(frappe.db.get_value("User", user.name, "enabled"), 0)

    def test_staff_profile_clause_for_new_profile_attaches_when_member_role_held_directly(self):
        # The held-role set must be covered by held profiles PLUS the profile being attached:
        # a direct "Verenigingen Member" row is supplied by the member profile itself, so
        # attaching is safe and must be chosen over the direct-role path.
        self._require_role_profiles()
        user = self._make_user()
        user.set("role_profiles", [{"role_profile": "Verenigingen System Administrator"}])
        user.save()
        from verenigingen.services.member.account.user_role_profile_calculator import (
            _restore_direct_roles,
        )

        _restore_direct_roles(user.name, ["Verenigingen Member"])
        self.assertIn("Verenigingen Member", self._has_role_names_3218(user.name))  # control
        self.assertNotIn("Verenigingen Member", self._profile_names(user.name))  # control
        with self.assertNoErrorLog():
            self.service.add_member_roles_to_user(user.name)
        self.assertIn("Verenigingen Member", self._profile_names(user.name))

    def test_staff_path_ignores_caller_supplied_role_profile(self):
        # The staff path attaches only the member profile, never a caller-named one.
        self._require_role_profiles()
        user = self._make_user()
        user.set("role_profiles", [{"role_profile": "Verenigingen System Administrator"}])
        user.save()
        self.assertTrue(frappe.db.exists("Role Profile", "Verenigingen Volunteer"))  # control
        with self.assertNoErrorLog():
            self.service.add_member_roles_to_user(user.name, role_profile_name="Verenigingen Volunteer")
        profiles = self._profile_names(user.name)
        self.assertIn("Verenigingen Member", profiles)
        self.assertNotIn("Verenigingen Volunteer", profiles)

    def test_staff_with_missing_profile_still_keeps_roles_and_gets_member_role(self):
        self._require_role_profiles()
        user = self._make_user(roles=["System Manager", "Accounts User"])
        with self.assertNoErrorLog():
            result = self.service.add_member_roles_to_user(user.name, role_profile_name="NoSuchProfile-XYZ")
        self.assertEqual(result, user.name)
        held = set(self._has_role_names_3218(user.name))
        self.assertTrue({"System Manager", "Accounts User", "Verenigingen Member"} <= held)

    def test_add_volunteer_profile_when_specified(self):
        self._require_role_profiles()
        user = self._make_user()
        result = self.service.add_member_roles_to_user(
            user.name, role_profile_name="Verenigingen Volunteer"
        )
        self.assertEqual(result, user.name)
        self.assertIn("Verenigingen Volunteer", self._profile_names(user.name))

    def test_add_nonexistent_profile_falls_back_to_individual_roles(self):
        # When the requested Role Profile does not exist, the method falls back to
        # _assign_individual_member_roles, which adds Verenigingen Member
        # directly (no role profile written). Still skipped pre-v16 because the
        # final assertion reads the User Role Profile child doctype.
        self._require_role_profiles()
        user = self._make_user()
        result = self.service.add_member_roles_to_user(
            user.name, role_profile_name="NoSuchProfile-XYZ"
        )
        self.assertEqual(result, user.name)
        refreshed = frappe.get_doc("User", user.name)
        roles_after = [r.role for r in refreshed.roles]
        self.assertIn("Verenigingen Member", roles_after)
        # #2860: no stored "All" row (it carries desk_access=1 and would keep the account a System User).
        self.assertNotIn("All", roles_after)
        # No role profile was assigned in the fallback path.
        self.assertNotIn("NoSuchProfile-XYZ", self._profile_names(user.name))

    def test_add_roles_enables_disabled_user(self):
        self._require_role_profiles()
        user = self._make_user()
        frappe.db.set_value("User", user.name, "enabled", 0)
        self.service.add_member_roles_to_user(user.name)
        self.assertEqual(frappe.db.get_value("User", user.name, "enabled"), 1)

    # ============================================================ _assign_individual_member_roles

    def test_assign_individual_roles_directly(self):
        user = self._make_user(roles=["System Manager"])
        result = self.service._assign_individual_member_roles(user.name)
        self.assertEqual(result, user.name)
        refreshed = frappe.get_doc("User", user.name)
        roles_after = [r.role for r in refreshed.roles]
        self.assertIn("Verenigingen Member", roles_after)
        # #2860: no stored "All" row (it carries desk_access=1 and would keep the account a System User).
        self.assertNotIn("All", roles_after)
        # Pre-existing System Manager role is cleared.
        self.assertNotIn("System Manager", roles_after)

    # ============================================================ set_member_user_modules

    def test_set_member_user_modules_blocks_non_allowed(self):
        user = self._make_user()
        self.service.set_member_user_modules(user.name)

        refreshed = frappe.get_doc("User", user.name)
        blocked = {b.module for b in refreshed.block_modules}
        allowed = {"Verenigingen", "Core", "Desk", "Home"}

        # None of the member allow-list modules are blocked.
        self.assertEqual(blocked & allowed, set())

        # At least one real module outside the allow-list IS blocked (e.g. the
        # Accounts/Selling/etc. modules ERPNext seeds). Derive from DB so the
        # assertion stays correct regardless of which apps are installed.
        all_modules = {m.name for m in frappe.get_all("Module Def", fields=["name"])}
        expected_blocked = all_modules - allowed
        if expected_blocked:
            self.assertTrue(
                blocked & expected_blocked,
                msg="Expected at least one non-allow-list module to be blocked",
            )

    def test_set_member_user_modules_idempotent(self):
        # Running twice must not accumulate duplicate block_modules rows or crash.
        user = self._make_user()
        self.service.set_member_user_modules(user.name)
        first = len(frappe.get_doc("User", user.name).block_modules)
        self.service.set_member_user_modules(user.name)
        second = len(frappe.get_doc("User", user.name).block_modules)
        self.assertEqual(first, second)

    # ============================================================ create_verenigingen_member_role

    def test_create_member_role_when_already_exists_raises(self):
        """create_verenigingen_member_role has NO exists-guard -- it always attempts an
        insert, so on a seeded site (role present) it fails rather than silently no-ops.
        This exercises the real insert + failure-handling path; the failed insert rolls
        back, leaving the shared role untouched."""
        self.assertTrue(frappe.db.exists("Role", "Verenigingen Member"))
        with self.assertRaises(frappe.ValidationError) as ctx:
            self.service.create_verenigingen_member_role()
        # The refusal is the duplicate-key failure, not an unrelated error.
        self.assertIn("Failed to create Verenigingen Member role", str(ctx.exception))
        self.assertIn("Duplicate entry", str(ctx.exception))
        # The pre-existing shared role is unaffected by the failed attempt.
        self.assertTrue(frappe.db.exists("Role", "Verenigingen Member"))

    # ============================================================ singleton

    def test_singleton_accessor(self):
        self.assertIsInstance(get_member_role_service(), MemberRoleService)
