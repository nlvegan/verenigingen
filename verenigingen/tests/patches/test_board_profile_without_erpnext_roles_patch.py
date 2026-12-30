# -*- coding: utf-8 -*-
"""The patch that takes Accounts User, Sales User and Purchase User off existing board users.

A fixture import rewrites the Role Profile, but a user keeps its stored roles until its next save, so the
patch removes them at deploy time. It must leave a role in place when ANOTHER profile of the same user
supplies it (built here: the Staff profile carried all three), must not touch users who are not on the board profile,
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
        # The Staff profile stands for "another profile that supplies them". It shipped Accounts User when the
        # patch was written and no longer does, so that is built here too.
        self._give("Verenigingen Staff", "Role Profile", ROLES)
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

    def _notes(self, user):
        return frappe.get_all(
            "Comment", {"reference_doctype": "User", "reference_name": user, "comment_type": "Info"}, pluck="content"
        )

    def test_a_user_who_loses_roles_gets_a_note_naming_them(self):
        execute()
        notes = [note for note in self._notes(self.board_only) if "accounting roles" in note]
        self.assertEqual(len(notes), 1)
        for role in ROLES:
            self.assertIn(role, notes[0])

    def test_a_user_who_loses_nothing_gets_no_note(self):
        execute()
        self.assertEqual([n for n in self._notes(self.board_and_staff) if "accounting roles" in n], [])
        self.assertEqual([n for n in self._notes(self.other) if "accounting roles" in n], [])

    def test_a_role_given_by_hand_goes_and_is_noted(self):
        """A treasurer on the board profile who was given Accounts User by hand: the patch removes it,
        and the note is how an administrator finds out."""
        treasurer = self._user_with_profiles("PatchTreasurer", PROFILE)
        frappe.db.delete("Has Role", {"parent": treasurer, "parenttype": "User", "role": ["in", ROLES]})
        self._give(treasurer, "User", ["Accounts User"])
        execute()
        self.assertEqual(self._held(treasurer), set())
        self.assertIn("Accounts User", " ".join(self._notes(treasurer)))

    def test_a_disabled_user_is_treated_the_same(self):
        disabled = self._user_with_profiles("PatchDisabled", PROFILE)
        self._give(disabled, "User", ROLES)
        frappe.db.set_value("User", disabled, "enabled", 0)
        execute()
        self.assertEqual(self._held(disabled), set())

    def test_a_second_run_changes_nothing(self):
        execute()
        snapshot = {
            user: sorted(frappe.get_all("Has Role", {"parent": user, "parenttype": "User"}, pluck="role"))
            for user in (self.board_only, self.board_and_staff, self.other)
        }
        modified = frappe.db.get_value("User", self.board_only, "modified")
        notes = self._notes(self.board_only)
        execute()
        self.assertEqual(self._notes(self.board_only), notes, "no second note")
        for user, roles in snapshot.items():
            self.assertEqual(
                sorted(frappe.get_all("Has Role", {"parent": user, "parenttype": "User"}, pluck="role")), roles
            )
        self.assertEqual(frappe.db.get_value("User", self.board_only, "modified"), modified)

    def test_a_row_of_a_user_that_no_longer_exists_does_not_stop_the_patch(self):
        """An orphaned child row (its User deleted by hand) with roles still attached must be skipped:
        the note needs the User, and one orphan must not leave the real users of the profile untouched."""
        ghost = f"patch-ghost-{frappe.generate_hash(length=8)}0@example.com"
        frappe.get_doc(
            {
                "doctype": "User Role Profile",
                "parent": ghost,
                "parenttype": "User",
                "parentfield": "role_profiles",
                "role_profile": PROFILE,
            }
        ).db_insert()
        self._give(ghost, "User", ROLES)
        self.assertFalse(frappe.db.exists("User", ghost), "setup: the user exists")
        execute()
        self.assertEqual(self._held(self.board_only), set(), "the real holder still loses the roles")
        self.assertEqual(self._held(ghost), set(ROLES), "nothing is done for a user that is not there")

    def _legacy_only_holder(self, label, profile):
        """A user that has `profile` only in the deprecated role_profile_name field (a direct write, as
        Frappe's own comment on that field allows), with no row in the role_profiles table."""
        user = self._user_with_profiles(label)
        frappe.db.set_value("User", user, "role_profile_name", profile, update_modified=False)
        self._give(user, "User", ROLES)
        self.assertFalse(
            frappe.get_all("User Role Profile", {"parent": user, "parenttype": "User"}), "setup: a profile row exists"
        )
        return user

    def test_a_user_with_the_board_profile_only_in_the_old_field_loses_the_roles(self):
        user = self._legacy_only_holder("PatchLegacy", PROFILE)
        execute()
        self.assertEqual(self._held(user), set())

    def test_a_legacy_field_naming_another_profile_still_protects_its_roles(self):
        user = self._user_with_profiles("PatchLegacyStaff", PROFILE)
        self._give(user, "User", ROLES)
        frappe.db.set_value("User", user, "role_profile_name", "Verenigingen Staff", update_modified=False)
        execute()
        self.assertEqual(self._held(user), set(ROLES))
