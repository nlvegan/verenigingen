# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""
#4245: the staff "Approve Volunteer" action queues a standalone volunteer's account.

A guest volunteer application queues nothing (account_deferral_service); approval is the explicit
action `approve_volunteer_application`, the Volunteer-form twin of Activate Volunteer on a Member. The
application is created through the real guest endpoint, then approved through the whitelisted
endpoint. The RQ push is withheld (a bench worker would race the assertions); rows are asserted.
"""

from unittest.mock import patch

import frappe

from verenigingen.api.volunteer_application import submit_volunteer_application
from verenigingen.services.volunteer.volunteer_approval_service import approve_volunteer_application
from verenigingen.tests.integration import test_application_record_approval as approval_base

ACR = "Account Creation Request"
UNAPPROVABLE = "This volunteer is not an application awaiting approval."


class TestApproveStandaloneVolunteer4245(approval_base.ApprovalCase):
    def setUp(self):
        super().setUp()
        previous_skip = frappe.flags.get("skip_volunteer_account_creation")
        self.addCleanup(setattr, frappe.flags, "skip_volunteer_account_creation", previous_skip)
        frappe.flags.skip_volunteer_account_creation = False
        # Mock justified: Infrastructure - the RQ push; a bench worker would race the assertions.
        patcher = patch("frappe.enqueue")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _apply_as_guest(self):
        email = f"approvevol.{frappe.generate_hash(length=8).lower()}@example.com"
        self._request_from_fresh_ip()
        with self.as_user("Guest"):
            result = submit_volunteer_application(
                first_name="Nova",
                last_name="Volunteer",
                email=email,
                birth_date="1990-05-01",
                motivation="help",
                time_commitment="11-20",
            )
        self.assertTrue(result.get("success"), result)
        name = frappe.db.get_value("Volunteer", {"email": email}, "name")
        self.track_doc("Volunteer", name)
        return name, email

    def _acrs(self, volunteer):
        rows = frappe.get_all(ACR, {"source_record": volunteer}, ["name", "role_profile", "request_type"])
        for row in rows:
            self.track_doc(ACR, row.name)
        return rows

    def _restricted_user(self):
        user = frappe.new_doc("User")
        user.email = f"nogate.{frappe.generate_hash(length=8).lower()}@example.com"
        user.first_name = "NoGate"
        user.send_welcome_email = 0
        # The Staff profile clears the HIGH security tier (a profile is what grants it), so the User-create
        # gate under test is what refuses.
        user.role_profile_name = "Verenigingen Staff"
        user.insert()
        self.track_doc("User", user.name)
        return user.name

    def test_approve_queues_exactly_one_request_with_the_volunteer_role_and_profile(self):
        name, email = self._apply_as_guest()
        self.assertEqual(self._acrs(name), [], "the guest submission itself queues nothing")

        with self.as_user("Administrator"):
            result = approve_volunteer_application(name)

        rows = self._acrs(name)
        self.assertEqual(len(rows), 1)
        self.assertEqual(result["request_name"], rows[0].name)
        self.assertEqual((rows[0].request_type, rows[0].role_profile), ("Volunteer", "Verenigingen Volunteer"))
        roles = frappe.get_all("Account Creation Request Role", {"parent": rows[0].name}, pluck="role")
        self.assertIn("Verenigingen Volunteer", roles)

    def test_a_second_approve_queues_no_second_request(self):
        name, _email = self._apply_as_guest()
        with self.as_user("Administrator"):
            approve_volunteer_application(name)
            with self.assertRaises(frappe.ValidationError) as ctx:
                approve_volunteer_application(name)
        self.assertIn(UNAPPROVABLE, str(ctx.exception))
        self.assertEqual(len(self._acrs(name)), 1)

    def test_a_caller_without_the_user_create_gate_is_refused_and_queues_nothing(self):
        name, _email = self._apply_as_guest()
        attacker = self._restricted_user()
        with self.as_user(attacker):
            self.assertFalse(frappe.has_permission("User", "create"), "fixture: the attacker lacks the gate")
            with self.assertRaises(frappe.PermissionError) as ctx:
                approve_volunteer_application(name)
        self.assertIn("not permitted to approve", str(ctx.exception))
        self.assertEqual(self._acrs(name), [])

    def test_unknown_and_real_volunteer_are_refused_alike_for_a_caller_without_the_gate(self):
        name, _email = self._apply_as_guest()
        attacker = self._restricted_user()
        seen = []
        for target in (name, "VOL-DOES-NOT-EXIST"):
            with self.as_user(attacker):
                log_length = len(frappe.local.message_log)
                queries = frappe.db.sql_list("SELECT COUNT(*) FROM `tabError Log`")
                with self.assertRaises(frappe.PermissionError) as ctx:
                    approve_volunteer_application(target)
                messages = [m.get("message") for m in frappe.local.message_log[log_length:]]
                del frappe.local.message_log[log_length:]
                seen.append((type(ctx.exception), str(ctx.exception), messages, queries))
        self.assertEqual(seen[0], seen[1])

    def test_unknown_and_unapprovable_volunteer_are_refused_alike_for_a_permitted_caller(self):
        name, _email = self._apply_as_guest()
        with self.as_user("Administrator"):
            approve_volunteer_application(name)
            outcomes = []
            for target in (name, "VOL-DOES-NOT-EXIST"):
                with self.assertRaises(frappe.ValidationError) as ctx:
                    approve_volunteer_application(target)
                outcomes.append((type(ctx.exception), str(ctx.exception)))
        self.assertEqual(outcomes[0], outcomes[1])

    def test_a_volunteer_linked_to_a_member_is_not_approved_here(self):
        """Control with a real row: a member's volunteer follows the member's approval / Activate."""
        name, _email = self._apply_as_guest()
        member = self.factory.create_test_member()
        self.track_doc("Member", member.name)
        frappe.db.set_value("Volunteer", name, "member", member.name)  # probe shortcut: link set directly
        with self.as_user("Administrator"):
            with self.assertRaises(frappe.ValidationError) as ctx:
                approve_volunteer_application(name)
        self.assertIn(UNAPPROVABLE, str(ctx.exception))
        self.assertEqual(self._acrs(name), [])

    def test_an_extra_role_the_caller_may_not_grant_is_refused(self):
        name, _email = self._apply_as_guest()
        with self.as_user("Administrator"):
            with self.assertRaises(frappe.PermissionError):
                approve_volunteer_application(name, additional_roles=["System Manager"])
        self.assertEqual(self._acrs(name), [])

    def test_the_endpoint_is_whitelisted_and_post_only(self):
        self.assertIn(approve_volunteer_application, frappe.whitelisted)
        frappe.is_whitelisted(approve_volunteer_application)  # raises PermissionError when refused
        self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[approve_volunteer_application], ("POST",))
