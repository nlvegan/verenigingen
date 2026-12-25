# -*- coding: utf-8 -*-
"""The patch that takes Accounts User, Sales User and Purchase User off existing board users.

A fixture import rewrites the Role Profile, but a user keeps its stored roles until its next save, so the
patch removes them at deploy time. It must leave a role in place when ANOTHER profile of the same user
supplies it (the Staff profile carries all three), must not touch users who are not on the board profile,
and must be a no-op the second time.
"""

import frappe

from verenigingen.patches.v2_2.board_profile_without_erpnext_roles import PROFILE, ROLES, execute
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase


class TestBoardProfileWithoutErpnextRolesPatch(EnhancedTestCase):
    def _user_with_profiles(self, label, *profiles):
        email = f"{label}-{frappe.generate_hash(length=8)}0@example.com"
        user = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": label,
                "send_welcome_email": 0,
                "role_profiles": [{"role_profile": profile} for profile in profiles],
            }
        )
        user.flags.ignore_permissions = True
        user.insert()
        return email

    def _held(self, user):
        return set(frappe.get_all("Has Role", {"parent": user, "parenttype": "User"}, pluck="role")) & set(ROLES)

    def _profile_roles(self):
        return set(frappe.get_all("Has Role", {"parent": PROFILE, "parenttype": "Role Profile"}, pluck="role"))

    def _give(self, parent, parenttype, roles):
        for role in roles:
            if not frappe.db.exists("Has Role", {"parent": parent, "parenttype": parenttype, "role": role}):
                frappe.get_doc(
                    {
                        "doctype": "Has Role",
                        "parent": parent,
                        "parenttype": parenttype,
                        "parentfield": "roles",
                        "role": role,
                    }
                ).insert()

    def setUp(self):
        super().setUp()
        # The state of a site that has not run the patch: the profile lists the three roles and the users
        # of the profile hold them. A fresh site ships the new profile, so this is built here, not assumed.
        self._give(PROFILE, "Role Profile", ROLES)
        self.board_only = self._user_with_profiles("PatchBoard", PROFILE)
        self.board_and_staff = self._user_with_profiles("PatchBoardStaff", PROFILE, "Verenigingen Staff")
        self.other = self._user_with_profiles("PatchOther", "Verenigingen Staff")
        self._give(self.board_only, "User", ROLES)
        self._give(self.board_and_staff, "User", ROLES)
        staff_roles = set(frappe.get_all("Has Role", {"parent": "Verenigingen Staff", "parenttype": "Role Profile"}, pluck="role"))
        self.assertTrue(set(ROLES) <= staff_roles, "setup: the Staff profile no longer supplies the three roles")
        self.assertEqual(self._held(self.board_only), set(ROLES))
        self.assertEqual(self._held(self.board_and_staff), set(ROLES))
        self.assertEqual(self._held(self.other), set(ROLES))

    def test_a_board_only_user_loses_the_roles(self):
        execute()
        self.assertEqual(self._held(self.board_only), set())

    def test_a_user_whose_other_profile_supplies_them_keeps_them(self):
        execute()
        self.assertEqual(self._held(self.board_and_staff), set(ROLES))

    def test_a_user_not_on_the_board_profile_is_untouched(self):
        execute()
        self.assertEqual(self._held(self.other), set(ROLES))

    def test_the_profile_itself_loses_the_roles_and_keeps_the_rest(self):
        before = self._profile_roles()
        execute()
        self.assertEqual(self._profile_roles(), before - set(ROLES))
        self.assertIn("Verenigingen Chapter Board Member", self._profile_roles())

    def test_a_second_run_changes_nothing(self):
        execute()
        snapshot = {
            user: sorted(frappe.get_all("Has Role", {"parent": user, "parenttype": "User"}, pluck="role"))
            for user in (self.board_only, self.board_and_staff, self.other)
        }
        modified = frappe.db.get_value("User", self.board_only, "modified")
        execute()
        for user, roles in snapshot.items():
            self.assertEqual(
                sorted(frappe.get_all("Has Role", {"parent": user, "parenttype": "User"}, pluck="role")), roles
            )
        self.assertEqual(frappe.db.get_value("User", self.board_only, "modified"), modified)
