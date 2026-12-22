# Copyright (c) 2026, Veganisme.org and contributors
# For license information, please see license.txt

"""#3826 (maintainer ruling 2026-12-04 on #1294/#3822, additive): the bulk Account Creation Request
queueing (``queue_bulk_requests`` -> ``create_account_request`` -> ``link_existing_user``) links a Member to
a User that ALREADY exists (``detect_existing_user`` only ever answers a pre-existing User). The link adds
the Verenigingen Member profile on top of the user's roles and profiles; nothing is stripped, a disabled
account stays disabled and staff are told.

Real flow, no injected fault. Fixture shortcuts: the existing user is built through the User doc and the
Member email is aligned to it with set_value. No RQ worker is involved (CI has none, #4299): the request
this queues is processed inline with ``process_complete_pipeline``.
"""

import frappe

from verenigingen.services.account.account_creation_service import get_account_creation_service
from verenigingen.services.member.account.account_creation_manager import AccountCreationManager
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

# Two shipped profiles that carry neither System Manager (the #3218 staff path) nor the member role;
# "Verenigingen Staff" and "Verenigingen Volunteer" both include it, so they would hide the gap.
ACCOUNTS_PROFILE_3826 = "Accounts"
MEMBER_PROFILE_3826 = "Verenigingen Member"


