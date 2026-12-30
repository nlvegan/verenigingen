"""The patch that takes Accounts User off existing users of the Staff profile."""

import frappe

from verenigingen.patches.v2_2.staff_profile_without_accounts_user import (
    PROFILE,
    READING_ROLE,
    ROLE,
    execute,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase, suspend_insert_capture

BOARD = "Verenigingen Chapter Board Member"
WEBHOOK = "Verenigingen Webhook User"


class TestStaffProfileWithoutAccountsUserPatch(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        # A site that has not run the patch: the profile lists the role and its users hold it
        self._hand_out_spu(PROFILE, "Role Profile")
        frappe.db.delete("Has Role", {"parent": PROFILE, "role": READING_ROLE})
        frappe.clear_document_cache("Role Profile", PROFILE)
        self.staff_only = self._holder_spu(PROFILE)
        self.assertTrue(self._holds_spu(self.staff_only), "setup")

    def _holder_spu(self, *profiles):
        email = f"spu-{frappe.generate_hash(length=8)}0@example.com"
        frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Spu",
                "send_welcome_email": 0,
                "role_profiles": [{"role_profile": profile} for profile in profiles],
            }
        ).insert()
        return email

    def _hand_out_spu(self, parent, parenttype):
        row = {"parent": parent, "parenttype": parenttype, "role": ROLE}
        if not frappe.db.exists("Has Role", row):
            frappe.get_doc({"doctype": "Has Role", "parentfield": "roles", **row}).insert()

    def _holds_spu(self, parent):
        return bool(frappe.db.exists("Has Role", {"parent": parent, "role": ROLE}))

    def _notes_spu(self, user):
        found = frappe.get_all("Comment", {"reference_doctype": "User", "reference_name": user}, pluck="content")
        return [note for note in found if ROLE in note]

    def test_a_staff_user_loses_the_role_keeps_the_rest_and_gets_a_note(self):
        before = set(frappe.get_all("Has Role", {"parent": self.staff_only}, pluck="role"))
        execute()
        after = set(frappe.get_all("Has Role", {"parent": self.staff_only}, pluck="role"))
        self.assertEqual(after, before - {ROLE} | {READING_ROLE})
        self.assertNotIn(ROLE, frappe.get_roles(self.staff_only))
        self.assertIn(READING_ROLE, frappe.get_roles(self.staff_only))
        self.assertEqual(len(self._notes_spu(self.staff_only)), 1)

    def test_the_profile_loses_the_role_and_keeps_the_rest(self):
        before = set(frappe.get_all("Has Role", {"parent": PROFILE}, pluck="role"))
        execute()
        self.assertEqual(set(frappe.get_all("Has Role", {"parent": PROFILE}, pluck="role")), before - {ROLE} | {READING_ROLE})

    def test_the_reading_role_is_made_when_the_site_does_not_have_it(self):
        """The patch runs before the fixtures that ship the role."""
        frappe.db.delete("Role", {"name": READING_ROLE})
        frappe.clear_document_cache("Role", READING_ROLE)
        # The drain deletes by name what a test inserted, and would take the site's own role with it
        with suspend_insert_capture():
            execute()
        self.assertEqual(frappe.db.get_value("Role", READING_ROLE, "desk_access"), 1)
        self.assertIn(READING_ROLE, frappe.get_roles(self.staff_only))

    def test_a_board_member_who_is_also_staff_loses_it(self):
        """The board patch left the role here, because the Staff profile still gave it."""
        both = self._holder_spu(BOARD, PROFILE)
        self.assertTrue(self._holds_spu(both), "setup")
        execute()
        self.assertFalse(self._holds_spu(both))

    def test_a_user_whose_other_profile_gives_the_role_keeps_it(self):
        self.assertTrue(self._holds_spu(WEBHOOK), "setup: the webhook profile gives the role")
        both = self._holder_spu(WEBHOOK, PROFILE)
        in_old_field = self._holder_spu(PROFILE)
        frappe.db.set_value("User", in_old_field, "role_profile_name", WEBHOOK, update_modified=False)
        execute()
        for user in (both, in_old_field):
            self.assertTrue(self._holds_spu(user))
            self.assertIn(READING_ROLE, frappe.get_roles(user))
            self.assertEqual(self._notes_spu(user), [])

    def test_users_of_other_profiles_are_untouched(self):
        webhook = self._holder_spu(WEBHOOK)
        by_hand = self._holder_spu("Verenigingen Volunteer")
        self._hand_out_spu(by_hand, "User")
        execute()
        self.assertTrue(self._holds_spu(webhook))
        self.assertTrue(self._holds_spu(by_hand))
        for user in (webhook, by_hand):
            self.assertNotIn(READING_ROLE, frappe.get_roles(user))

    def test_the_profile_in_the_old_field_counts(self):
        user = self._holder_spu()
        frappe.db.set_value("User", user, "role_profile_name", PROFILE, update_modified=False)
        self._hand_out_spu(user, "User")
        execute()
        self.assertFalse(self._holds_spu(user))

    def test_a_disabled_user_is_treated_the_same(self):
        frappe.db.set_value("User", self.staff_only, "enabled", 0)
        execute()
        self.assertFalse(self._holds_spu(self.staff_only))

    def test_a_second_run_changes_nothing(self):
        modified = frappe.db.get_value("User", self.staff_only, "modified")
        execute()
        execute()
        self.assertEqual(len(self._notes_spu(self.staff_only)), 1)
        self.assertEqual(frappe.db.get_value("User", self.staff_only, "modified"), modified)
        for parent in (PROFILE, self.staff_only):
            self.assertEqual(frappe.db.count("Has Role", {"parent": parent, "role": READING_ROLE}), 1)

    def test_a_row_of_a_user_that_is_gone_does_not_stop_the_patch(self):
        ghost = f"spu-ghost-{frappe.generate_hash(length=8)}0@example.com"
        frappe.get_doc(
            {
                "doctype": "User Role Profile",
                "parent": ghost,
                "parenttype": "User",
                "parentfield": "role_profiles",
                "role_profile": PROFILE,
            }
        ).db_insert()
        self._hand_out_spu(ghost, "User")
        execute()
        self.assertFalse(self._holds_spu(self.staff_only))
