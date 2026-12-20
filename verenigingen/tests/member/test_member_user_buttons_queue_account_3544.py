# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt

"""
#3544 review ruling (2026-12-14): the Member form's three user-account buttons queue an Account Creation
Request instead of inserting the User through `secure_document_operation` escalation, which needs a creation
user holding System Manager (forbidden since #3544).

Driven through the real endpoints as a Treasurer-profile user: it passes the endpoints' ADMIN security tier
but has no User:create, and the creation user (seeded, no System Manager) cannot create a User either. The
queued request is then run through the job the button enqueued, as that same user.
"""

from unittest.mock import patch

import frappe

from verenigingen.api.member.general_api import create_member_user_account
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
from verenigingen.verenigingen.doctype.member.member import create_organization_user, create_user

ACR = "Account Creation Request"
USER_INSERT_ERROR = "Secure Operation Failed: insert on User"


class TestMemberUserButtonsQueueAccount3544(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        tag = frappe.generate_hash(length=8).lower()
        self.treasurer = self.create_test_user_with_roles(
            email=f"treas3544.{tag}@example.com", roles=["Verenigingen Treasurer"]
        )
        grant_matching_role_profiles(self.treasurer.email, "Verenigingen Treasurer")
        self.member = self.create_test_member(
            first_name="Button", last_name=f"Member{tag}", email=f"button3544.{tag}@example.com"
        )
        frappe.db.set_value("Member", self.member.name, "user", None)
        self.member.reload()
        creation_user = frappe.db.get_single_value("Verenigingen Settings", "creation_user")
        # Preconditions, not assumptions: the shape this regression is about.
        self.assertNotIn("System Manager", frappe.get_roles(creation_user))
        self.assertFalse(frappe.has_permission("User", "create", user=self.treasurer.email))
        self.assertFalse(frappe.has_permission("User", "create", user=creation_user))
        # Mock justified: Infrastructure - the RQ push; the job is run explicitly below.
        patcher = patch("frappe.enqueue")
        self.enqueue = patcher.start()
        self.addCleanup(patcher.stop)
        self.errors_before = frappe.db.count("Error Log", {"method": USER_INSERT_ERROR})

    def _requests(self):
        rows = frappe.get_all(
            ACR, {"source_record": self.member.name}, ["name", "email", "requested_by", "status"]
        )
        for row in rows:
            self.track_doc(ACR, row.name)
        return rows

    def _assert_queued_and_creatable(self, email):
        requests = self._requests()
        self.assertEqual(len(requests), 1, "the button queues exactly one request")
        self.assertEqual(requests[0].email, email)
        self.assertEqual(requests[0].requested_by, self.treasurer.email)
        self.assertFalse(frappe.db.exists("User", email), "nothing is created in the request itself")
        self.assertEqual(frappe.db.count("Error Log", {"method": USER_INSERT_ERROR}), self.errors_before)
        self.assertTrue(self.enqueue.called, "the account job was enqueued")
        job = self.enqueue.call_args.args[0]
        with self.as_user(self.treasurer.email):
            frappe.get_attr(job)(request_name=requests[0].name)
        self.track_doc("User", email)
        self.assertTrue(frappe.db.exists("User", email), "the queued job creates the account")
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "user"), email)
        self.assertEqual(
            frappe.db.get_value("Member", self.member.name, "owner"),
            email,
            "a button-queued account owns the Member record, as the direct path made it",
        )

    def test_create_member_user_account_queues_the_account(self):
        with self.as_user(self.treasurer.email):
            result = create_member_user_account(self.member.name, send_welcome_email=False)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["meta"].get("action"), "queued")
        self._assert_queued_and_creatable(self.member.email)

    def test_member_create_user_queues_the_account(self):
        with self.as_user(self.treasurer.email):
            result = create_user(doc={"name": self.member.name})
        self.assertEqual(result[1], "queued")
        self._assert_queued_and_creatable(self.member.email)

    def test_create_organization_user_queues_the_account(self):
        org_email = f"org3544.{frappe.generate_hash(length=8).lower()}@example.com"
        with self.as_user(self.treasurer.email):
            result = create_organization_user(
                member=self.member.name, email=org_email, first_name="Org", last_name="Person"
            )
        self.assertTrue(result["success"], result)
        self.assertEqual(result["action"], "queued")
        self._assert_queued_and_creatable(org_email)

    def _run_job_and_count_welcome_mail(self, email):
        """Run the queued job as the Treasurer; return how many mails EnhancedTestCase captured for `email`
        (frappe.sendmail is the harness's stub, so the Email Queue holds no row)."""
        request = self._requests()[0]
        with self.as_user(self.treasurer.email):
            frappe.get_attr(self.enqueue.call_args.args[0])(request_name=request.name)
        self.track_doc("User", email)
        self.assertTrue(frappe.db.exists("User", email))
        return sum(1 for mail in self.captured_emails if email in (mail["recipients"] or []))

    def test_member_account_button_sends_the_welcome_mail_when_asked(self):
        """Maintainer ruling 2026-12-14: the queued account still gets its welcome email."""
        with self.as_user(self.treasurer.email):
            create_member_user_account(self.member.name, send_welcome_email=True)
        self.assertGreater(self._run_job_and_count_welcome_mail(self.member.email), 0)

    def test_member_account_button_sends_no_welcome_mail_when_declined(self):
        with self.as_user(self.treasurer.email):
            create_member_user_account(self.member.name, send_welcome_email=False)
        self.assertEqual(self._run_job_and_count_welcome_mail(self.member.email), 0)

    def test_member_create_user_button_sends_the_welcome_mail_by_default(self):
        with self.as_user(self.treasurer.email):
            create_user(doc={"name": self.member.name})
        self.assertGreater(self._run_job_and_count_welcome_mail(self.member.email), 0)

    def _organization_account_mail_count(self, send_welcome_email):
        org_email = f"org3544.{frappe.generate_hash(length=8).lower()}@example.com"
        with self.as_user(self.treasurer.email):
            create_organization_user(
                member=self.member.name,
                email=org_email,
                first_name="Org",
                last_name="Person",
                send_welcome_email=send_welcome_email,
            )
        return self._run_job_and_count_welcome_mail(org_email)

    def test_organization_user_button_sends_the_welcome_mail_when_asked(self):
        self.assertGreater(self._organization_account_mail_count(True), 0)

    def test_organization_user_button_sends_no_welcome_mail_when_declined(self):
        self.assertEqual(self._organization_account_mail_count(False), 0)

    def test_the_button_job_refuses_a_request_it_cannot_prove_is_the_callers_own_member_level_one(self):
        """Control with real rows: a request filed by someone else, and one above member level, are refused."""
        from verenigingen.services.member.account.account_creation_api import (
            process_button_account_creation_request,
        )

        self.expectErrorLog("Button Account Creation Refused")
        for profile, filed_by in (
            ("Verenigingen Member", "Administrator"),
            ("Verenigingen Administrator", self.treasurer.email),
            # The job's docstring says member level; the approval job's wider profile set also admits this one.
            ("Verenigingen Volunteer", self.treasurer.email),
        ):
            with self.as_user("Administrator"):
                request = frappe.get_doc(
                    {
                        "doctype": ACR,
                        "request_type": "Member",
                        "source_record": self.member.name,
                        "email": self.member.email,
                        "full_name": self.member.full_name,
                        "role_profile": profile,
                        "business_justification": "probe",
                        "requested_roles": [{"role": "Verenigingen Member"}],
                    }
                ).insert()
            frappe.db.set_value(ACR, request.name, "requested_by", filed_by)  # who filed it, as the job reads it
            self.track_doc(ACR, request.name)

            with self.as_user(self.treasurer.email):
                result = process_button_account_creation_request(request_name=request.name)

            self.assertFalse(result["success"], (profile, result))
            self.assertFalse(frappe.db.exists("User", self.member.email), profile)
            # A refused request fails visibly; left Queued it would block the member's next request.
            self.assertEqual(frappe.db.get_value(ACR, request.name, "status"), "Failed", profile)
            self.assertTrue(frappe.db.get_value(ACR, request.name, "failure_reason"), profile)
            frappe.db.delete(ACR, {"name": request.name})

    def _insert_member_request_for_4270(self, filed_by, profile="Verenigingen Member"):
        with self.as_user("Administrator"):
            request = frappe.get_doc(
                {
                    "doctype": ACR,
                    "request_type": "Member",
                    "source_record": self.member.name,
                    "email": self.member.email,
                    "full_name": self.member.full_name,
                    "role_profile": profile,
                    "business_justification": "probe",
                    "requested_roles": [{"role": "Verenigingen Member"}],
                }
            ).insert()
        frappe.db.set_value(ACR, request.name, "requested_by", filed_by)
        self.track_doc(ACR, request.name)
        return request.name

    def test_the_button_job_returns_the_standard_fail_result_for_a_request_deleted_after_queueing(self):
        """#4270: staff delete the queued request before the job runs. Real flow: queue via the button
        endpoint, delete the row, run the job the button enqueued. Same contract as the standard job:
        a fail result, no Error Log row, no raise."""
        from verenigingen.services.member.account.account_creation_api import (
            process_account_creation_request,
            process_button_account_creation_request,
        )

        with self.as_user(self.treasurer.email):
            create_member_user_account(self.member.name, send_welcome_email=False)
        (queued,) = self._requests()
        frappe.db.delete(ACR, {"name": queued.name})
        errors_before = frappe.db.count("Error Log", {"method": "Button Account Creation Refused"})

        with self.as_user(self.treasurer.email):
            result = process_button_account_creation_request(request_name=queued.name)
        with self.as_user("Administrator"):
            standard = process_account_creation_request(request_name=queued.name)

        self.assertFalse(result["success"], result)
        self.assertEqual(result["error"]["message"], standard["error"]["message"])
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "Button Account Creation Refused"}), errors_before
        )

    def test_the_approval_job_refusal_returns_the_standard_fail_result_for_a_deleted_request(self):
        """#4270 sibling: `_refuse_elevated_approval_request` has the same get_doc-before-mark_failed."""
        from verenigingen.services.member.account.account_creation_api import (
            _refuse_elevated_approval_request,
        )

        name = self._insert_member_request_for_4270("Administrator", "Verenigingen Administrator")
        frappe.db.delete(ACR, {"name": name})
        result = _refuse_elevated_approval_request(name)
        self.assertFalse(result.success, result)
        self.assertEqual(result.error_message, "Account creation request no longer exists.")

    def test_a_real_failure_while_refusing_an_existing_request_still_raises(self):
        """Control: only a missing request is benign. Fault injected into mark_failed (the unexpected
        failure); the guard must not swallow it."""
        from verenigingen.services.member.account.account_creation_api import (
            process_button_account_creation_request,
        )

        self.expectErrorLog("Button Account Creation Refused")
        name = self._insert_member_request_for_4270("Administrator")
        # Mock justified: fault injection, a failure other than "request deleted".
        with patch(
            "verenigingen.verenigingen.doctype.account_creation_request.account_creation_request."
            "AccountCreationRequest.mark_failed",
            side_effect=RuntimeError("write failed"),
        ):
            with self.as_user(self.treasurer.email):
                with self.assertRaises(RuntimeError):
                    process_button_account_creation_request(request_name=name)

    def test_an_approval_style_request_leaves_the_member_owner_alone(self):
        """Only the buttons' job transfers ownership; a standard (approval-path) Member request does not."""
        from verenigingen.services.member.account.account_creation_api import process_account_creation_request

        frappe.db.set_value("Member", self.member.name, "owner", "Administrator", update_modified=False)
        with self.as_user("Administrator"):
            request = frappe.get_doc(
                {
                    "doctype": ACR,
                    "request_type": "Member",
                    "source_record": self.member.name,
                    "email": self.member.email,
                    "full_name": self.member.full_name,
                    "role_profile": "Verenigingen Member",
                    "business_justification": "approval-style probe",
                    "requested_roles": [{"role": "Verenigingen Member"}],
                }
            ).insert()
            self.track_doc(ACR, request.name)
            result = process_account_creation_request(request_name=request.name)
        self.track_doc("User", self.member.email)

        self.assertTrue(result["success"], result)
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "user"), self.member.email)
        self.assertEqual(frappe.db.get_value("Member", self.member.name, "owner"), "Administrator")