class TestLinkExistingUserAdditive3826(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        if not frappe.get_meta("User").has_field("role_profiles"):
            self.skipTest("requires Frappe v16 User.role_profiles child table")
        self.svc = get_account_creation_service()
        self.tag = frappe.generate_hash(length=8)
        self.email = f"link3826-{self.tag}@example.com"
        self.member = self.create_test_member(first_name="Link", last_name=f"Three{self.tag}", status="Active")
        frappe.db.set_value("Member", self.member.name, {"email": self.email, "user": None})

    def _existing_user_3826(self, profiles=(), roles=(), enabled=True):
        user = self.create_test_user(
            self.email, roles=list(roles) or None, first_name=self.member.first_name, last_name=self.member.last_name
        )
        if profiles:
            user.set("role_profiles", [{"role_profile": p} for p in profiles])
            user.save()
        if not enabled:
            frappe.db.set_value("User", user.name, "enabled", 0)
        return user

    @staticmethod
    def _roles_3826(user_name):
        return set(frappe.get_all("Has Role", filters={"parent": user_name, "parenttype": "User"}, pluck="role"))

    @staticmethod
    def _profiles_3826(user_name):
        return set(
            frappe.get_all(
                "User Role Profile", filters={"parent": user_name, "parenttype": "User"}, pluck="role_profile"
            )
        )

    def _queue_3826(self, roles):
        """The real entry: the bulk queueing the Member list action calls."""
        frappe.local.message_log = []
        result = self.svc.queue_bulk_requests([self.member.name], roles=roles, role_profile=MEMBER_PROFILE_3826)
        self.assertEqual(result["validation_errors"], [], result)
        return result

    def _held_non_member_role_3826(self, user_name):
        """A role the user already holds, so the request needs no ACR and the link is the only step."""
        held = sorted(self._roles_3826(user_name) - {"All", "Guest", "Verenigingen Member"})
        self.assertTrue(held, "fixture user holds no role to request")
        return held[0]

    def test_link_adds_member_profile_and_keeps_existing_profiles_and_roles(self):
        user = self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826, "HR"])
        before_roles = self._roles_3826(user.name)
        before_profiles = self._profiles_3826(user.name)
        self.assertEqual(before_profiles, {ACCOUNTS_PROFILE_3826, "HR"})  # control: real rows to lose
        self.assertNotIn(MEMBER_PROFILE_3826, before_profiles)  # control: the member profile is not there yet
        self.assertNotIn("Verenigingen Member", before_roles)

        result = self._queue_3826([self._held_non_member_role_3826(user.name)])

        self.assertEqual((result["users_linked"], result["requests_created"]), (1, 0))
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "user"), user.name)
        self.assertEqual(self._profiles_3826(user.name), before_profiles | {MEMBER_PROFILE_3826})
        self.assertTrue(before_roles <= self._roles_3826(user.name), "an existing role was stripped")
        self.assertIn("Verenigingen Member", self._roles_3826(user.name))

    def test_link_keeps_direct_roles_of_an_existing_user(self):
        user = self._existing_user_3826(roles=["Accounts User", "Sales User"])

        self._queue_3826(["Accounts User"])

        self.assertTrue({"Accounts User", "Sales User", "Verenigingen Member"} <= self._roles_3826(user.name))
        frappe.get_doc("User", user.name).save()  # a plain later save keeps them too
        self.assertTrue({"Accounts User", "Sales User", "Verenigingen Member"} <= self._roles_3826(user.name))

    def test_disabled_existing_user_stays_disabled_and_staff_is_told(self):
        user = self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826], enabled=False)
        self.assertEqual(frappe.db.get_value("User", user.name, "enabled"), 0)  # control

        self._queue_3826([self._held_non_member_role_3826(user.name)])

        self.assertEqual(frappe.db.get_value("User", user.name, "enabled"), 0)
        self.assertEqual(self._profiles_3826(user.name), {ACCOUNTS_PROFILE_3826, MEMBER_PROFILE_3826})
        self.assertTrue(
            any("is disabled" in str(m) and user.name in str(m) for m in frappe.local.message_log),
            frappe.local.message_log,
        )

    def test_enabled_existing_user_gets_no_disabled_warning(self):
        user = self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826])

        self._queue_3826([self._held_non_member_role_3826(user.name)])

        self.assertFalse(any("is disabled" in str(m) for m in frappe.local.message_log))

    def test_default_roles_link_adds_member_access_at_once_and_needs_no_acr(self):
        # Default bulk call: the user lacks the requested member role. The link itself now supplies it,
        # so no ACR (and no worker) is needed for member access.
        user = self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826, "HR"])
        before_profiles = self._profiles_3826(user.name)

        result = self._queue_3826(["Verenigingen Member"])

        self.assertEqual((result["users_linked"], result["requests_created"]), (1, 0))
        self.assertEqual(self._profiles_3826(user.name), before_profiles | {MEMBER_PROFILE_3826})

    def test_link_followed_by_an_acr_keeps_everything(self):
        # A second, still missing role makes the link be followed by an ACR; it is processed inline.
        user = self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826, "HR"])
        before_roles = self._roles_3826(user.name)
        before_profiles = self._profiles_3826(user.name)

        result = self._queue_3826(["Verenigingen Member", "Verenigingen Volunteer"])

        self.assertEqual((result["users_linked"], result["requests_created"]), (0, 1))
        self.assertIn(MEMBER_PROFILE_3826, self._profiles_3826(user.name), "member access waits for a worker")
        AccountCreationManager(result["request_names"][0]).process_complete_pipeline()  # inline, no RQ worker
        self.assertTrue(before_profiles <= self._profiles_3826(user.name), "the ACR stripped a profile")
        self.assertTrue(before_roles <= self._roles_3826(user.name), "the ACR stripped a role")
        self.assertIn(MEMBER_PROFILE_3826, self._profiles_3826(user.name))

    def test_applicant_with_no_existing_user_is_unchanged(self):
        # Control: no User with that email -> nothing to link, the account is queued.
        self.assertFalse(frappe.db.exists("User", self.email))

        result = self._queue_3826(["Verenigingen Member"])

        self.assertEqual((result["users_linked"], result["requests_created"]), (0, 1))
        self.assertFalse(frappe.db.get_value("Member", self.member.name, "user"))

    def _volunteer_of_member_3826(self):
        volunteer = self.create_test_volunteer(self.member.name)
        frappe.db.set_value("Volunteer", volunteer.name, "user", None)
        self.assertFalse(frappe.db.get_value("Volunteer", volunteer.name, "user"))  # control: unlinked to start
        return volunteer

    def _process_any_acr_3826(self, result):
        """Run the queued ACR inline (no RQ worker in CI, #4299), if the bulk call queued one."""
        for request_name in result["request_names"]:
            AccountCreationManager(request_name).process_complete_pipeline()

    def test_member_with_volunteer_links_the_volunteer_user_inline_without_an_acr(self):
        # Round 3: the Volunteer link is done inline at link time (volunteer_user_sync's blank-only rule),
        # followed by the role-profile recalculation; no ACR is queued just for it, because the ACR
        # pipeline's profile attach strips directly held roles (#1293).
        user = self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826])
        volunteer = self._volunteer_of_member_3826()

        result = self._queue_3826(["Verenigingen Member"])

        self.assertEqual((result["users_linked"], result["requests_created"]), (1, 0), result)
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "user"), user.name)
        self.assertEqual(frappe.db.get_value("Volunteer", volunteer.name, "user"), user.name)
        # The calculator derives the Volunteer profile for an Active Volunteer in place of the plain Member
        # profile it supersedes (the Volunteer profile carries the member role); the held profile stays.
        self.assertEqual(self._profiles_3826(user.name), {ACCOUNTS_PROFILE_3826, "Verenigingen Volunteer"})
        self.assertIn("Verenigingen Member", self._roles_3826(user.name))

    def test_direct_roles_survive_link_volunteer_link_and_any_acr(self):
        # The strip measured on #3826 round 2: direct roles (no profile) + an Active Volunteer. Real flow:
        # queue_bulk_requests, then the ACR pipeline for whatever request it queued.
        user = self._existing_user_3826(roles=["Accounts User", "Sales User"])
        volunteer = self._volunteer_of_member_3826()
        self.assertEqual(frappe.db.get_value("Volunteer", volunteer.name, "status"), "Active")  # control
        self.assertEqual(self._profiles_3826(user.name), set())  # control: direct roles only

        result = self._queue_3826(["Verenigingen Member"])
        self._process_any_acr_3826(result)

        roles = self._roles_3826(user.name)
        self.assertTrue({"Accounts User", "Sales User"} <= roles, f"direct roles stripped: {sorted(roles)}")
        self.assertIn("Verenigingen Member", roles)
        self.assertEqual(frappe.db.get_value("Volunteer", volunteer.name, "user"), user.name)
        self.assertIn("Verenigingen Volunteer", self._profiles_3826(user.name))
        self.assertIn("Verenigingen Volunteer", roles)

    def test_volunteer_with_a_different_user_is_not_repointed(self):
        # Control with a real row: blank-only rule, an independent Volunteer account is left alone.
        user = self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826])
        volunteer = self._volunteer_of_member_3826()
        other = self.create_test_user(f"own3826-{self.tag}@example.com")
        frappe.db.set_value("Volunteer", volunteer.name, "user", other.name)

        self._queue_3826(["Verenigingen Member"])

        self.assertEqual(frappe.db.get_value("Member", self.member.name, "user"), user.name)
        self.assertEqual(frappe.db.get_value("Volunteer", volunteer.name, "user"), other.name)

    def test_retired_volunteer_is_linked_but_derives_no_volunteer_profile(self):
        # Decision: the link is an identity link (volunteer_user_sync and the ACR pipeline both link
        # regardless of status), so it is made; access follows status, and the calculator derives the
        # Volunteer profile only for Active/Onboarding, so a Retired Volunteer gets none.
        user = self._existing_user_3826(roles=["Accounts User"])
        volunteer = self._volunteer_of_member_3826()
        frappe.db.set_value("Volunteer", volunteer.name, "status", "Retired")

        result = self._queue_3826(["Verenigingen Member"])
        self._process_any_acr_3826(result)

        self.assertEqual(frappe.db.get_value("Volunteer", volunteer.name, "user"), user.name)
        self.assertNotIn("Verenigingen Volunteer", self._profiles_3826(user.name))
        self.assertIn("Accounts User", self._roles_3826(user.name))

    def test_validate_member_for_account_agrees_with_check_missing_artifacts(self):
        # The two used to repeat the same artifact logic; validate now delegates, so a linked user with an
        # unlinked Volunteer is "complete" in both and no ACR is queued for the link alone.
        user = self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826, MEMBER_PROFILE_3826])
        self._volunteer_of_member_3826()
        frappe.db.set_value("Member", self.member.name, "user", user.name)
        member = frappe.get_doc("Member", self.member.name)
        roles = ["Verenigingen Member"]

        needs, missing = self.svc._check_missing_artifacts(user.name, member.name, roles, False)
        valid, message = self.svc.validate_member_for_account(member, roles=[{"role": r} for r in roles])

        self.assertEqual((needs, missing), (False, []))
        self.assertFalse(valid, message)
        self.assertIn("already has complete account setup", message)

    def test_member_without_volunteer_stays_inline_only(self):
        # Control: same call, no Volunteer row -> nothing for an ACR to do.
        self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826])
        self.assertFalse(frappe.db.exists("Volunteer", {"member": self.member.name}))

        result = self._queue_3826(["Verenigingen Member"])

        self.assertEqual((result["users_linked"], result["requests_created"]), (1, 0), result)

    def test_member_with_already_linked_volunteer_stays_inline_only(self):
        # Control with a real row: a Volunteer whose user is already set needs no ACR.
        user = self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826])
        volunteer = self._volunteer_of_member_3826()
        frappe.db.set_value("Volunteer", volunteer.name, "user", user.name)

        result = self._queue_3826(["Verenigingen Member"])

        self.assertEqual((result["users_linked"], result["requests_created"]), (1, 0), result)

    def test_grant_survives_a_later_rollback_in_the_same_bulk_loop(self):
        # Member A links (+ grant). Member B then fails at its ACR insert, whose except does
        # frappe.db.rollback(). A's grant must already be committed. Fault injected: B's ACR insert is
        # made to raise (patch on the Account Creation Request insert), everything else is the real flow.
        from unittest.mock import patch

        user = self._existing_user_3826(profiles=[ACCOUNTS_PROFILE_3826])
        member_b = self.create_test_member(first_name="Link", last_name=f"Other{self.tag}", status="Active")
        frappe.db.set_value("Member", member_b.name, {"email": f"nouser3826-{self.tag}@example.com", "user": None})
        self.assertNotIn(MEMBER_PROFILE_3826, self._profiles_3826(user.name))  # control

        from frappe.model.document import Document

        real_insert = Document.insert

        def failing_insert(doc, *a, **kw):
            if doc.doctype == "Account Creation Request":
                raise frappe.ValidationError("forced ACR insert failure (test)")
            return real_insert(doc, *a, **kw)

        frappe.local.message_log = []
        with patch.object(Document, "insert", failing_insert):
            result = self.svc.queue_bulk_requests(
                [self.member.name, member_b.name], roles=["Verenigingen Member"], role_profile=MEMBER_PROFILE_3826
            )

        self.assertEqual(result["users_linked"], 1, result)  # A linked, B failed after its rollback
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "user"), user.name)
        self.assertIn(MEMBER_PROFILE_3826, self._profiles_3826(user.name), "the rollback dropped A's grant")
        self.assertIn("Verenigingen Member", self._roles_3826(user.name))
