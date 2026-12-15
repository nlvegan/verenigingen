# Copyright (c) 2026, Veganisme.org and contributors
# For license information, please see license.txt

"""#3822 (maintainer ruling 2026-12-04, additive, same rule as #1294): when an application is APPROVED
and the applicant's email already belongs to a User, the approval links the Member to that user and adds
the Verenigingen Member profile on top of the user's roles and profiles. Nothing is stripped; a disabled
account stays disabled and staff are told.

Real flow, no injected fault: submit_application as Guest -> confirm -> approve_application, through
``create_secure_user_account_for_member``'s "linked_existing" branch. Fixtures build the existing user
through the User doc, as an admin would assign roles and profiles.
"""

import frappe

from verenigingen.services.member.account.member_role_service import MemberRoleService
from verenigingen.tests.integration.test_application_record_approval import SUBMISSION, ApprovalCase

STAFF_PROFILE_3822 = "Verenigingen Staff"  # no System Manager, so the staff (#3218) path does not apply
MEMBER_PROFILE_3822 = "Verenigingen Member"


class TestApprovalLinksExistingUserAdditively3822(ApprovalCase):
    def setUp(self):
        super().setUp()
        if not frappe.get_meta("User").has_field("role_profiles"):
            self.skipTest("requires Frappe v16 User.role_profiles child table")

    def _existing_user_3822(self, profiles=(), roles=(), enabled=True):
        user = self.create_test_user(self.email, roles=list(roles) or None)
        if profiles:
            user.set("role_profiles", [{"role_profile": p} for p in profiles])
            user.save()
        if not enabled:
            frappe.db.set_value("User", user.name, "enabled", 0)
        return user

    @staticmethod
    def _roles_3822(user_name):
        return set(frappe.get_all("Has Role", filters={"parent": user_name, "parenttype": "User"}, pluck="role"))

    @staticmethod
    def _profiles_3822(user_name):
        return set(
            frappe.get_all(
                "User Role Profile", filters={"parent": user_name, "parenttype": "User"}, pluck="role_profile"
            )
        )

    def _approve_3822(self, user=None):
        frappe.local.message_log = []
        name = self._stage_and_confirm()
        result = self._approve_as(name, user=user)
        self.assertTrue(result["success"], result)
        member = frappe.db.get_value(SUBMISSION, name, "member")
        return member, result

    def test_approval_adds_member_profile_and_keeps_existing_profiles_and_roles(self):
        user = self._existing_user_3822(profiles=[STAFF_PROFILE_3822, "HR"])
        before_roles = self._roles_3822(user.name)
        before_profiles = self._profiles_3822(user.name)
        self.assertEqual(before_profiles, {STAFF_PROFILE_3822, "HR"})  # control: real rows to lose
        self.assertNotIn(MEMBER_PROFILE_3822, before_profiles)  # control: the member profile is not already there

        member, result = self._approve_3822()

        self.assertEqual(result.get("user_account_status"), "linked")
        self.assertEqual(frappe.db.get_value("Member", member, "user"), user.name)
        self.assertEqual(self._profiles_3822(user.name), before_profiles | {MEMBER_PROFILE_3822})
        self.assertTrue(before_roles <= self._roles_3822(user.name), "an existing role was stripped")
        self.assertIn("Verenigingen Member", self._roles_3822(user.name))

    def test_approval_keeps_direct_roles_of_an_existing_user(self):
        user = self._existing_user_3822(roles=["Accounts User", "Sales User"])

        self._approve_3822()

        self.assertTrue(
            {"Accounts User", "Sales User", "Verenigingen Member"} <= self._roles_3822(user.name)
        )
        frappe.get_doc("User", user.name).save()  # a plain later save keeps them too
        self.assertTrue(
            {"Accounts User", "Sales User", "Verenigingen Member"} <= self._roles_3822(user.name)
        )

    def test_disabled_existing_user_stays_disabled_and_staff_is_told(self):
        user = self._existing_user_3822(profiles=[STAFF_PROFILE_3822], enabled=False)
        self.assertEqual(frappe.db.get_value("User", user.name, "enabled"), 0)  # control

        self._approve_3822()

        self.assertEqual(frappe.db.get_value("User", user.name, "enabled"), 0)
        self.assertIn(MEMBER_PROFILE_3822, self._profiles_3822(user.name))
        self.assertIn(STAFF_PROFILE_3822, self._profiles_3822(user.name))
        self.assertTrue(
            any("is disabled" in str(m) and user.name in str(m) for m in frappe.local.message_log),
            frappe.local.message_log,
        )

    def test_enabled_existing_user_gets_no_disabled_warning(self):
        self._existing_user_3822(profiles=[STAFF_PROFILE_3822])

        self._approve_3822()

        self.assertFalse(any("is disabled" in str(m) for m in frappe.local.message_log))

    def test_chapter_board_approver_gets_the_same_additive_result(self):
        # Least-privileged real caller: a chapter board member holds no User write permission of their own.
        board = self.create_test_board_member(self.chapter.name, permissions_level="Admin")
        user = self._existing_user_3822(profiles=[STAFF_PROFILE_3822])
        before_profiles = self._profiles_3822(user.name)

        self._approve_3822(user=board.user)

        self.assertEqual(self._profiles_3822(user.name), before_profiles | {MEMBER_PROFILE_3822})
        self.assertIn("Verenigingen Member", self._roles_3822(user.name))

    def test_applicant_with_no_existing_user_is_unchanged(self):
        # Control: no User with that email -> the account is queued, nothing is linked.
        self.assertFalse(frappe.db.exists("User", self.email))

        member, result = self._approve_3822()

        self.assertEqual(result.get("user_account_status"), "queued")
        self.assertFalse(frappe.db.get_value("Member", member, "user"))

    def test_board_approver_gets_the_role_fallback_for_an_existing_system_manager(self):
        # The role path (an unprofiled direct role makes attaching the profile unsafe) as the board approver.
        board = self.create_test_board_member(self.chapter.name, permissions_level="Admin")
        user = self._existing_user_3822(roles=["System Manager", "Accounts User"])
        before_roles = self._roles_3822(user.name)
        self.assertNotIn("Verenigingen Member", before_roles)  # control

        self._approve_3822(user=board.user)

        self.assertTrue(before_roles <= self._roles_3822(user.name), "an existing role was stripped")
        self.assertIn("Verenigingen Member", self._roles_3822(user.name))

    def _direct_call_without_user_write_3822(self, user):
        """add_member_roles_to_user as a caller with no User write, OUTSIDE the approval's follow-on scope."""
        # Guest: the unprivileged caller the doctype-level check refuses (a board member passes that
        # check, and is only stopped by the document-level save).
        self.assertFalse(frappe.has_permission("User", "write", user="Guest"))  # control
        with self.as_user("Guest"):
            return MemberRoleService().add_member_roles_to_user(user.name, linked_existing=True)

    def test_caller_without_user_write_outside_approval_adds_no_profile(self):
        user = self._existing_user_3822(profiles=[STAFF_PROFILE_3822])
        before = (self._profiles_3822(user.name), self._roles_3822(user.name))

        result = self._direct_call_without_user_write_3822(user)

        self.assertIsNone(result)  # the refusal is the PermissionError the method catches and answers None for
        self.assertEqual((self._profiles_3822(user.name), self._roles_3822(user.name)), before)

    def test_caller_without_user_write_outside_approval_grants_no_role_on_the_role_path(self):
        user = self._existing_user_3822(roles=["System Manager", "Accounts User"])
        before = self._roles_3822(user.name)

        result = self._direct_call_without_user_write_3822(user)

        self.assertIsNone(result)
        self.assertEqual(self._roles_3822(user.name), before)

    # --- #3828: the gate checks the TARGET user doc, not "any User doc is shared to me" ---

    def _plain_member_3828(self):
        """A session holding only "Verenigingen Member": the self-share gives it doc-less User write."""
        plain = self.create_test_user(f"plain-3828-{frappe.generate_hash(length=6)}@example.com", roles=["Verenigingen Member"])
        self.assertEqual(self._roles_3822(plain.name) - {"Guest", "All"}, {"Verenigingen Member"})  # control
        # The hole: doc-less passes (self-share), per-doc does not for another user.
        self.assertTrue(frappe.has_permission("User", "write", user=plain.name))
        return plain

    def test_plain_member_cannot_grant_the_member_role_to_another_users_account(self):
        plain = self._plain_member_3828()
        victim = self._existing_user_3822(roles=["System Manager", "Accounts User"])
        before = self._roles_3822(victim.name)
        self.assertNotIn("Verenigingen Member", before)  # control: there is something to grant
        with self.as_user(plain.name):
            # control, read after the switch (cache guard): no doc-level write on the victim
            self.assertFalse(frappe.has_permission("User", "write", doc=victim.name, user=plain.name))
            result = MemberRoleService().add_member_roles_to_user(victim.name, linked_existing=True)

        self.assertIsNone(result)
        self.assertEqual(self._roles_3822(victim.name), before)

    def test_plain_member_targeting_their_own_account_is_refused(self):
        # #3828 ruling: the gate admits the critical tier, System Manager and the approval bypass only.
        # A plain member is none of them, and their own doc being writable to them (self-share) does not
        # count, so self-linking outside the approval is refused too.
        plain = self._plain_member_3828()
        before = self._roles_3822(plain.name)
        with self.as_user(plain.name):
            # control, read after the switch (cache guard): their own doc IS writable to them
            self.assertTrue(frappe.has_permission("User", "write", doc=plain.name, user=plain.name))
            result = MemberRoleService().add_member_roles_to_user(plain.name, linked_existing=True)

        self.assertIsNone(result)
        self.assertEqual(self._roles_3822(plain.name), before)

    def test_system_manager_may_add_the_member_role_to_another_user(self):
        manager = self.create_test_user(f"sm-3828-{frappe.generate_hash(length=6)}@example.com", roles=["System Manager"])
        victim = self._existing_user_3822(roles=["Accounts User"])

        with self.as_user(manager.name):
            result = MemberRoleService().add_member_roles_to_user(victim.name, linked_existing=True)

        self.assertEqual(result, victim.name)
        self.assertIn("Verenigingen Member", self._roles_3822(victim.name))

    def test_critical_tier_caller_links_an_existing_user_through_create_user_for_member(self):
        # Real flow as the least-privileged critical-tier caller: a National Board Member PROFILE
        # holder (critical tier, no System Manager role) has no doc-level write on another user's User doc.
        from verenigingen.services.member.account.member_user_account_service import MemberUserAccountService

        admin = self.create_test_user(f"va-3828-{frappe.generate_hash(length=6)}@example.com")
        admin.append("role_profiles", {"role_profile": "Verenigingen National Board Member"})
        admin.save(ignore_permissions=True)
        tag = frappe.generate_hash(length=6)
        member = self.create_test_member(
            first_name="Crit", last_name=f"Tier{tag}", email=f"crit3828.{tag}@test.invalid", status="Active"
        )
        victim = self.create_test_user(member.email, roles=["Accounts User"])
        self.assertNotIn("Verenigingen Member", self._roles_3822(victim.name))  # control

        with self.as_user(admin.name):
            # controls, read after the switch (cache guard): critical tier without System Manager,
            # and no doc-level write on the victim's User doc
            self.assertNotIn("System Manager", frappe.get_roles(admin.name))
            self.assertFalse(frappe.has_permission("User", "write", doc=victim.name, user=admin.name))
            name, action = MemberUserAccountService().create_user_for_member(member, silent=True)

        self.assertEqual((name, action), (victim.name, "linked_existing"))
        self.assertIn("Verenigingen Member", self._roles_3822(victim.name))
