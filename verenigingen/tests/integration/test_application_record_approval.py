"""#1765 task 4: approving an application creates (or updates) the Member.

Everything is driven through the real flow: submit_application as Guest -> the emailed confirm link
(POST) -> approve_application as a staff user. Probe shortcuts, stated: test_member_became_active_meanwhile
sets the Member Active with a db write to stand in for "became Active by some other path", so that test
proves the refusal, not that the state is reachable that way; the oracle test seeds a board seat through
the harness's create_test_board_member.
"""

import json
import os
import secrets
from unittest.mock import patch

import frappe
from frappe.utils import add_days, now_datetime, today
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.api import short_application as sa
from verenigingen.api.membership_application import submit_application
from verenigingen.api.membership_application_review import (
    approve_application,
    get_application_changes,
    reject_application,
    request_more_info,
)
from verenigingen.services.member.application.application_record import (
    confirm_application,
    expire_and_purge_applications,
)
from verenigingen.services.member.application.short_application_confirm import CONFIRM_TOKEN_PURPOSE
from verenigingen.services.member.lifecycle.member_status_notification_service import (
    MemberStatusNotificationService,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.termination_request import execute_real_termination
from verenigingen.tests.utils.account_job_hold import hold_account_creation_jobs
from verenigingen.tests.utils.application_door_fixture import ApplicationDoorMixin
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.utils.security.guest_return_tokens import generate_guest_return_token
from verenigingen.tests.utils.clock_race import assert_written_today

SUBMISSION = "Membership Application Submission"
STATUS_MAIL_JOB = (
    "verenigingen.services.member.lifecycle.member_status_notification_service."
    "send_status_change_notification_job"
)
EMISSION = (
    "verenigingen.services.member.lifecycle.member_event_emission_service.MemberEventEmissionService"
)
IBAN = "NL91ABNA0417164300"
OTHER_IBAN = "NL02ABNA0123456789"


class ApprovalCase(ApplicationDoorMixin, EnhancedTestCase):
    def setUp(self):
        super().setUp()
        # A local worker would run the job before the approval is committed and log a refusal (#2786, #3809).
        hold_account_creation_jobs(self)
        self.set_home_country()
        run = frappe.generate_hash(length=6)
        self.chapter = self.factory.ensure_test_chapter(
            f"Test Chapter {run}", {"short_name": "TST", "country": "Netherlands"}
        )
        self.membership_type = self.factory.ensure_membership_type(
            f"Approval Type {run}", {"amount": 25.00, "billing_period": "Monthly"}
        )
        self._prepare_approval_environment()
        self.email = self._fresh_applicant_email()
        self._previous_request = getattr(frappe.local, "request", None)
        self._previous_ip = getattr(frappe.local, "request_ip", None)

    def tearDown(self):
        frappe.local.request = self._previous_request
        frappe.local.request_ip = self._previous_ip
        super().tearDown()

    def _prepare_approval_environment(self):
        if not frappe.db.exists("Item Group", "Memberships"):
            frappe.get_doc(
                {
                    "doctype": "Item Group",
                    "item_group_name": "Memberships",
                    "parent_item_group": "All Item Groups",
                    "is_group": 0,
                }
            ).insert()
        self.membership_type.get_or_create_membership_item()
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        self.admin_user = self.create_test_user_with_roles(
            email=f"appr.admin.{frappe.generate_hash(length=6)}@example.com",
            roles=["System Manager", "Verenigingen Administrator"],
        )
        grant_matching_role_profiles(self.admin_user.email, "Verenigingen Administrator")

    def _fresh_applicant_email(self):
        return f"appr.{frappe.generate_hash(length=8).lower()}@example.org"

    def _full_form_data(self, **overrides):
        data = {
            "first_name": "Appr",
            "last_name": f"Applicant{frappe.generate_hash(length=6)}",
            "email": self.email,
            "birth_date": add_days(today(), -365 * 30),
            "contact_number": "+31612345678",
            "address_line1": "123 Test Street",
            "city": "Amsterdam",
            "postal_code": "1234AB",
            "country": "Netherlands",
            "selected_membership_type": self.membership_type.name,
            "selected_chapter": self.chapter.name,
        }
        data.update(overrides)
        return data

    def _request_from_fresh_ip(self, method="POST"):
        """A request from a fresh address: the guest endpoints' limiters key on the client IP, and their
        counters outlive a test run (an hour), so a fixed address would be refused after a few runs."""
        ip = f"10.{secrets.randbelow(256)}.{secrets.randbelow(256)}.{1 + secrets.randbelow(254)}"  # not `random`: the runner seeds it
        frappe.local.request_ip = ip
        frappe.local.request = Request(EnvironBuilder(method=method, environ_overrides={"REMOTE_ADDR": ip}).get_environ())

    def _let_applicant_choose(self, template, own_amount=True):
        """Make a plan one where the applicant types an amount, or one with a fixed price: the submit
        accepts only what the page offers for the plan (#4961)."""
        was = frappe.db.get_value("Membership Dues Schedule", template, ["contribution_mode", "allow_custom_amount"])
        fields = ("contribution_mode", "allow_custom_amount")
        self.addCleanup(frappe.db.set_value, "Membership Dues Schedule", template, dict(zip(fields, was)))
        now = ("Flexible", 1) if own_amount else ("Fixed", 0)
        frappe.db.set_value("Membership Dues Schedule", template, dict(zip(fields, now)))

    def _stage_and_confirm(self, **overrides) -> str:
        """Submit the full form as Guest, then follow the emailed link as a POST."""
        data = self._full_form_data(**overrides)
        email = data["email"].strip().lower()
        previous = frappe.session.user
        self._request_from_fresh_ip()
        frappe.set_user("Guest")
        try:
            response = submit_application(**data)
        finally:
            frappe.set_user(previous)
        self.assertTrue(response["success"], response)
        name = frappe.get_all(SUBMISSION, {"email": email, "status": "Unconfirmed"}, pluck="name")[0]
        self.track_doc(SUBMISSION, name)
        token = generate_guest_return_token(CONFIRM_TOKEN_PURPOSE, name)
        self._request_from_fresh_ip()
        frappe.set_user("Guest")
        try:
            confirmed = confirm_application(name, token)
        finally:
            frappe.set_user(previous)
        self.assertTrue(confirmed["success"], confirmed)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")
        return name

    def _stage_without_chapter(self):
        """An applicant who names no chapter. A city and postal code no chapter can match, so none is
        SUGGESTED either: suggest_chapter_for_member also matches on the CITY, and CI shards carry shared
        chapters such as "Test Amsterdam Chapter" (the old test used "Amsterdam" and went red in CI)."""
        application = self._stage_and_confirm(
            selected_chapter="",
            city=f"Nergenshuizen-{frappe.generate_hash(length=6)}",
            postal_code="9999ZZ",
        )
        # Check the precondition rather than trusting it.
        self.assertFalse(frappe.db.get_value(SUBMISSION, application, "chapter"))
        return application

    def _stage_short_and_confirm(self, door_fields=None, **overrides) -> str:
        """The short form: it never asks birth date or (optionally) a mobile number."""
        template = frappe.db.get_value(
            "Membership Dues Schedule", {"is_template": 1, "membership_type": self.membership_type.name}, "name"
        )
        frappe.db.set_value("Membership Dues Schedule", template, {"minimum_amount": 2.5, "billing_frequency": "Monthly"})
        # Approval enforces the TYPE's minimum too, and submit now applies the same floor (#2127): bring the
        # type down to the 2.5 this helper's 7.50 application was written against.
        frappe.db.set_value("Membership Type", self.membership_type.name, "minimum_amount", 2.5)
        door = self._door(**({"monthly_dues_template": template} | (door_fields or {})))
        data = {
            "first_name": "Anna", "last_name": "Berg", "email": self.email, "address_line1": "Kerkstraat",
            "postal_code": "1234AB", "house_number": "12", "city": "Utrecht", "country": "Netherlands",
            "frequency": "Monthly", "amount": "7.50", "iban": IBAN, "bank_account_name": "A. Berg",
            "consent": "1", "leave_this_empty": "",
            "magazine_delivery": "Geen", "starter_guide_delivery": "Geen",  # a Regular form answers both (#1968)
        }
        data.update(overrides)
        previous = frappe.session.user
        self._request_from_fresh_ip()
        frappe.set_user("Guest")
        try:
            response = sa.submit_short_application(door.name, **data)
        finally:
            frappe.set_user(previous)
        self.assertTrue(response["success"], response)
        name = frappe.get_all(SUBMISSION, {"email": self.email, "status": "Unconfirmed"}, pluck="name")[0]
        self.track_doc(SUBMISSION, name)
        token = generate_guest_return_token(CONFIRM_TOKEN_PURPOSE, name)
        self._request_from_fresh_ip()
        frappe.set_user("Guest")
        try:
            confirmed = sa.confirm_short_application(name, token)
        finally:
            frappe.set_user(previous)
        self.assertTrue(confirmed["success"], confirmed)
        return name

    def _approve_as(self, name, user=None, send_mail=False, **kwargs):
        kwargs.setdefault("create_invoice", False)
        if send_mail:  # let the mail reach the Email Queue so a test can read it
            with self.as_user(user or self.admin_user.email):
                return approve_application(name, **kwargs)
        with self.as_user(user or self.admin_user.email):
            # Mock justified: External Service - SMTP delivery, not business logic
            with patch("frappe.sendmail"):
                return approve_application(name, **kwargs)

    def _reject_as(self, name, user=None, send_mail=False, **kwargs):
        kwargs.setdefault("reason", "Does not fit our association")
        if send_mail:  # let the mail reach the Email Queue so a test can read it
            with self.as_user(user or self.admin_user.email):
                return reject_application(name, **kwargs)
        with self.as_user(user or self.admin_user.email):
            # Mock justified: External Service - SMTP delivery, not business logic
            with patch("frappe.sendmail"):
                return reject_application(name, **kwargs)

    def _voluntarily_quit_member_with_iban(self, **fields):
        """A voluntarily-Quit member through the real termination service."""
        member = self.create_test_member(email=self.email, iban=IBAN, **fields)
        execute_real_termination(self, member.name, today())
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit")
        return member


class TestApproveApplication(ApprovalCase):
    def test_approve_new_applicant_creates_active_member(self):
        name = self._stage_and_confirm()
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0)

        result = self._approve_as(name, create_invoice=True)

        self.assertTrue(result["success"], result)
        members = frappe.get_all(
            "Member", {"email": self.email}, ["name", "status", "application_status", "application_id"]
        )
        self.assertEqual(len(members), 1)
        member = members[0]
        self.assertEqual((member.status, member.application_status), ("Active", "Approved"))
        application = frappe.db.get_value(
            SUBMISSION, name, ["application_id", "status", "member"], as_dict=True
        )
        self.assertTrue(application.application_id)
        self.assertEqual(member.application_id, application.application_id)
        self.assertEqual((application.status, application.member), ("Approved", member.name))
        self.assertEqual(
            frappe.db.count("Membership", {"member": member.name, "docstatus": 1}), 1, "one submitted Membership"
        )
        self.assertEqual(
            frappe.db.get_value(
                "Chapter Member", {"parent": self.chapter.name, "member": member.name}, "status"
            ),
            "Active",
        )

    def test_approve_reapplication_applies_supplied_fields(self):
        member = self.create_test_member(email=self.email, iban=IBAN)
        member.reload()
        # The member's first IBAN is recorded by Member validation itself (#4222): an active row for IBAN A.
        self.assertEqual([r.is_active for r in member.iban_history], [1])
        execute_real_termination(self, member.name, today())
        member.reload()
        new_last_name = f"Renamed{frappe.generate_hash(length=5)}"
        name = self._stage_and_confirm(last_name=new_last_name, iban=OTHER_IBAN, bank_account_name="Renamed Holder", payment_method="SEPA Direct Debit")

        self._approve_as(name)

        member.reload()
        self.assertEqual(member.iban.replace(" ", ""), OTHER_IBAN)  # Member formats it in groups
        self.assertEqual(member.last_name, new_last_name)
        rows = {row.iban.replace(" ", ""): row for row in member.iban_history}
        self.assertEqual(rows[IBAN].is_active, 0)
        self.assertTrue(rows[IBAN].to_date)
        self.assertEqual(rows[OTHER_IBAN].is_active, 1)
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 1)

    def test_blank_field_keeps_member_value(self):
        birth_date = add_days(today(), -365 * 41)
        member = self._voluntarily_quit_member_with_iban(contact_number="+31699999999", birth_date=birth_date)
        name = self._stage_short_and_confirm()  # sends no birth_date, no mobile_no

        self._approve_as(name)

        member.reload()
        self.assertEqual(member.contact_number, "+31699999999")
        self.assertEqual(str(member.birth_date), str(birth_date))

    def _quit_member_with_answers(self):
        """PROBE SHORTCUT, stated: the answers are written straight onto the Member (and the join reasons
        through a plain save) to stand in for an earlier short-form application; the Member's termination,
        the reapplication and the approval are the real flow."""
        member = self._voluntarily_quit_member_with_iban()
        self.reasons = [self._join_reason(), self._join_reason()]
        member.reload()
        member.set("join_reasons", [{"join_reason": self.reasons[0]}])
        member.save()
        member.db_set(
            {
                "birth_year": 1980,
                "housemate_of_name": "Old Housemate",
                "referral_source_other": "Old Referral",
                "join_reason_other": "Old Reason",
            }
        )
        return member

    def _join_reason(self):
        reason = f"Reason {frappe.generate_hash(length=6)}"
        doc = frappe.get_doc({"doctype": "Membership Join Reason", "reason": reason, "enabled": 1}).insert()
        self.track_doc("Membership Join Reason", doc.name)
        return doc.name

    def _preview_fields(self, name):
        from verenigingen.api.membership_application_review import get_application_changes

        with self.as_user(self.admin_user.email):
            return {row["field"] for row in get_application_changes(name)}

    def test_blank_answers_keep_the_existing_members_answers(self):
        """Maintainer rule 4 (#1765): an absent or blank field never clears an existing value, answers
        included (Ruling AQ). The preview must agree with what approval writes."""
        member = self._quit_member_with_answers()
        name = self._stage_short_and_confirm(
            housemate_of_name="", referral_source_other="", join_reason_other="", birth_year=""
        )

        listed = self._preview_fields(name)
        self._approve_as(name)

        member.reload()
        self.assertEqual(member.birth_year, 1980)
        self.assertEqual(member.housemate_of_name, "Old Housemate")
        self.assertEqual(member.referral_source_other, "Old Referral")
        self.assertEqual(member.join_reason_other, "Old Reason")
        self.assertEqual([row.join_reason for row in member.join_reasons], [self.reasons[0]])
        # The delivery answers are not here: a Regular form must answer them (#1968), so they are never
        # blank there. A Housemate form never asks them: test_housemate_reapplication_keeps_delivery.
        for field in ("birth_year", "housemate_of_name", "referral_source_other", "join_reason_other",
                      "join_reasons"):
            self.assertNotIn(field, listed, f"{field}: a blank answer is not a change")

    def test_housemate_reapplication_keeps_delivery(self):
        """#1968: the Housemate form never asks the delivery questions, so its application must not change a
        reapplying Member's delivery. It used to record "Geen" for both and approval wrote that over them.
        PROBE SHORTCUT, stated: the delivery is written straight onto the Member to stand in for an earlier
        application; the termination, the reapplication and the approval are the real flow."""
        member = self._voluntarily_quit_member_with_iban()
        member.db_set({"magazine_delivery": "Papier", "starter_guide_delivery": "Beide"})
        name = self._stage_short_and_confirm(
            door_fields={"form_shape": "Housemate", "monthly_dues_template": None},
            housemate_of_name="Piet Payer", housemate_confirmed="1", amount="", iban="", consent="",
            magazine_delivery="", starter_guide_delivery="",  # the Housemate form renders neither
        )

        listed = self._preview_fields(name)
        self._approve_as(name)

        member.reload()
        self.assertEqual(member.housemate_of_name, "Piet Payer")  # control: the application was applied
        self.assertEqual((member.magazine_delivery, member.starter_guide_delivery), ("Papier", "Beide"))
        self.assertNotIn("magazine_delivery", listed)
        self.assertNotIn("starter_guide_delivery", listed)

    def test_a_supplied_answer_overwrites_and_is_listed(self):
        """Control for the test above: the same flow with non-blank answers does replace them, and the
        preview lists exactly those."""
        member = self._quit_member_with_answers()
        name = self._stage_short_and_confirm(
            birth_year="1990", join_reasons=[self.reasons[1]], join_reason_other="New Reason",
            magazine_delivery="Digitaal",
        )

        listed = self._preview_fields(name)
        self._approve_as(name)

        member.reload()
        self.assertEqual(member.birth_year, 1990)
        self.assertEqual(member.join_reason_other, "New Reason")
        self.assertEqual(member.magazine_delivery, "Digitaal")
        self.assertEqual([row.join_reason for row in member.join_reasons], [self.reasons[1]])
        self.assertEqual(member.referral_source_other, "Old Referral", "a blank one beside it is kept")
        self.assertEqual(member.housemate_of_name, "Old Housemate", "an absent one beside it is kept")
        self.assertLessEqual({"birth_year", "join_reason_other", "magazine_delivery", "join_reasons"}, listed)
        self.assertNotIn("referral_source_other", listed)

    def test_protected_fields_not_written(self):
        """Every protected key is IN the stored payload (fixture: the payload is edited after staging, as a
        tampered guest request would carry them), and every assertion is on a value the write could change."""
        member = self.create_test_member(email=self.email, iban=IBAN)
        member.reload()
        execute_real_termination(self, member.name, today())
        name = self._stage_and_confirm()
        hostile = {
            "email": "other@example.org",
            "status": "Banned",
            "application_status": "Rejected",
            "user": "Administrator",
            "customer": "Somebody Else",
            "member_id": "FORGED-ID",
            "payment_reference": "FORGED-REF",
            "dues_rate": 9999,
            "fee_override_reason": "forged",
        }
        payload = json.loads(frappe.db.get_value(SUBMISSION, name, "payload"))
        payload.update(hostile)
        frappe.db.set_value(SUBMISSION, name, "payload", json.dumps(payload))  # fixture: payload as staged
        before = frappe.db.get_value("Member", member.name, ["user", "customer", "member_id", "payment_reference"], as_dict=True)

        self._approve_as(name)

        after = frappe.db.get_value(
            "Member",
            member.name,
            ["email", "status", "application_status", "user", "customer", "member_id", "payment_reference", "dues_rate"],
            as_dict=True,
        )
        self.assertEqual(after.email, self.email)
        self.assertEqual((after.status, after.application_status), ("Active", "Approved"))
        for field in ("user", "customer", "member_id", "payment_reference"):
            self.assertEqual(after[field], before[field], field)
            self.assertNotEqual(after[field], hostile[field], field)
        self.assertNotEqual(after.dues_rate, 9999)

    def test_member_became_active_meanwhile_refused(self):
        member = self._voluntarily_quit_member_with_iban()
        name = self._stage_and_confirm()
        # Probe shortcut: a db write stands in for "some other path made the Member Active".
        frappe.db.set_value("Member", member.name, {"status": "Active", "application_status": "Approved"})

        with self.assertRaises(frappe.ValidationError):
            self._approve_as(name)

        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")

    def test_failure_leaves_nothing(self):
        """_create_membership_invoice raises frappe.ValidationError. Read of the call path: it is called from
        MembershipCreationService.create_membership_on_approval (step 5), whose `except Exception` re-throws
        as ValidationError; _approve_membership_application_locked calls it with no try, and nothing between
        there and approve_application's savepoint swallows. No nested commit sits on that path (the
        savepoint rollback would otherwise return False and fall back to a full rollback)."""
        name = self._stage_and_confirm()
        before = {dt: frappe.db.count(dt) for dt in ("Member", "Address", "Customer", "Contact")}
        target = "verenigingen.services.member.approval.membership_creation_service.MembershipCreationService._create_membership_invoice"

        # Mock justified: injected failure at the invoice step, below the code under test
        with patch(target, side_effect=frappe.ValidationError("invoice boom")):
            with self.assertRaises(frappe.ValidationError):
                self._approve_as(name, create_invoice=True)

        self.assertEqual(before, {dt: frappe.db.count(dt) for dt in before})
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0)
        self.assertEqual(frappe.db.count("Address", {"email_id": self.email}), 0)
        self.assertEqual(frappe.db.count("Customer", {"email_id": self.email}), 0)
        self.assertEqual(frappe.db.count("Contact", {"email_id": self.email}), 0)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")

    def test_failed_approval_of_a_reapplicant_restores_the_member(self):
        """Same injection point as test_failure_leaves_nothing (below _approve_membership_application_locked,
        nothing between it and the savepoint swallows). The Quit member must come back as it was."""
        member = self._voluntarily_quit_member_with_iban()
        old_last_name = frappe.db.get_value("Member", member.name, "last_name")
        name = self._stage_and_confirm(last_name=f"Renamed{frappe.generate_hash(length=5)}", iban=OTHER_IBAN, bank_account_name="Other Holder", payment_method="SEPA Direct Debit")
        target = "verenigingen.services.member.approval.membership_creation_service.MembershipCreationService._create_membership_invoice"

        # Mock justified: injected failure at the invoice step, below the code under test
        with patch(target, side_effect=frappe.ValidationError("invoice boom")):
            with self.assertRaises(frappe.ValidationError):
                self._approve_as(name, create_invoice=True)

        after = frappe.db.get_value("Member", member.name, ["status", "iban", "last_name", "application_status"], as_dict=True)
        self.assertEqual(after.status, "Quit")
        self.assertEqual(after.iban.replace(" ", ""), IBAN)
        self.assertEqual(after.last_name, old_last_name)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, ["status", "member"], as_dict=True), {"status": "Pending Review", "member": None})

    def test_banned_member_with_rejected_application_refused_at_approval(self):
        """Fixture shortcut, stated: the Banned+Rejected state is a db write (which real path produces it is
        not established). The application is confirmed while the Member is only Rejected, which is allowed."""
        member = self.create_test_member(email=self.email)
        frappe.db.set_value("Member", member.name, {"status": "Rejected", "application_status": "Rejected"})
        name = self._stage_and_confirm()
        frappe.db.set_value("Member", member.name, "status", "Banned")

        with self.assertRaisesRegex(frappe.ValidationError, "cannot be approved in its current state"):
            self._approve_as(name)

        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Banned")
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")

    def test_expulsion_between_confirm_and_approval_refused(self):
        """A Pending applicant may reapply; an expulsion (real termination service) executed after the
        application was confirmed makes the Member Banned, and approval must not reactivate it."""
        # Real order (#1989): staged while no Member exists. An Active member with the default
        # application_status may not be staged, so the Member arrives afterwards, as an import does.
        name = self._stage_and_confirm()
        member = self.create_test_member(email=self.email)
        execute_real_termination(self, member.name, today(), termination_type="Expulsion")
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Banned")

        with self.assertRaisesRegex(frappe.ValidationError, "cannot be approved in its current state"):
            self._approve_as(name)

        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Banned")
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")

    def _quit_member_with_pending_application_status(self):
        """PROBE SHORTCUT, stated: a Pending-status factory Member stands in for a legacy or mid-approval
        Pending Member; the termination itself is the real service."""
        member = self.create_test_member(email=self.email)
        # Second shortcut, stated: the factory member is Active, and an Active member may not reapply (#1989).
        # The db write stands in for a legacy or mid-approval Pending Member: create_member_from_application
        # (application_helpers.py:651) and _update_member create Pending/Pending, and it persists only as
        # legacy data. MijnRood-synced members are NOT Pending (STATUS_MAP has no Pending): they are the
        # #1989 state itself.
        frappe.db.set_value("Member", member.name, "status", "Pending")
        self.assertEqual(
            frappe.db.get_value("Member", member.name, ["status", "application_status"], as_dict=True),
            {"status": "Pending", "application_status": "Pending"},
            "precondition",
        )
        return member

    def test_involuntarily_quit_member_with_pending_status_refused_at_approval(self):
        """Ruling V: a Quit member whose application_status still reads Pending is refused when the termination
        was not voluntary. Confirmed while still Pending (allowed), terminated afterwards."""
        member = self._quit_member_with_pending_application_status()
        name = self._stage_and_confirm()
        execute_real_termination(self, member.name, today(), termination_type="Disciplinary Action")
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit", "precondition")

        with self.assertRaisesRegex(frappe.ValidationError, "cannot be approved in its current state"):
            self._approve_as(name)

        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit")
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")

    def test_involuntarily_quit_member_with_pending_status_refused_at_submit(self):
        member = self._quit_member_with_pending_application_status()
        execute_real_termination(self, member.name, today(), termination_type="Disciplinary Action")
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit", "precondition")
        rows = frappe.db.count(SUBMISSION, {"email": self.email})
        self._request_from_fresh_ip()
        previous = frappe.session.user
        frappe.set_user("Guest")
        try:
            response = submit_application(**self._full_form_data())
        finally:
            frappe.set_user(previous)

        self.assertTrue(response["success"], response)  # the same answer a Guest gets for any email
        self.assertEqual(frappe.db.count(SUBMISSION, {"email": self.email}), rows, "nothing staged")

    def test_voluntarily_quit_member_with_pending_status_still_approves(self):
        """Control: the same Pending application_status after a VOLUNTARY quit is a rejoiner, not a refusal."""
        member = self._quit_member_with_pending_application_status()
        name = self._stage_and_confirm()
        execute_real_termination(self, member.name, today(), termination_type="Voluntary")
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit", "precondition")

        result = self._approve_as(name)

        self.assertTrue(result["success"], result)
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Active")

    def test_banned_member_with_rejected_application_refused_at_submit(self):
        member = self.create_test_member(email=self.email)
        frappe.db.set_value("Member", member.name, {"status": "Banned", "application_status": "Rejected"})
        rows = frappe.db.count(SUBMISSION, {"email": self.email})
        self._request_from_fresh_ip()
        previous = frappe.session.user
        frappe.set_user("Guest")
        try:
            response = submit_application(**self._full_form_data())
        finally:
            frappe.set_user(previous)

        self.assertTrue(response["success"], response)  # the same answer a Guest gets for any email
        self.assertEqual(frappe.db.count(SUBMISSION, {"email": self.email}), rows, "nothing staged for a Banned member")

    def test_superseded_application_refused(self):
        older = self._stage_and_confirm()
        newer = self._stage_and_confirm()
        self.assertEqual(frappe.db.get_value(SUBMISSION, older, "status"), "Superseded")

        with self.assertRaisesRegex(frappe.ValidationError, "cannot be approved in its current state"):
            self._approve_as(older)

        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0)
        self.assertEqual(frappe.db.get_value(SUBMISSION, newer, "status"), "Pending Review")

    def _approve_watching_status_mail(self, reapplication):
        """The Member's status-change notification skips itself under frappe.flags.in_test, so that skip rule
        is replaced by the same rule minus in_test; otherwise a Pending mail could never be observed here.
        The notification service is spied (wraps: it still runs), not stubbed: this bare environment cannot
        create an invoice, so the approval mail itself never goes out, and the Email Queue stays empty."""
        if reapplication:  # the Quit -> Pending save is what emits a Pending mail (an insert emits none: measured)
            self._voluntarily_quit_member_with_iban()
        name = self._stage_and_confirm()
        seen = []
        real_send = MemberStatusNotificationService.send_status_change_notification

        def spy(service, member_doc, old_status, new_status):
            seen.append((member_doc.email, new_status))
            return real_send(service, member_doc, old_status, new_status)

        def skip_unless_bulk(_service):
            return bool(frappe.flags.get("bulk_member_operations") or frappe.flags.get("in_bulk_import"))

        # Mock justified: Environment flag - frappe.flags.in_test is the only part of the rule replaced
        # The mail is queued for after the commit (#2735) and CI has no workers: capture the job, run it by hand.
        queued = []
        real_enqueue = frappe.enqueue

        def capture_status_mail_job(*args, **kwargs):
            if kwargs.get("method") == STATUS_MAIL_JOB:
                return queued.append(kwargs)
            return real_enqueue(*args, **kwargs)

        with patch(f"{EMISSION}.should_skip_event_emission", skip_unless_bulk):
            with patch.object(MemberStatusNotificationService, "send_status_change_notification", spy):
                with patch("frappe.enqueue", capture_status_mail_job):
                    self._approve_as(name)
                for job in queued:
                    frappe.call(job["method"], **{k: job[k] for k in ("member_name", "old_status", "new_status")})

        queued_for_applicant = [
            job["new_status"] for job in queued if frappe.db.get_value("Member", job["member_name"], "email") == self.email
        ]
        self.assertNotIn("Pending", queued_for_applicant, "no Pending mail is even queued")
        mine = [status for email, status in seen if email == self.email]
        self.assertIn("Active", mine, "control: the notification path ran, so a Pending one could have")
        self.assertNotIn("Pending", mine)

    def test_single_applicant_email_on_approval(self):
        self._approve_watching_status_mail(reapplication=False)

    def test_reapplicant_gets_no_pending_status_mail(self):
        self._approve_watching_status_mail(reapplication=True)

    def test_unknown_volunteer_email_is_relinked_not_doubled(self):
        """An email that already has an unlinked Volunteer gets that Volunteer, not a second one (T2 concern)."""
        with self.as_user(self.admin_user.email):
            volunteer = frappe.get_doc(
                {
                    "doctype": "Volunteer",
                    "volunteer_name": "Earlier Volunteer",
                    "email": self.email,
                    "status": "New",
                    "start_date": today(),
                }
            ).insert()
        self.track_doc("Volunteer", volunteer.name)
        name = self._stage_and_confirm(interested_in_volunteering=1)

        result = self._approve_as(name)

        self.assertTrue(result["success"], result)
        self.assertEqual(frappe.db.count("Volunteer", {"email": self.email}), 1)
        self.assertEqual(
            frappe.db.get_value("Volunteer", volunteer.name, "member"),
            frappe.db.get_value("Member", {"email": self.email}),
        )


class TestRejectApplication(ApprovalCase):
    """Rejection writes the application and nothing else (#1765 task 5). Driven through the real flow:
    submit_application as Guest -> confirm link -> reject_application as staff. No probe shortcuts except
    the Approved state in test_approved_application_cannot_be_rejected, which is reached by the real approve."""

    def test_rejected_application_status_page_shows_only_the_reason(self):
        """Through the real reject endpoint: review_notes also holds the category, the template name and the
        reviewer's internal notes, and only the reason may reach the applicant's status page."""
        from verenigingen.templates.pages.application_status import (
            APPLICATION_STATUS_TOKEN_PURPOSE,
            _application_for,
        )

        name = self._stage_and_confirm()
        result = self._reject_as(
            name, reason="Buiten ons werkgebied", rejection_category="Other", internal_notes="staff only: dubious"
        )
        self.assertTrue(result["success"], result)
        self.assertIn("staff only: dubious", frappe.db.get_value(SUBMISSION, name, "review_notes"))

        token = generate_guest_return_token(APPLICATION_STATUS_TOKEN_PURPOSE, name)
        application = _application_for(name, token)

        self.assertEqual(application.status, "Rejected")
        self.assertEqual(application.reason, "Buiten ons werkgebied")
        self.assertNotIn("staff only", str(application))

    def test_reject_new_applicant_creates_nothing(self):
        name = self._stage_and_confirm()
        doctypes = ("Member", "Address", "Customer", "Contact", "Volunteer", "Chapter Member", "Chapter Membership History")
        before = {dt: frappe.db.count(dt) for dt in doctypes}

        result = self._reject_as(name, rejection_category="Other", internal_notes="staff only")

        self.assertTrue(result["success"], result)
        self.assertEqual(before, {dt: frappe.db.count(dt) for dt in before})
        self.assertEqual(frappe.db.count("Volunteer", {"email": self.email}), 0)
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0)
        row = frappe.db.get_value(
            SUBMISSION, name, ["status", "reviewed_by", "review_date", "review_notes", "rejection_category"], as_dict=True
        )
        self.assertEqual(row.status, "Rejected")
        self.assertEqual(row.reviewed_by, self.admin_user.email)
        self.assertTrue(row.review_date)
        self.assertEqual(row.rejection_category, "Other")
        self.assertIn("Does not fit our association", row.review_notes)
        self.assertIn("staff only", row.review_notes)

    def test_reject_reapplication_leaves_member_untouched(self):
        member = self._voluntarily_quit_member_with_iban()
        name = self._stage_and_confirm(last_name=f"Renamed{frappe.generate_hash(length=5)}", iban=OTHER_IBAN, bank_account_name="Other Holder", payment_method="SEPA Direct Debit")
        fields = ["modified", "iban", "status", "application_status", "last_name", "user", "customer"]
        before = frappe.db.get_value("Member", member.name, fields, as_dict=True)
        self.assertEqual(before.status, "Quit", "control: the Member this application would update exists and is Quit")

        self._reject_as(name)

        self.assertEqual(frappe.db.get_value("Member", member.name, fields, as_dict=True), before)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, ["status", "member"], as_dict=True), {"status": "Rejected", "member": None})

    def test_rejected_application_can_reapply(self):
        first = self._stage_and_confirm()
        self._reject_as(first)

        second = self._stage_and_confirm()

        self.assertNotEqual(first, second)
        self.assertEqual(frappe.db.get_value(SUBMISSION, first, "status"), "Rejected")
        self.assertEqual(frappe.db.get_value(SUBMISSION, second, "status"), "Pending Review")

    def test_non_pending_review_application_refused_and_unchanged(self):
        approved = self._stage_and_confirm()
        self._approve_as(approved)
        self.email = self._fresh_applicant_email()
        older = self._stage_and_confirm()
        self._stage_and_confirm()
        self.assertEqual(frappe.db.get_value(SUBMISSION, older, "status"), "Superseded", "precondition")
        self.assertEqual(frappe.db.get_value(SUBMISSION, approved, "status"), "Approved", "precondition")
        fields = ["status", "member", "reviewed_by", "review_date", "review_notes", "rejection_category"]

        for name in (approved, older):
            before = frappe.db.get_value(SUBMISSION, name, fields, as_dict=True)
            with self.assertRaisesRegex(frappe.ValidationError, "cannot be rejected in its current state"):
                self._reject_as(name)
            self.assertEqual(frappe.db.get_value(SUBMISSION, name, fields, as_dict=True), before)
        self.assertEqual(frappe.db.get_value("Member", {"email": self.email}), None)

    def test_rejection_mail_goes_to_the_applicant_and_references_the_application(self):
        """Spied, not stubbed (the real service still runs): this bare environment has no active email account,
        so a mail never reaches the Email Queue here and the queue cannot be read."""
        from verenigingen.services.communication.email_service import EmailService

        name = self._stage_and_confirm()
        real_send = EmailService.send_templated_email
        calls = []

        def spy(service, *args, **kwargs):
            calls.append(kwargs)
            return real_send(service, *args, **kwargs)

        # Mock justified: spy on the mail boundary; the real service still runs
        with patch.object(EmailService, "send_templated_email", spy):
            self._reject_as(name, rejection_category="Other")

        self.assertEqual(len(calls), 1, "exactly one rejection mail")
        self.assertEqual(calls[0]["recipients"], [self.email])
        self.assertEqual((calls[0]["reference_doctype"], calls[0]["reference_name"]), (SUBMISSION, name))
        self.assertEqual(calls[0]["context"]["rejection_category"], "Other")
        self.assertEqual(calls[0]["context"]["member"].first_name, "Appr")

    def _rejection_mail_html(self, name, **kwargs):
        """The HTML the real EmailService renders from a real Email Template for a real reject_application
        call (keyword arguments, as over HTTP, so the security decorator's argument pass runs too)."""
        from verenigingen.services.communication.email_service import EmailService, invalidate_template_cache
        from verenigingen.utils.operation_result import OperationResult

        sent = []

        def capture(service, **mail):
            sent.append(mail["content"])
            return OperationResult.ok({"queued": True})

        # The service caches templates in-process; a template another test changed must not be served stale
        for template in ("membership_application_rejected", kwargs.get("email_template")):
            if template:
                invalidate_template_cache(template)
        # Mock justified: External Service - SMTP delivery; the template render and the endpoint are real
        with patch.object(EmailService, "_send_email_internal", capture):
            result = self._reject_as(name, **kwargs)
        self.assertTrue(result["mail_sent"], result)
        self.assertEqual(len(sent), 1, "exactly one rejection mail")
        return sent[0]

    def _assert_reason_reads_as_typed(self, content, reason):
        """What the applicant SEES (the parsed text) is the reason as typed, and no typed tag became a live
        element. Parsed text, not a string spelling: one escape renders as the typed text, two or none do not."""
        import lxml.html

        tree = lxml.html.fromstring(content)
        text = tree.text_content()
        self.assertIn(reason, text, "the reason reads exactly as the reviewer typed it")
        for tag in ("b", "script", "a"):
            self.assertEqual(tree.xpath(f"//{tag}"), [], f"a typed <{tag}> must not become a live element")

    def test_an_apostrophe_and_an_ampersand_in_the_reason_are_escaped_once_in_the_mail(self):
        """#2391: the reason was HTML-escaped by the decorator, again by _sanitize_text_fields, and a third time
        by the template's |e, so the applicant read &amp;#x27; for an apostrophe. Once is right."""
        reason = "Doesn't qualify & more"
        name = self._stage_and_confirm()

        content = self._rejection_mail_html(name, reason=reason)

        self._assert_reason_reads_as_typed(content, reason)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "review_notes").count(reason), 1, "stored raw")

    def test_markup_and_an_apostrophe_in_the_reason_stay_inert_in_the_mail(self):
        """Control for the test above: removing the input-side escaping must not leave markup live."""
        reason = "Don't <b>x</b> & <script>alert(1)</script> <a href=\"https://evil.example\">click</a>"
        name = self._stage_and_confirm()

        content = self._rejection_mail_html(name, reason=reason)

        self._assert_reason_reads_as_typed(content, reason)
        self.assertNotIn("<b>x</b>", content)

    def _reseed_stock_rejection_templates(self):
        """The three seeder-only rejection templates exist and carry the seeder's CURRENT text; the fixture
        row for membership_application_rejected is put back from the fixture (cleanup does both again)."""
        from verenigingen.api.membership_email_templates import create_default_email_templates
        from verenigingen.tests.utils.stock_email_templates import _cleanup_stock_email_templates

        names = (
            "membership_application_rejected",
            "membership_rejection_incomplete",
            "membership_rejection_ineligible",
            "membership_rejection_duplicate",
        )
        for template in names:
            if frappe.db.exists("Email Template", template):
                frappe.delete_doc("Email Template", template, force=True)
        create_default_email_templates()
        _cleanup_stock_email_templates(["membership_application_rejected"])
        self.addCleanup(_cleanup_stock_email_templates, names)
        return names

    def test_every_shipped_rejection_template_keeps_markup_in_the_reason_inert(self):
        """reject_application accepts any Email Template, and the stock ones are all selectable: each must
        escape the reason once (three of them rendered a bare {{ reason }}, so a typed link went out live)."""
        reason = "Don't <b>x</b> & <a href=\"https://evil.example\">click</a>"
        for template in self._reseed_stock_rejection_templates():
            with self.subTest(template=template):
                self.email = self._fresh_applicant_email()
                name = self._stage_and_confirm(email=self.email)

                content = self._rejection_mail_html(name, reason=reason, email_template=template)

                self._assert_reason_reads_as_typed(content, reason)

    def test_a_markup_chapter_or_membership_type_is_refused_without_live_markup(self):
        """The identifiers stay on the decorator's escaping: their refusal text is rendered as HTML by Desk, so
        the typed tag must not come back as a tag (the free-text unescape must not reach them)."""
        payload = "<img src=x onerror=alert(1)>"
        for field in ("chapter", "membership_type"):
            with self.subTest(field=field):
                name = self._stage_and_confirm()
                kwargs = {field: payload}

                with self.assertRaises(frappe.ValidationError) as caught:
                    self._approve_as(name, **kwargs)

                shown = " ".join([str(caught.exception)] + [str(m) for m in frappe.local.message_log])
                self.assertNotIn("<img", shown)
                self.assertIn("&lt;img", shown, "control: the refusal does name what was typed, escaped")

    def _reject_with_mail_service(self, name, **service):
        from verenigingen.services.communication.email_service import EmailService

        # Mock justified: External Service - the mail service's outcome is the input under test
        with patch.object(EmailService, "send_templated_email", **service):
            return self._reject_as(name)

    def test_mail_failure_is_reported_logged_and_keeps_the_rejection(self):
        from verenigingen.utils.operation_result import OperationResult

        name = self._stage_and_confirm()
        self.expectErrorLog("Rejection mail failed")
        errors = frappe.db.count("Error Log", {"method": ["like", "Rejection mail failed%"]})
        frappe.clear_messages()
        before = len(frappe.local.message_log)

        result = self._reject_with_mail_service(name, return_value=OperationResult.fail("smtp boom"))

        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Rejected")
        self.assertTrue(result["success"])
        self.assertFalse(result["mail_sent"])
        self.assertIn("could not be sent", result["message"])
        self.assertTrue(
            any("could not be sent" in str(entry) for entry in list(frappe.local.message_log)[before:]),
            "the reviewer is told through msgprint as well",
        )
        self.assertEqual(frappe.db.count("Error Log", {"method": ["like", "Rejection mail failed%"]}), errors + 1)
        self.assertIn("smtp boom", frappe.get_all("Error Log", {"method": ["like", "Rejection mail failed%"]}, "error", order_by="creation desc", limit=1)[0].error)

    def test_rejection_mail_skipped_by_a_disabled_key_is_reported_not_sent(self):
        """A disabled notification key is a successful SKIP in EmailService; the reviewer must still be
        told the applicant got no mail (#2096). The real service runs (spied, as the test above: this
        harness captures frappe.sendmail, so the Email Queue cannot be read). Control: key on -> a real
        queue result and mail_sent True; then the key is switched off."""
        from verenigingen.services.communication.email_service import EmailService
        from verenigingen.tests.utils.notification_state import own_notification_keys
        from verenigingen.tests.utils.reminder_mail_state import (
            configure_notification_key,
            ensure_outgoing_email_account,
        )

        ensure_outgoing_email_account(self)
        own_notification_keys(self, "member_application_rejected")
        real_send = EmailService.send_templated_email
        results = []

        def spy(service, *args, **kwargs):
            results.append(real_send(service, *args, **kwargs))
            return results[-1]

        # Mock justified: spy on the mail boundary; the real service still runs
        with patch.object(EmailService, "send_templated_email", spy):
            first = self._stage_and_confirm()
            self.assertTrue(self._reject_as(first)["mail_sent"], "control: an enabled key sends")
            self.assertIsNone(results[-1].skip_reason, "control: a real send, not a skip")
            self.assertTrue(results[-1].data.get("queued"))

            configure_notification_key("member_application_rejected", 0, 0)
            self.email = self._fresh_applicant_email()
            second = self._stage_and_confirm()
            errors = frappe.db.count("Error Log", {"method": ["like", "Rejection mail%"]})
            frappe.clear_messages()
            before = len(frappe.local.message_log)

            result = self._reject_as(second)

        self.assertTrue(results[-1].skip_reason, "precondition: the service reported a skip")
        self.assertEqual(frappe.db.get_value(SUBMISSION, second, "status"), "Rejected")
        self.assertFalse(result["mail_sent"], "a skipped mail is not a sent mail")
        self.assertIn("could not be sent", result["message"])
        self.assertTrue(
            any("could not be sent" in str(entry) for entry in list(frappe.local.message_log)[before:]),
            "the reviewer is told through msgprint as well",
        )
        self.assertEqual(
            frappe.db.count("Error Log", {"method": ["like", "Rejection mail%"]}),
            errors,
            "a deliberate skip is not an error",
        )

    def test_mail_service_raising_is_reported_logged_and_keeps_the_rejection(self):
        name = self._stage_and_confirm()
        self.expectErrorLog("Rejection mail raised")
        errors = frappe.db.count("Error Log", {"method": ["like", "Rejection mail raised%"]})

        result = self._reject_with_mail_service(name, side_effect=RuntimeError("service down"))

        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Rejected")
        self.assertFalse(result["mail_sent"])
        self.assertEqual(frappe.db.count("Error Log", {"method": ["like", "Rejection mail raised%"]}), errors + 1)

    def test_invalid_email_template_refused_before_anything_is_written(self):
        name = self._stage_and_confirm()

        with self.assertRaisesRegex(frappe.ValidationError, "Invalid email template"):
            self._reject_as(name, email_template="No Such Template")

        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")


def _message_log_without_exc_id(log):
    out = []
    for entry in log:
        entry = json.loads(entry) if isinstance(entry, str) else dict(entry)
        entry.pop("__frappe_exc_id", None)
        out.append(entry)
    return out


class TestApproveApplicationBoard(ApprovalCase):
    def setUp(self):
        super().setUp()
        self.other_chapter = self.factory.ensure_test_chapter(
            f"Test Other {frappe.generate_hash(length=6)}", {"short_name": "OTH", "country": "Netherlands"}
        )
        self.board = self.create_test_board_member(self.chapter.name, permissions_level="Admin")

    def _foreign_application(self):
        """A confirmed application whose chapter this board member holds no seat in."""
        self.email = self._fresh_applicant_email()
        return self._stage_and_confirm(selected_chapter=self.other_chapter.name)

    def _reject_as_board_probe(self, name):
        """(type, message, message_log delta, Error Log delta, query count) of reject_application as the board user."""
        from verenigingen.tests.utils.query_counter import count_queries

        errors = frappe.db.count("Error Log")
        frappe.clear_messages()
        before = len(frappe.local.message_log)
        kind = message = None
        with self.as_user(self.board.user):
            # Mock justified: Infrastructure - the RQ push. The security event of a refusal is a job a worker
            # runs outside the request; inline under test its rows would count toward the query total.
            with patch("frappe.enqueue"), count_queries() as counter:
                try:
                    reject_application(name, reason="No")
                except Exception as error:
                    kind, message = type(error), str(error)
        log = _message_log_without_exc_id(list(frappe.local.message_log)[before:])
        queries = len([q for q in counter.queries if "Error Log" not in q])
        return kind, message, log, frappe.db.count("Error Log") - errors, queries

    def _approve_as_board_probe(self, name):
        """(type, message, message_log delta, Error Log delta, query count) of approve_application as the board user."""
        from verenigingen.tests.utils.query_counter import count_queries

        errors = frappe.db.count("Error Log")
        frappe.clear_messages()
        before = len(frappe.local.message_log)
        kind = message = None
        with self.as_user(self.board.user):
            # Mock justified: Infrastructure - the RQ push. The security event of a refusal is a job a worker
            # runs outside the request; inline under test its rows would count toward the query total.
            with patch("frappe.enqueue"), count_queries() as counter:
                try:
                    approve_application(name, create_invoice=False)
                except Exception as error:
                    kind, message = type(error), str(error)
        log = _message_log_without_exc_id(list(frappe.local.message_log)[before:])
        queries = len([q for q in counter.queries if "Error Log" not in q])
        return kind, message, log, frappe.db.count("Error Log") - errors, queries

    def test_foreign_and_unknown_application_refused_identically(self):
        foreign = self._foreign_application()
        unknown = f"nonexistent-{frappe.generate_hash(length=8)}"

        self._approve_as_board_probe(unknown)  # warm the role/permission caches: the first call of a process reads cold
        foreign_result = self._approve_as_board_probe(foreign)
        unknown_result = self._approve_as_board_probe(unknown)

        self.assertEqual(foreign_result[0], frappe.PermissionError, foreign_result)
        self.assertEqual(foreign_result, unknown_result)
        self.assertEqual(frappe.db.get_value(SUBMISSION, foreign, "status"), "Pending Review")
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0)

    def test_board_member_approves_own_chapter_application(self):
        name = self._stage_and_confirm()  # chapter: the one this board member holds an Admin seat in

        result = self._approve_as(name, user=self.board.user)

        self.assertTrue(result["success"], result)
        self.assertEqual(frappe.db.get_value("Member", {"email": self.email}, "status"), "Active")

    def _follow_on_state(self, name, result):
        """What an approval left behind: (member, invoice named by the response, schedules, ACR rows).
        The schedules and requests are read from the database; the invoice is only counted when it exists."""
        member = frappe.db.get_value(SUBMISSION, name, "member")
        invoice = result.get("invoice") if frappe.db.exists("Sales Invoice", result.get("invoice")) else None
        schedules = frappe.get_all(
            "Membership Dues Schedule", {"member": member, "is_template": 0}, pluck="name"
        ) if member else []
        requests = frappe.get_all("Account Creation Request", {"source_record": member}, pluck="name") if member else []
        return member, invoice, schedules, requests

    def _approve_for_comparison(self, user, **kwargs):
        """Stage an applicant of self.chapter and approve it as `user` with the invoice requested (real flow).

        The membership Item is the one setUp pre-created: creating it is a different matter (the Item is made
        lazily by the first invoice of a type, and the harness's own staff user cannot create it either)."""
        self.email = self._fresh_applicant_email()
        name = self._stage_and_confirm()
        errors = set(frappe.get_all("Error Log", pluck="name"))
        result = self._approve_as(name, user=user, create_invoice=True, activate_as_volunteer=True, **kwargs)
        new_errors = [
            row.method
            for row in frappe.get_all("Error Log", {"name": ["not in", list(errors) or [""]]}, ["method"])
        ]
        return name, result, new_errors

    def test_board_approval_creates_invoice_schedule_and_account_request_like_admin(self):
        """#1930: after the approver is AUTHORISED, the follow-on steps run with system privileges, so a
        board approval ends exactly where an Administrator approval does."""
        # With no outgoing Email Account both approvals log an "Approval Email Failed" row whose title carries
        # the member id, so the two Error Log lists could never be equal. Give the site an account.
        ensure_outgoing_email_account(self)
        admin_name, admin_result, admin_errors = self._approve_for_comparison(self.admin_user.email)
        admin_state = self._follow_on_state(admin_name, admin_result)
        board_name, board_result, board_errors = self._approve_for_comparison(self.board.user)
        board_state = self._follow_on_state(board_name, board_result)

        self.assertTrue(admin_state[1], "control: the Administrator approval creates an invoice")
        self.assertTrue(admin_state[2], "control: the Administrator approval creates a dues schedule")
        self.assertTrue(admin_state[3], "control: the Administrator approval queues an account request")
        self.assertTrue(board_result["success"], board_result)
        self.assertTrue(board_state[1], f"board approval created no invoice: {board_result} {board_errors}")
        self.assertTrue(board_state[2], f"board approval created no dues schedule: {board_errors}")
        self.assertTrue(board_state[3], f"board approval queued no account request: {board_errors}")
        self.assertEqual(board_result.get("invoice") is None, admin_result.get("invoice") is None)
        self.assertEqual(
            (board_result.get("user_account_status"), len(board_state[2])),
            (admin_result.get("user_account_status"), len(admin_state[2])),
        )
        self.assertEqual(board_errors, admin_errors)
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", board_state[1], ["docstatus", "grand_total"]),
            frappe.db.get_value("Sales Invoice", admin_state[1], ["docstatus", "grand_total"]),
        )

    def _volunteer_after_approval_3022(self, user):
        """(volunteer status, volunteer-activation Error Log rows) after `user` approves a volunteering applicant
        with the activation checkbox ticked, through the real approve_application endpoint."""
        self.email = self._fresh_applicant_email()
        name = self._stage_and_confirm(interested_in_volunteering=1)
        errors = set(frappe.get_all("Error Log", pluck="name"))
        result = self._approve_as(name, user=user, activate_as_volunteer=True)
        self.assertTrue(result["success"], result)
        member = frappe.db.get_value(SUBMISSION, name, "member")
        volunteer = frappe.db.get_value("Volunteer", {"member": member}, ["name", "status"], as_dict=True)
        self.assertTrue(volunteer, "approval created no Volunteer at all")
        self.track_doc("Volunteer", volunteer.name)
        rows = frappe.get_all(
            "Error Log", {"name": ["not in", list(errors) or [""]], "method": ["like", "Volunteer activation%"]}, pluck="method"
        )
        return volunteer.status, rows

    def test_board_approver_activates_the_volunteer_3022(self):
        """Real-path regression guard: a board approval through approve_application ends with an Active
        Volunteer and no activation Error Log row. Not red before #3022's change: the endpoint seats the member
        in the chapter first, so the board user could already flip it."""
        status, error_rows = self._volunteer_after_approval_3022(self.board.user)
        self.assertEqual((status, error_rows), ("Active", []))

    def test_board_approver_activates_a_volunteer_created_by_the_activation_3022(self):
        """#3022 as measured: a member with NO Volunteer. The activation creates it (as the system user) and
        flips it to Active; that flip was saved as the board user and refused. Drives the helper
        approve_application calls (_activate_volunteer_if_requested), as the board user, past the endpoint's
        own chapter gate; the endpoint path above already has a Volunteer by then."""
        from verenigingen.api.membership_application_review import _activate_volunteer_if_requested

        member = self.create_test_member(first_name="Fresh", last_name="Vol3022", birth_date="1990-01-01")
        member.db_set("interested_in_volunteering", 1, update_modified=False)
        member.reload()
        self.assertFalse(frappe.db.exists("Volunteer", {"member": member.name}), "precondition: no Volunteer")
        errors = set(frappe.get_all("Error Log", pluck="name"))
        with self.as_user(self.board.user):
            activated = _activate_volunteer_if_requested(member, True)
        volunteer = frappe.db.get_value("Volunteer", {"member": member.name}, ["name", "status"], as_dict=True)
        rows = frappe.get_all(
            "Error Log", {"name": ["not in", list(errors) or [""]], "method": ["like", "Volunteer activation%"]}, pluck="method"
        )
        self.assertTrue(volunteer, "no Volunteer was created")
        self.track_doc("Volunteer", volunteer.name)
        self.assertEqual((volunteer.status, rows, activated), ("Active", [], True))

    def _orphan_volunteer_that_cannot_be_saved_3051(self):
        """A Volunteer with the applicant's email and no member (the activation adopts it), whose saved
        assignment row ends before it starts, so Volunteer.validate refuses the relink save. A real data fault
        the activation hits through the real flow. Fixture shortcut, stated: the bad child row is written
        with db_insert, because a normal save would refuse it; it stands in for a row that predates the rule."""
        old_owner = self.create_test_member(first_name="Old", last_name="Owner3051", birth_date="1990-01-01")
        volunteer = self.create_test_volunteer(member_name=old_owner.name, status="New")
        volunteer.db_set("email", self.email, update_modified=False)
        volunteer.db_set("member", None, update_modified=False)
        frappe.get_doc(
            {
                "doctype": "Volunteer Assignment",
                "parent": volunteer.name,
                "parenttype": "Volunteer",
                "parentfield": "assignment_history",
                "assignment_type": "Board Position",
                "role": "Secretary",
                "start_date": "2026-02-01",
                "end_date": "2026-01-01",
            }
        ).db_insert()
        return volunteer

    def _approve_with_activation_3051(self):
        name = self._stage_and_confirm(interested_in_volunteering=1)
        errors = set(frappe.get_all("Error Log", pluck="name"))
        result = self._approve_as(name, user=self.admin_user.email, activate_as_volunteer=True)
        rows = frappe.get_all(
            "Error Log",
            {"name": ["not in", list(errors) or [""]], "method": ["like", "Volunteer activation%"]},
            pluck="method",
        )
        return name, result, rows

    def test_a_failed_volunteer_activation_is_a_warning_not_plain_success_3051(self):
        """Ruling 2026-11-27: the approval stands, the response names the failed step, the failure is logged."""
        self.email = self._fresh_applicant_email()
        volunteer = self._orphan_volunteer_that_cannot_be_saved_3051()

        name, result, rows = self._approve_with_activation_3051()

        self.assertTrue(result["success"], result)
        self.assertEqual(
            frappe.db.get_value("Member", frappe.db.get_value(SUBMISSION, name, "member"), "status"), "Active"
        )
        self.assertNotEqual(frappe.db.get_value("Volunteer", volunteer.name, "status"), "Active")
        self.assertTrue(result.get("volunteer_activation_failed"), result)
        self.assertIn("volunteer could NOT be activated", result["message"])
        self.assertTrue(rows, "the failure must be logged")

    def test_control_a_working_volunteer_activation_carries_no_warning_3051(self):
        """CONTROL: same flow, same flag, no fault: Volunteer Active, no warning, no activation Error Log row."""
        self.email = self._fresh_applicant_email()
        name, result, rows = self._approve_with_activation_3051()

        member = frappe.db.get_value(SUBMISSION, name, "member")
        volunteer = frappe.db.get_value("Volunteer", {"member": member}, ["name", "status"], as_dict=True)
        self.track_doc("Volunteer", volunteer.name)
        self.assertEqual((volunteer.status, rows), ("Active", []))
        self.assertTrue(result["success"], result)
        self.assertFalse(result.get("volunteer_activation_failed"), result)
        self.assertNotIn("volunteer could NOT be activated", result["message"])

    def test_a_deadlock_during_volunteer_activation_propagates_3051(self):
        """A 1213 rolled the whole transaction back: the approval must not report success on top of it.
        Fault injected at get_volunteer_for_member, the first call inside the activation's own try, so it
        passes through both swallowing layers (service handler and the caller's)."""
        from verenigingen.services.volunteer import volunteer_activation_service as service

        self.email = self._fresh_applicant_email()
        name = self._stage_and_confirm(interested_in_volunteering=1)
        # Mock justified: Infrastructure fault injection - a MariaDB deadlock victim (1213) cannot be provoked on demand.
        with patch.object(service, "get_volunteer_for_member", side_effect=frappe.QueryDeadlockError("1213")):
            with self.assertRaises(frappe.QueryDeadlockError):
                self._approve_as(name, user=self.admin_user.email, activate_as_volunteer=True)

    def test_control_activation_scope_is_call_local_and_unauthorised_caller_refused_3022(self):
        """CONTROL (passes on the base too). The elevation is only inside the activation: afterwards the flag is gone, and a caller with no
        Volunteer write right is refused before any write."""
        from verenigingen.services.volunteer.volunteer_activation_service import activate_volunteer_record
        from verenigingen.utils.secure_operations import follow_on_ignore_permissions

        member = self.create_test_member(first_name="Scope", last_name="Check3022")
        member.db_set("interested_in_volunteering", 1, update_modified=False)
        plain = self.create_test_user_with_roles(
            email=f"plain3022.{frappe.generate_hash(length=6)}@example.com", roles=["Verenigingen Member"]
        )
        with self.as_user(plain.email):
            with self.assertRaises(frappe.ValidationError):
                activate_volunteer_record(member)
        self.assertFalse(frappe.db.exists("Volunteer", {"member": member.name}))
        with self.as_user(self.board.user):
            activate_volunteer_record(member)
        self.assertIsNone(follow_on_ignore_permissions())

    def _typed(self, role_profile):
        """A membership type carrying `role_profile`. The harness gives every type the Staff profile, which
        is NOT what a real member type carries, so a job test must pick its profile on purpose."""
        self.assertTrue(frappe.db.exists("Role Profile", role_profile), role_profile)
        membership_type = self.factory.ensure_membership_type(
            f"Profiled Type {frappe.generate_hash(length=6)}",
            {"amount": 25.00, "billing_period": "Monthly", "role_profile": role_profile},
        )
        membership_type.get_or_create_membership_item()
        return membership_type.name

    def _approve_capturing_jobs(self, user, **kwargs):
        """(response, [(method, kwargs)] of every job the approval enqueued). The RQ push is the only thing
        stubbed, so the test can run the account job itself, as the enqueuing user, the way a worker does."""
        jobs = []

        # Mock justified: Infrastructure - the RQ push; the captured call is executed by the test below.
        def capture(method, queue=None, timeout=None, job_name=None, enqueue_after_commit=False, **job_kwargs):
            jobs.append((method, job_kwargs))

        self.email = self._fresh_applicant_email()
        name = self._stage_and_confirm()
        with patch("frappe.enqueue", side_effect=capture):
            response = self._approve_as(name, user=user, create_invoice=False, **kwargs)
        return response, jobs

    def _run_account_job_as(self, user, jobs):
        """Run the queued account creation job as `user`, like execute_job: set the user, call the method."""
        from verenigingen.verenigingen.doctype.account_creation_request.account_creation_request import (
            ACCOUNT_JOB,
            APPROVED_ACCOUNT_JOB,
        )

        account_jobs = [(m, kw) for m, kw in jobs if m in (ACCOUNT_JOB, APPROVED_ACCOUNT_JOB)]
        self.assertEqual(len(account_jobs), 1, jobs)
        method, kwargs = account_jobs[0]
        # The job entry sets these three process-wide flags for the life of a worker process and never clears
        # them; here they would outlive the test (in_import alone breaks every later application staging).
        names = ("in_background_job", "bulk_account_creation", "in_import")
        before = {name: frappe.flags.get(name) for name in names}
        try:
            with self.as_user(user):
                return frappe.get_attr(method)(**kwargs), kwargs["request_name"]
        finally:
            for name, value in before.items():
                frappe.flags[name] = value

    def test_board_approval_account_request_is_processed_by_its_own_job_as_the_approver(self):
        """#1930: queuing the request is not enough, the JOB runs as the approver and the standard job and the
        pipeline's role gate need an administrator. The approval's job proves the approval and completes it."""
        response, jobs = self._approve_capturing_jobs(
            self.board.user, membership_type=self._typed("Verenigingen Member")
        )
        member = response["member"]

        result, request_name = self._run_account_job_as(self.board.user, jobs)

        self.assertTrue(result.success, result)
        self.assertEqual(frappe.db.get_value("Account Creation Request", request_name, "status"), "Completed")
        self.assertTrue(frappe.db.exists("User", self.email), "the member's user account exists")
        self.assertEqual(frappe.db.get_value("Member", member, "user"), self.email)

    def test_a_board_member_cannot_run_the_approval_job_for_a_request_they_did_not_approve(self):
        """Control: the approval's job is not a general ACR processor. A board member who did NOT approve
        the application is refused (their own approval is the proof), and nothing is processed."""
        response, jobs = self._approve_capturing_jobs(self.admin_user.email)
        outsider = self.create_test_board_member(self.chapter.name, permissions_level="Admin")
        self.expectErrorLog("Approved Account Creation Refused")

        result, request_name = self._run_account_job_as(outsider.user, jobs)

        self.assertFalse(result.success, result)
        self.assertEqual(frappe.db.get_value("Account Creation Request", request_name, "status"), "Queued")
        self.assertFalse(frappe.db.exists("User", self.email), "no account was created for the outsider's run")

    def _created_roles(self):
        return set(frappe.get_all("Has Role", {"parenttype": "User", "parent": self.email}, pluck="role"))

    def test_a_board_approver_cannot_mint_a_staff_account_by_picking_a_staff_membership_type(self):
        """#1930 round 3: the approver chooses the Membership Type and its role_profile rides onto the
        request. The approval's job must refuse a profile above member level: no User is created, the request
        is Failed with a reason and an Error Log row, and the approval itself stays done."""
        staff_type = self._typed("Verenigingen Staff")
        self.expectErrorLog("Approved Account Creation Refused")
        response, jobs = self._approve_capturing_jobs(self.board.user, membership_type=staff_type)

        result, request_name = self._run_account_job_as(self.board.user, jobs)

        self.assertEqual(
            frappe.db.get_value("Account Creation Request", request_name, "role_profile"),
            "Verenigingen Staff",
            "precondition: the approver's type put the Staff profile on the request",
        )
        self.assertFalse(result.success, result)
        self.assertFalse(frappe.db.exists("User", self.email), "a User was created from the elevated profile")
        status, reason = frappe.db.get_value(
            "Account Creation Request", request_name, ["status", "failure_reason"]
        )
        self.assertEqual(status, "Failed")
        self.assertIn("Verenigingen Staff", reason)
        self.assertTrue(
            frappe.db.exists("Error Log", {"method": "Approved Account Creation Refused"}),
            "the refusal left no Error Log row",
        )
        self.assertEqual(frappe.db.get_value("Member", response["member"], "status"), "Active")

    def test_an_administrator_approval_with_the_same_staff_type_still_creates_the_account(self):
        """Control for the guard above: the same Staff-profile type approved by an Administrator goes through
        the standard job (not the approval's), exactly as before, and the user gets the Staff profile roles."""
        staff_type = self._typed("Verenigingen Staff")
        response, jobs = self._approve_capturing_jobs(self.admin_user.email, membership_type=staff_type)

        result, request_name = self._run_account_job_as(self.admin_user.email, jobs)

        self.assertTrue(result.success, result)
        self.assertEqual(frappe.db.get_value("Account Creation Request", request_name, "status"), "Completed")
        self.assertIn("Verenigingen Staff", self._created_roles())

    def _board_request(self):
        """A board approval's account request and its queued job, for the ownership-leg controls."""
        response, jobs = self._approve_capturing_jobs(
            self.board.user, membership_type=self._typed("Verenigingen Member")
        )
        return response["member"], jobs

    def _expect_refused_untouched(self, user, jobs):
        self.expectErrorLog("Approved Account Creation Refused")
        result, request_name = self._run_account_job_as(user, jobs)
        self.assertFalse(result.success, result)
        self.assertIn("not backed by your approval", str(result.error_message))
        self.assertEqual(frappe.db.get_value("Account Creation Request", request_name, "status"), "Queued")
        self.assertFalse(frappe.db.exists("User", self.email))

    def test_leg_requested_by_a_request_filed_by_someone_else_is_refused(self):
        """(a) the caller approved the member's application, but somebody else filed the request."""
        member, jobs = self._board_request()
        request_name = frappe.db.get_value("Account Creation Request", {"source_record": member}, "name")
        frappe.db.set_value(  # probe shortcut: stands in for a request filed by another user
            "Account Creation Request", request_name, "requested_by", self.admin_user.email
        )
        self._expect_refused_untouched(self.board.user, jobs)

    def test_leg_reviewed_by_a_request_filed_by_the_caller_for_a_member_someone_else_approved(self):
        """(b) the caller filed the request, but another user approved the application."""
        member, jobs = self._board_request()
        application = frappe.db.get_value(SUBMISSION, {"member": member}, "name")
        frappe.db.set_value(  # probe shortcut: stands in for another reviewer
            SUBMISSION, application, "reviewed_by", self.admin_user.email
        )
        self._expect_refused_untouched(self.board.user, jobs)

    def test_leg_member_a_request_for_a_different_member_than_the_approved_one_is_refused(self):
        """(c) the application the caller approved names another member than the request's."""
        member, jobs = self._board_request()
        application = frappe.db.get_value(SUBMISSION, {"member": member}, "name")
        other = self.factory.create_test_member(email=self._fresh_applicant_email()).name
        frappe.db.set_value(SUBMISSION, application, "member", other)  # probe shortcut
        self._expect_refused_untouched(self.board.user, jobs)

    def test_leg_status_a_request_whose_application_is_not_approved_is_refused(self):
        """(d) the caller reviewed the member's application but it is not Approved."""
        member, jobs = self._board_request()
        application = frappe.db.get_value(SUBMISSION, {"member": member}, "name")
        frappe.db.set_value(SUBMISSION, application, "status", "Rejected")  # probe shortcut
        self._expect_refused_untouched(self.board.user, jobs)

    def test_board_approval_creates_the_membership_item_and_invoice_for_a_type_without_one(self):
        """#1930 (the 'insert on Item' refusal): the first invoice of a membership type creates its Item.
        A board approver cannot create an Item, so that step runs with permission checks bypassed, as the
        approver (maintainer ruling 2026-11-12). No role is granted to anyone: the harness's Creation User is
        left as it is, so a pass proves the Item is made by the approver's own bypassed write."""
        fresh_type = self.factory.ensure_membership_type(
            f"Board Item Type {frappe.generate_hash(length=6)}", {"amount": 25.00, "billing_period": "Monthly"}
        )
        item_code = f"MEM-{fresh_type.membership_type_name}".upper().replace(" ", "-")
        self.assertFalse(frappe.db.exists("Item", item_code), "precondition: no membership Item yet")
        name = self._stage_and_confirm(selected_membership_type=fresh_type.name)

        result = self._approve_as(name, user=self.board.user, create_invoice=True)

        self.assertTrue(frappe.db.exists("Item", item_code), result)
        self.assertTrue(frappe.db.exists("Sales Invoice", result.get("invoice")), result)
        self.assertFalse(result["invoice_failed"], result)
        self.assertEqual(
            frappe.db.get_value("Sales Invoice", result["invoice"], "owner"),
            self.board.user,
            "the approver stays the owner of what the follow-on steps create",
        )

    def test_the_bypass_never_outlives_its_scope(self):
        """The permission bypass is a request-local flag: it is restored when the block ends, on an exception
        too, and a nested scope hands back the outer one. After a real approval it is off again."""
        from verenigingen.utils.secure_operations import authorised_follow_on_steps, follow_on_ignore_permissions

        self.assertIsNone(follow_on_ignore_permissions())
        with self.assertRaises(RuntimeError):
            with authorised_follow_on_steps():
                self.assertTrue(follow_on_ignore_permissions())
                with authorised_follow_on_steps():
                    pass
                self.assertTrue(follow_on_ignore_permissions(), "the inner scope ended, the outer one has not")
                raise RuntimeError("a failing step")
        self.assertIsNone(follow_on_ignore_permissions())

        name = self._stage_and_confirm()
        self._approve_as(name, user=self.board.user, create_invoice=True)
        self.assertIsNone(follow_on_ignore_permissions(), "left on after a real approval")

    def test_without_the_bypass_a_board_member_still_cannot_write_those_records(self):
        """Control for the whole file: the records the follow-on steps create are refused to the board
        approver outside the scope (this is what the bypass exists for), so the green tests above are not
        green because the board member could always write them."""
        from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule import (
            MembershipDuesSchedule,
        )

        name = self._stage_and_confirm()
        member = self._approve_as(name, user=self.admin_user.email)["member"]
        schedule = frappe.get_value("Membership Dues Schedule", {"member": member, "is_template": 0}, "name")
        frappe.db.delete("Membership Dues Schedule", {"name": schedule})
        with self.as_user(self.board.user):
            with self.assertRaises(frappe.PermissionError):
                MembershipDuesSchedule.create_from_template(
                    member, membership_type=self.membership_type.name
                )

    def test_a_failed_dues_schedule_fails_the_board_approval_and_leaves_it_pending(self):
        """#2133 (maintainer ruling 2026-11-24, replacing "approve and flag dues_schedule_failed"): a board
        approval whose dues schedule cannot be created FAILS and rolls back. The fault is injected at the
        schedule factory's boundary (the only way to make a permitted write fail); the Error Log row is the
        service's own."""
        from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule import (
            MembershipDuesSchedule,
        )

        self.expectErrorLog("Dues Schedule Creation Failed")
        name = self._stage_and_confirm()

        # Mock justified: Infrastructure fault injection - a data fault that makes the factory raise.
        with patch.object(MembershipDuesSchedule, "create_from_template", side_effect=Exception("boom")):
            with self.assertRaises(frappe.ValidationError) as refused:
                self._approve_as(name, user=self.board.user, create_invoice=False)

        self.assertIn("dues schedule could not be created", str(refused.exception))
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0)

    def test_board_member_of_another_chapter_is_refused_and_nothing_is_created(self):
        """Control: the bypass starts only AFTER authorisation. A board member of a chapter that is not the
        applicant's is refused BY THE AUTHORISATION CHECK (its own message), the approval core is never
        reached, and no Member, invoice, schedule or account request appears.

        The refusal text and the never-reached core are asserted because a downstream step that happened to
        refuse the outsider would pass a bare assertRaises even if the authorisation itself were bypassed."""
        outsider = self.create_test_board_member(self.other_chapter.name, permissions_level="Admin")
        name = self._stage_and_confirm()  # an application of self.chapter
        invoices = frappe.db.count("Sales Invoice")
        requests = frappe.db.count("Account Creation Request")
        errors = frappe.db.count("Error Log")
        # Mock justified: tripwire on an internal boundary - the test only needs to know the core ran.
        with patch(
            "verenigingen.services.member.application.application_materialiser.materialise_member",
            side_effect=AssertionError("the approval core ran for an unauthorised approver"),
        ) as core:
            with self.assertRaises(frappe.PermissionError) as refused:
                self._approve_as(name, user=outsider.user, create_invoice=True, activate_as_volunteer=True)

        self.assertIn("You don't have permission to approve this application", str(refused.exception))
        core.assert_not_called()
        self.assertEqual(frappe.db.count("Error Log"), errors)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0)
        self.assertEqual(frappe.db.count("Sales Invoice"), invoices)
        self.assertEqual(frappe.db.count("Account Creation Request"), requests)

    def test_board_member_cannot_place_member_in_a_chapter_they_do_not_manage(self):
        """Ruling AR / #1908: refused for an unmanaged chapter, with the shared helper's message (it used
        to be a PermissionError from the branch's own "another chapter" guard)."""
        name = self._stage_and_confirm()

        with self.assertRaisesRegex(frappe.ValidationError, "cannot be assigned"):
            self._approve_as(name, user=self.board.user, chapter=self.other_chapter.name)

        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0)

    def test_foreign_and_unknown_application_reject_refused_identically(self):
        foreign = self._foreign_application()
        unknown = f"nonexistent-{frappe.generate_hash(length=8)}"

        self._reject_as_board_probe(unknown)  # warm the caches: the first call of a process reads cold
        foreign_result = self._reject_as_board_probe(foreign)
        unknown_result = self._reject_as_board_probe(unknown)

        self.assertEqual(foreign_result[0], frappe.PermissionError, foreign_result)
        self.assertEqual(foreign_result, unknown_result)
        self.assertEqual(frappe.db.get_value(SUBMISSION, foreign, "status"), "Pending Review")

    def test_board_member_rejects_own_chapter_application(self):
        name = self._stage_and_confirm()

        result = self._reject_as(name, user=self.board.user)

        self.assertTrue(result["success"], result)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Rejected")


class TestApprovalDefaultsBlankAccountHolder(ApprovalCase):
    """#1988: an application with an IBAN and no account holder name. Approval fills the holder with the
    applicant's full name (maintainer ruling 2026-11-03) and writes the IBAN history row as usual.

    Driven through the real flow (submit_application / submit_short_application -> confirm ->
    approve_application); no field is set directly to stand in for it."""

    def _approval_errors(self, member_name):
        """Error Log rows the approval's service layer wrote about this member (MyISAM: not rolled back)."""
        return frappe.get_all(
            "Error Log",
            {"method": "MemberApprovalService Error", "error": ["like", f"%{member_name}%"]},
            pluck="error",
        )

    def _assert_holder_defaulted(self, name, **approver):
        result = self._approve_as(name, **approver)
        self.assertTrue(result["success"], result)
        member = frappe.get_doc("Member", frappe.db.get_value(SUBMISSION, name, "member"))
        self.assertTrue(member.full_name)
        self.assertEqual(member.bank_account_name, member.full_name)
        rows = [row for row in member.iban_history if row.iban.replace(" ", "") == IBAN]
        self.assertEqual(len(rows), 1, "one IBAN history row for the application's IBAN")
        self.assertEqual((rows[0].bank_account_name, rows[0].is_active), (member.full_name, 1))
        self.assertEqual(self._approval_errors(member.name), [])
        return member

    def test_full_form_blank_holder_defaults_to_full_name_as_admin(self):
        name = self._stage_and_confirm(iban=IBAN)
        self._assert_holder_defaulted(name)

    def test_full_form_blank_holder_defaults_to_full_name_as_board_member(self):
        board = self.create_test_board_member(self.chapter.name, permissions_level="Admin")
        name = self._stage_and_confirm(iban=IBAN)
        self._assert_holder_defaulted(name, user=board.user)

    def test_short_form_blank_holder_defaults_to_full_name(self):
        name = self._stage_short_and_confirm(bank_account_name="")
        self._assert_holder_defaulted(name)

    def test_whitespace_holder_on_the_existing_member_counts_as_blank(self):
        """The application's own whitespace is stripped upstream, so only a stored one reaches the helper's
        strip. PROBE SHORTCUT, stated: the Member's whitespace holder is written straight to the database
        (the forms cannot produce it); the termination, reapplication and approval are the real flow."""
        member = self._voluntarily_quit_member_with_iban()
        frappe.db.set_value("Member", member.name, "bank_account_name", "   ")
        name = self._stage_short_and_confirm(bank_account_name="")
        result = self._approve_as(name)
        self.assertTrue(result["success"], result)
        member.reload()
        self.assertEqual(member.bank_account_name, member.full_name)
        self.assertEqual([row.bank_account_name for row in member.iban_history], [member.full_name])
        self.assertEqual(self._approval_errors(member.name), [])

    def test_supplied_holder_is_kept(self):
        name = self._stage_and_confirm(iban=IBAN, bank_account_name="J. Holder-Other")
        result = self._approve_as(name)
        self.assertTrue(result["success"], result)
        member = frappe.get_doc("Member", frappe.db.get_value(SUBMISSION, name, "member"))
        self.assertNotEqual(member.full_name, "J. Holder-Other")  # a real control: the default differs
        self.assertEqual(member.bank_account_name, "J. Holder-Other")
        rows = [row for row in member.iban_history if row.iban.replace(" ", "") == IBAN]
        self.assertEqual([row.bank_account_name for row in rows], ["J. Holder-Other"])

    def test_reapplication_of_quit_member_with_iban_and_no_holder(self):
        """The fixture #1988's thread names: a Member with an IBAN and no holder who reapplies."""
        member = self._voluntarily_quit_member_with_iban()
        self.assertFalse(frappe.db.get_value("Member", member.name, "bank_account_name"))
        name = self._stage_short_and_confirm(bank_account_name="")
        result = self._approve_as(name)
        self.assertTrue(result["success"], result)
        member.reload()
        self.assertEqual(member.bank_account_name, member.full_name)
        self.assertEqual([row.bank_account_name for row in member.iban_history], [member.full_name])
        self.assertEqual(self._approval_errors(member.name), [])

    def test_reapplication_keeps_the_members_existing_holder(self):
        """Control: a holder already on the Member is a supplied one; a blank application must not replace it."""
        member = self._voluntarily_quit_member_with_iban(bank_account_name="Old Holder")
        name = self._stage_short_and_confirm(bank_account_name="")
        result = self._approve_as(name)
        self.assertTrue(result["success"], result)
        member.reload()
        self.assertNotEqual(member.full_name, "Old Holder")
        self.assertEqual(member.bank_account_name, "Old Holder")
        self.assertEqual(self._approval_errors(member.name), [])


class TestApplicationChanges(ApprovalCase):
    """#1765 task 6: the change preview a reviewer sees before approving.

    Driven through the real flow (submit -> confirm -> preview / approve). Fixture shortcuts, stated: the
    Member's address and (for the answers test) application_custom_fee are db writes standing in for "the
    state an earlier approval left", so those tests prove the preview, not that the state is reachable so."""

    def setUp(self):
        super().setUp()
        self.board = self.create_test_board_member(self.chapter.name, permissions_level="Admin")

    def _quit_member_matching_form(self, **fields):
        """A voluntarily-Quit Member whose every application-writable field already equals what
        _full_form_data supplies, except the ones passed in `fields`."""
        values = {
            "first_name": "Appr",
            "iban": IBAN,
            "contact_number": "+31612345678",
            "birth_date": add_days(today(), -365 * 30),
            "selected_membership_type": self.membership_type.name,
        }
        values.update(fields)
        member = self._voluntarily_quit_member_with_iban_values(values)
        with self.as_user(self.admin_user.email):
            address = frappe.get_doc(
                {
                    "doctype": "Address",
                    "address_title": "Appr Applicant",
                    "address_type": "Personal",
                    "address_line1": "123 Test Street",
                    "city": "Amsterdam",
                    "country": "Netherlands",
                    "pincode": "1234AB",
                    "email_id": self.email,
                    "is_primary_address": 1,
                }
            ).insert()
        self.track_doc("Address", address.name)
        frappe.db.set_value("Member", member.name, "primary_address", address.name)  # fixture shortcut
        return member

    def _voluntarily_quit_member_with_iban_values(self, values):
        member = self.create_test_member(email=self.email, **values)
        execute_real_termination(self, member.name, today())
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit")
        return member

    def _changes_as(self, name, user=None):
        with self.as_user(user or self.admin_user.email):
            return get_application_changes(name)

    def _rows(self, name, user=None):
        return {row["field"]: row for row in self._changes_as(name, user)}

    def test_changes_list_only_differing_supplied_fields(self):
        member = self._quit_member_matching_form()
        name = self._stage_and_confirm(iban=OTHER_IBAN, last_name="Renamed")  # phone not changed: same as the Member's
        control = frappe.db.get_value("Member", member.name, "contact_number")
        self.assertEqual(control, "+31612345678", "control: the Member has a phone the application also supplies")

        rows = self._rows(name)

        self.assertEqual(set(rows), {"iban", "last_name"}, rows)
        self.assertEqual(rows["last_name"]["proposed"], "Renamed")
        self.assertNotEqual(rows["last_name"]["current"], "Renamed")
        self.assertEqual(rows["iban"]["proposed"], OTHER_IBAN)
        self.assertEqual(rows["iban"]["current"].replace(" ", ""), IBAN)
        self.assertTrue(rows["iban"]["label"] and rows["last_name"]["label"])

    def test_new_applicant_has_no_changes(self):
        name = self._stage_and_confirm()
        self.assertEqual(frappe.db.count("Member", {"email": self.email}), 0, "precondition: no Member exists")

        self.assertEqual(self._changes_as(name), [])

    def test_preview_matches_write(self):
        """Snapshot every Member field before and after the real approval. Every previewed field must have
        changed to exactly the previewed value, and every other change must be one the approval itself
        makes (lifecycle and the approval core's own writes), named below."""
        member = self._quit_member_matching_form(last_name="Before")
        name = self._stage_and_confirm(
            iban=OTHER_IBAN,
            last_name="Renamed",
            bank_account_name="New Holder",
            payment_method="SEPA Direct Debit",
            city="Utrecht",
            address_line2="2 hoog",
        )
        preview = self._rows(name)
        self.assertTrue(preview, "control: the preview has rows to match")
        self.assertIn("address", preview, "control: this application changes the address")
        before = frappe.get_doc("Member", member.name).as_dict(no_default_fields=False)

        self._approve_as(name)

        after = frappe.get_doc("Member", member.name).as_dict(no_default_fields=False)
        changed = {
            field
            for field in set(before) | set(after)
            if not isinstance(before.get(field), list) and _norm(before.get(field)) != _norm(after.get(field))
        }
        for field, row in preview.items():
            if field == "address":  # not a Member field: asserted against the new Address below
                continue
            self.assertIn(field, changed, f"{field} previewed but approval did not change it")
            self.assertEqual(_norm(after[field]), _norm(row["proposed"]), field)
        self.assertNotEqual(after.primary_address, before.primary_address, "approval re-points the address")
        written = frappe.db.get_value("Address", after.primary_address, ["address_line1", "address_line2", "city", "pincode"], as_dict=True)
        self.assertEqual((written.city, written.address_line2), ("Utrecht", "2 hoog"))
        for part in (written.address_line1, written.address_line2, written.pincode, written.city):
            self.assertIn(part, preview["address"]["proposed"], "the previewed address is the one written")
        self.assertIn("Amsterdam", preview["address"]["current"])
        unexplained = changed - set(preview) - _APPROVAL_OWN_WRITES
        self.assertEqual(unexplained, set(), "approval changed fields the preview did not show")

    def test_preview_includes_answers_and_dues_choice(self):
        """A short-form reapplication also replaces the answers and the dues choice: both are in the preview."""
        member = self._voluntarily_quit_member_with_iban_values({"iban": IBAN})
        frappe.db.set_value("Member", member.name, "application_custom_fee", 5)  # fixture shortcut: an earlier application's fee
        name = self._stage_short_and_confirm()

        rows = self._rows(name)

        self.assertIn("application_door", rows, "an answer the short form replaces")
        self.assertEqual(rows["application_door"]["proposed"], frappe.db.get_value(SUBMISSION, name, "door"))
        self.assertIn("application_custom_fee", rows, "the dues choice the short form sets (7.50)")
        self.assertEqual((rows["application_custom_fee"]["current"], rows["application_custom_fee"]["proposed"]), (5, 7.5))

    def test_blank_supplied_field_is_not_listed(self):
        """The short form sends no birth date and no mobile number; the Member keeps its own (approval
        writes nothing there), so they are not rows."""
        member = self._voluntarily_quit_member_with_iban_values(
            {"iban": IBAN, "contact_number": "+31699999999", "birth_date": add_days(today(), -365 * 41)}
        )
        self.assertTrue(frappe.db.get_value("Member", member.name, "contact_number"), "control: the Member has a phone")
        name = self._stage_short_and_confirm()

        rows = self._rows(name)

        self.assertIn("application_door", rows, "control: the preview ran and has rows")
        self.assertNotIn("contact_number", rows)
        self.assertNotIn("birth_date", rows)

    def test_address_is_one_row_only_when_it_differs(self):
        self._quit_member_matching_form()
        same = self._stage_and_confirm()
        self.assertNotIn("address", self._rows(same), "the application supplies the address the Member has")

        moved = self._stage_and_confirm(address_line1="9 Other Road", city="Utrecht")
        rows = self._rows(moved)

        self.assertIn("address", rows)
        self.assertIn("123 Test Street", rows["address"]["current"])
        self.assertIn("9 Other Road", rows["address"]["proposed"])
        self.assertIn("Utrecht", rows["address"]["proposed"])

    def _address_rows(self, **form):
        member = self._quit_member_matching_form()
        last_name = frappe.db.get_value("Member", member.name, "last_name")  # the factory decorates the name
        return self._rows(self._stage_and_confirm(last_name=last_name, **form))

    def test_address_line2_alone_is_a_change(self):
        rows = self._address_rows(address_line2="2 hoog")

        self.assertEqual(set(rows), {"address"}, rows)
        self.assertIn("2 hoog", rows["address"]["proposed"])
        self.assertNotIn("2 hoog", rows["address"]["current"])

    def test_state_alone_is_a_change(self):
        rows = self._address_rows(state="Utrecht")

        self.assertEqual(set(rows), {"address"}, rows)
        self.assertIn("Utrecht", rows["address"]["proposed"])

    def test_postcode_spacing_and_case_are_not_a_change(self):
        rows = self._address_rows(postal_code="1234 ab")

        self.assertEqual(rows, {}, "1234AB and '1234 ab' are the same postcode")

    def _stage_with_fee(self, fee):
        """Fixture shortcut, stated: the payload is edited after staging to carry a custom fee (the form
        validates the amount, and a malformed one cannot be submitted through it)."""
        self._quit_member_matching_form()
        name = self._stage_and_confirm()
        payload = json.loads(frappe.db.get_value(SUBMISSION, name, "payload"))
        payload.update({"custom_contribution_fee": fee, "uses_custom_amount": 1})
        frappe.db.set_value(SUBMISSION, name, "payload", json.dumps(payload))
        return name

    def test_preview_does_not_name_the_previewer_as_fee_approver(self):
        name = self._stage_with_fee("12.5")

        rows = self._rows(name)

        self.assertEqual(rows["dues_rate"]["proposed"], 12.5, "control: the custom fee is previewed")
        self.assertIn("fee_override_reason", rows)
        self.assertNotIn("fee_override_by", rows)
        self.assertNotIn("fee_override_date", rows)
        self.assertNotIn(self.admin_user.email, json.dumps(rows, default=str))

    def test_approval_still_stamps_the_approver_on_a_custom_fee(self):
        name = self._stage_with_fee("12.5")
        member = frappe.db.get_value("Member", {"email": self.email})
        # #2133: approval FAILS when the dues schedule cannot be created, and the 12.5 fee is below this
        # type's 25 minimum. This test used to pass only because that refusal was swallowed (no schedule,
        # approval "succeeded"); bring the minimums down as _stage_short_and_confirm does, so the fee is valid.
        template = frappe.db.get_value(
            "Membership Dues Schedule", {"is_template": 1, "membership_type": self.membership_type.name}, "name"
        )
        frappe.db.set_value("Membership Dues Schedule", template, "minimum_amount", 2.5)
        frappe.db.set_value("Membership Type", self.membership_type.name, "minimum_amount", 2.5)

        self._approve_as(name)

        stamped = frappe.db.get_value("Member", member, ["fee_override_by", "fee_override_date", "application_custom_fee"], as_dict=True)
        self.assertEqual(stamped.application_custom_fee, 12.5, "control: the fee was applied")
        self.assertEqual(stamped.fee_override_by, self.admin_user.email)
        assert_written_today(self, stamped.fee_override_date)

    def test_preview_of_a_malformed_fee_writes_no_error_log(self):
        from verenigingen.services.member.approval.application_helpers import _apply_custom_contribution_fee

        name = self._stage_with_fee("not-a-number")
        # Control: the helper does log this input when it is not a preview, so a zero delta below is the
        # preview's doing, not an input that never reaches the log.
        # (the helper passes message and title swapped, so the text is in `method`)
        logged = {"method": ["like", "Error converting custom_contribution_fee%"]}
        self.expectErrorLog("Error converting custom_contribution_fee")
        errors = frappe.db.count("Error Log", logged)
        _apply_custom_contribution_fee(frappe._dict(), {"custom_contribution_fee": "not-a-number"})
        self.assertEqual(frappe.db.count("Error Log", logged), errors + 1)
        before = frappe.db.count("Error Log")

        self._rows(name)

        self.assertEqual(frappe.db.count("Error Log"), before)

    def test_iban_is_masked_for_a_board_member_and_full_for_an_administrator(self):
        self._quit_member_matching_form()
        name = self._stage_and_confirm(iban=OTHER_IBAN)

        board_row = self._rows(name, self.board.user)["iban"]
        admin_row = self._rows(name)["iban"]

        self.assertEqual(admin_row["proposed"], OTHER_IBAN)
        self.assertEqual(admin_row["current"].replace(" ", ""), IBAN)
        for side, full in (("current", IBAN), ("proposed", OTHER_IBAN)):
            shown = board_row[side]
            self.assertNotEqual(shown.replace(" ", ""), full, side)
            self.assertTrue(shown.endswith(full[-4:]), f"{side}: the last 4 characters stay visible")
            self.assertNotIn(full[4:-4], shown.replace(" ", ""), side)
        self.assertNotIn(OTHER_IBAN[2:-4], json.dumps(self._changes_as(name, self.board.user)))

    def test_system_manager_alone_sees_the_full_iban(self):
        """Ruling: Verenigingen Administrator AND System Manager. A System Manager without the other role."""
        self._quit_member_matching_form()
        name = self._stage_and_confirm(iban=OTHER_IBAN)
        sysman = self.create_test_user_with_roles(
            email=f"appr.sysman.{frappe.generate_hash(length=6)}@example.com", roles=["System Manager"]
        )

        self.assertEqual(self._rows(name, sysman.email)["iban"]["proposed"], OTHER_IBAN)

    def test_a_basic_seat_may_read(self):
        """Ruling N: any active seat in the application's chapter reads (the IBAN is masked)."""
        basic = self.create_test_board_member(self.chapter.name, permissions_level="Basic")
        self._quit_member_matching_form()
        name = self._stage_and_confirm(iban=OTHER_IBAN)

        rows = self._rows(name, basic.user)

        self.assertIn("iban", rows)
        self.assertNotEqual(rows["iban"]["proposed"], OTHER_IBAN)

    def _preview_probe(self, name, user):
        """(type, message, message_log delta, Error Log delta, query count) of get_application_changes."""
        from verenigingen.tests.utils.query_counter import count_queries

        errors = frappe.db.count("Error Log")
        frappe.clear_messages()
        before = len(frappe.local.message_log)
        kind = message = None
        with self.as_user(user):
            # Mock justified: Infrastructure - the RQ push. The security event of a refusal is a job a worker
            # runs outside the request; inline under test its rows would count toward the query total.
            with patch("frappe.enqueue"), count_queries() as counter:
                try:
                    get_application_changes(name)
                except Exception as error:
                    kind, message = type(error), str(error)
        log = _message_log_without_exc_id(list(frappe.local.message_log)[before:])
        queries = len([q for q in counter.queries if "Error Log" not in q])
        return kind, message, log, frappe.db.count("Error Log") - errors, queries

    def test_foreign_and_unknown_application_refused_identically(self):
        other_chapter = self.factory.ensure_test_chapter(
            f"Test Other {frappe.generate_hash(length=6)}", {"short_name": "OTH", "country": "Netherlands"}
        )
        self._quit_member_matching_form()
        foreign = self._stage_and_confirm(selected_chapter=other_chapter.name)
        unknown = f"nonexistent-{frappe.generate_hash(length=8)}"

        user = self.board.user  # clears the API's security tier, so the application check is what refuses
        self._preview_probe(unknown, user)  # warm the caches: the first call of a process reads cold
        foreign_result = self._preview_probe(foreign, user)
        unknown_result = self._preview_probe(unknown, user)

        self.assertEqual(foreign_result[0], frappe.PermissionError, foreign_result)
        self.assertEqual(foreign_result, unknown_result)


REFERENCE_COLUMNS = (
    "reference_name",
    "link_name",
    "docname",
    "ref_docname",
    "attached_to_name",
    "document_name",
    "reference_docname",
    "share_name",
    "timeline_name",
    "parent",
)


def rows_referencing(name):
    """{table: count} of every row in every table whose reference-like column holds `name`.

    Found by asking information_schema, not by listing the doctypes we expect: a dependent we did not
    think of (Version, ToDo, Email Queue, ...) shows up here too."""
    found = {}
    columns = frappe.db.sql(
        "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = DATABASE() "
        "AND column_name IN %(cols)s AND table_name LIKE 'tab%%'",
        {"cols": REFERENCE_COLUMNS},
    )
    for table, column in columns:
        if table == f"tab{SUBMISSION}":
            continue
        count = frappe.db.sql(f"SELECT COUNT(*) FROM `{table}` WHERE `{column}` = %s", name)[0][0]
        if count:
            found[f"{table[3:]}.{column}"] = count
    return found


class TestRequestMoreInfo(ApprovalCase):
    """#1765 task 7b / #1874: a reviewer asks an applicant for more information. Driven through the real flow
    (submit -> confirm -> request_more_info -> approve). SMTP delivery is the only stub: the Communication
    is inserted by the real `_make`, so the rows these tests read are the ones production writes."""

    def setUp(self):
        super().setUp()
        self.other_chapter = self.factory.ensure_test_chapter(
            f"Test Other {frappe.generate_hash(length=6)}", {"short_name": "OTH", "country": "Netherlands"}
        )
        self.board = self.create_test_board_member(self.chapter.name, permissions_level="Admin")

    def _ask_as(self, name, user=None, info="Please send a copy of your ID", **service):
        from frappe.core.doctype.communication.communication import Communication

        with self.as_user(user or self.admin_user.email):
            # Mock justified: External Service - SMTP delivery (and the site's outgoing account) are not the logic under test
            with patch.object(Communication, "get_outgoing_email_account", return_value=True):
                with patch.object(Communication, "send_email", **service):
                    return request_more_info(name, info)

    def _threads(self, doctype, name):
        return frappe.get_all(
            "Communication",
            {"reference_doctype": doctype, "reference_name": name},
            ["name", "recipients", "subject", "content", "sent_or_received"],
        )

    def _notes(self, name):
        return frappe.get_all(
            "Comment",
            {"reference_doctype": SUBMISSION, "reference_name": name, "comment_type": "Info"},
            ["content", "owner", "comment_email"],
        )

    def test_request_mails_the_applicant_through_the_application_and_records_the_asker(self):
        name = self._stage_and_confirm()
        before = frappe.db.get_value(SUBMISSION, name, ["status", "reviewed_by", "review_date"], as_dict=True)

        result = self._ask_as(name, info="Please send a copy of your ID")

        self.assertTrue(result["success"])
        self.assertTrue(result["mail_sent"])
        threads = self._threads(SUBMISSION, name)
        self.assertEqual(len(threads), 1)
        self.assertEqual(threads[0].recipients, self.email)
        self.assertEqual(threads[0].sent_or_received, "Sent")
        self.assertIn("Please send a copy of your ID", threads[0].content)
        notes = self._notes(name)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].owner, self.admin_user.email)
        self.assertIn(self.admin_user.email, notes[0].content)
        self.assertEqual(
            frappe.db.get_value(SUBMISSION, name, ["status", "reviewed_by", "review_date"], as_dict=True), before
        )

    def test_the_application_can_still_be_approved_afterwards(self):
        name = self._stage_and_confirm()
        self._ask_as(name)

        approved = self._approve_as(name)

        self.assertTrue(approved["success"], approved)
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Approved")
        self.assertEqual(frappe.db.get_value("Member", {"email": self.email}, "status"), "Active")

    def test_the_applicant_name_and_the_request_are_escaped_in_the_mail(self):
        name = self._stage_and_confirm()
        # Probe shortcut: the form refuses markup in a name, so the stored name is set directly. This proves the
        # mail escapes whatever the record holds, not that a name with markup is reachable through the form.
        frappe.db.set_value(SUBMISSION, name, "applicant_name", "<b>Bold</b>")

        self._ask_as(name, info="<script>alert(1)</script> & more\nsecond line")

        content = self._threads(SUBMISSION, name)[0].content
        self.assertNotIn("<script>", content)
        self.assertNotIn("<b>Bold</b>", content)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt; &amp; more<br>second line", content)
        self.assertIn("&lt;b&gt;Bold&lt;/b&gt;", content)

    def test_an_apostrophe_and_an_ampersand_in_the_request_are_escaped_once_over_keyword_arguments(self):
        """#2391 sibling: over HTTP every argument is a keyword, so the decorator's escaping pass runs (the
        positional calls above skip it); the mail and the timeline note must still escape the text once."""
        from frappe.core.doctype.communication.communication import Communication

        name = self._stage_and_confirm()
        info = "Don't forget <b>x</b> & more"

        with self.as_user(self.admin_user.email):
            # Mock justified: External Service - SMTP delivery
            with patch.object(Communication, "get_outgoing_email_account", return_value=True):
                with patch.object(Communication, "send_email"):
                    request_more_info(application_name=name, info_needed=info)

        expected = "Don't forget &lt;b&gt;x&lt;/b&gt; &amp; more"  # escaped once (Frappe's escape_html keeps ')
        content = self._threads(SUBMISSION, name)[0].content
        self.assertIn(expected, content)
        self.assertNotIn("&amp;amp;", content)
        self.assertNotIn("&amp;lt;", content)
        self.assertIn(expected, self._notes(name)[0].content)

    def test_an_empty_request_is_refused_and_writes_nothing(self):
        name = self._stage_and_confirm()

        with self.assertRaisesRegex(frappe.ValidationError, "Describe the information"):
            self._ask_as(name, info="   ")

        self.assertEqual(self._threads(SUBMISSION, name), [])
        self.assertEqual(self._notes(name), [])

    def test_non_pending_review_application_refused_and_unchanged(self):
        approved = self._stage_and_confirm()
        self._approve_as(approved)
        self.email = self._fresh_applicant_email()
        older = self._stage_and_confirm()
        self._stage_and_confirm()
        self.email = self._fresh_applicant_email()
        rejected = self._stage_and_confirm()
        self._reject_as(rejected)
        self.assertEqual(frappe.db.get_value(SUBMISSION, older, "status"), "Superseded", "precondition")
        fields = ["status", "member", "reviewed_by", "review_date", "review_notes", "modified"]

        for name in (approved, older, rejected):
            before = frappe.db.get_value(SUBMISSION, name, fields, as_dict=True)
            threads = len(self._threads(SUBMISSION, name))
            with self.assertRaisesRegex(frappe.ValidationError, "cannot be asked for more information"):
                self._ask_as(name)
            self.assertEqual(frappe.db.get_value(SUBMISSION, name, fields, as_dict=True), before)
            self.assertEqual(len(self._threads(SUBMISSION, name)), threads, "no mail for a closed application")
            self.assertEqual(self._notes(name), [])

    def test_a_member_is_never_written_or_mailed(self):
        member = self._voluntarily_quit_member_with_iban()
        name = self._stage_and_confirm()
        snapshot = frappe.db.get_value("Member", member.name, ["modified", "status", "application_status"])
        threads = len(self._threads("Member", member.name))

        self._ask_as(name)

        self.assertEqual(
            frappe.db.get_value("Member", member.name, ["modified", "status", "application_status"]), snapshot
        )
        self.assertEqual(len(self._threads("Member", member.name)), threads)
        self.assertEqual(len(self._threads(SUBMISSION, name)), 1)

    def test_mail_failure_is_reported_logged_and_keeps_the_request(self):
        name = self._stage_and_confirm()
        self.expectErrorLog("Information request mail failed")
        errors = frappe.db.count("Error Log", {"method": ["like", "Information request mail failed%"]})
        frappe.clear_messages()
        before = len(frappe.local.message_log)

        result = self._ask_as(name, side_effect=frappe.OutgoingEmailError("smtp boom"))

        self.assertTrue(result["success"])
        self.assertFalse(result["mail_sent"])
        self.assertIn("could not be sent", result["message"])
        self.assertTrue(
            any("could not be sent" in str(entry) for entry in list(frappe.local.message_log)[before:]),
            "the reviewer is told through msgprint as well",
        )
        self.assertEqual(
            frappe.db.count("Error Log", {"method": ["like", "Information request mail failed%"]}), errors + 1
        )
        self.assertEqual(len(self._notes(name)), 1, "the request is still recorded")
        self.assertEqual(self._threads(SUBMISSION, name), [], "no phantom Sent communication")
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")

    def test_a_basic_seat_on_the_same_chapter_may_not_ask(self):
        """Asking is a manage action (Admin seat). A Basic seat clears the security-tier decorator, so the
        application check is the only guard."""
        basic = self.create_test_board_member(self.chapter.name, permissions_level="Basic", first_name="Basic")
        name = self._stage_and_confirm()

        with self.assertRaisesRegex(frappe.PermissionError, "permission to manage this application"):
            self._ask_as(name, user=basic.user)

        self.assertEqual(self._threads(SUBMISSION, name), [], "no mail")
        self.assertEqual(self._notes(name), [], "no record")
        self.assertEqual(frappe.db.get_value(SUBMISSION, name, "status"), "Pending Review")

    def test_no_outgoing_email_account_is_reported_logged_and_keeps_the_request(self):
        """The likely real failure: `_make` throws OutgoingEmailError (and adds a Frappe message) after
        inserting the Communication. The account lookup is the only thing stubbed, to None."""
        from frappe.core.doctype.communication.communication import Communication

        name = self._stage_and_confirm()
        self.expectErrorLog("Information request mail failed")
        errors = frappe.db.count("Error Log", {"method": ["like", "Information request mail failed%"]})

        with self.as_user(self.admin_user.email):
            # Mock justified: External Service - the site's outgoing Email Account is the input under test
            with patch.object(Communication, "get_outgoing_email_account", return_value=None):
                result = request_more_info(name, "Please send a copy of your ID")

        self.assertTrue(result["success"])
        self.assertFalse(result["mail_sent"])
        self.assertIn("could not be sent", result["message"])
        self.assertEqual(
            frappe.db.count("Error Log", {"method": ["like", "Information request mail failed%"]}), errors + 1
        )
        self.assertIn(
            "missing email account",
            frappe.get_all(
                "Error Log",
                {"method": ["like", "Information request mail failed%"]},
                "error",
                order_by="creation desc",
                limit=1,
            )[0].error,
        )
        self.assertEqual(len(self._notes(name)), 1, "the request is still recorded")
        self.assertEqual(self._threads(SUBMISSION, name), [], "no phantom Sent communication")

    def _ask_as_board_probe(self, name):
        """(type, message, message_log delta, Error Log delta, query count) of request_more_info as the board user."""
        from verenigingen.tests.utils.query_counter import count_queries

        errors = frappe.db.count("Error Log")
        frappe.clear_messages()
        before = len(frappe.local.message_log)
        kind = message = None
        with self.as_user(self.board.user):
            # Mock justified: Infrastructure - the RQ push. The security event of a refusal is a job a worker
            # runs outside the request; inline under test its rows would count toward the query total.
            with patch("frappe.enqueue"), count_queries() as counter:
                try:
                    request_more_info(name, "Anything")
                except Exception as error:
                    kind, message = type(error), str(error)
        log = _message_log_without_exc_id(list(frappe.local.message_log)[before:])
        queries = len([q for q in counter.queries if "Error Log" not in q])
        return kind, message, log, frappe.db.count("Error Log") - errors, queries

    def test_foreign_and_unknown_application_refused_identically(self):
        self.email = self._fresh_applicant_email()
        foreign = self._stage_and_confirm(selected_chapter=self.other_chapter.name)
        unknown = f"nonexistent-{frappe.generate_hash(length=8)}"

        self._ask_as_board_probe(unknown)  # warm the caches: the first call of a process reads cold
        foreign_result = self._ask_as_board_probe(foreign)
        unknown_result = self._ask_as_board_probe(unknown)

        self.assertEqual(foreign_result[0], frappe.PermissionError, foreign_result)
        self.assertIn("permission to manage this application", foreign_result[1])
        self.assertEqual(foreign_result, unknown_result)
        self.assertEqual(self._threads(SUBMISSION, foreign), [])
        self.assertEqual(self._notes(foreign), [])

    def test_board_member_asks_about_own_chapter_application(self):
        name = self._stage_and_confirm()

        result = self._ask_as(name, user=self.board.user)

        self.assertTrue(result["mail_sent"], result)
        self.assertEqual(self._notes(name)[0].owner, self.board.user)

    def _age_past_the_purge(self, name):
        """Probe shortcut, stated: `modified` is backdated with db.set_value(update_modified=False), which
        stands in for 31 days passing; nothing else can age a row. The job is called directly: its daily registration is
        pinned in test_short_application_cleanup, and frappe.get_hooks answers differently after some earlier tests
        in this module's process."""
        frappe.db.set_value(SUBMISSION, name, "modified", add_days(now_datetime(), -31), update_modified=False)
        expire_and_purge_applications()

    def test_purging_a_rejected_application_removes_what_the_information_request_attached(self):
        """A real request_more_info leaves a timeline Comment and a Communication (the applicant's email and the
        request text) on the application. Retention must remove them with it, not strand them on a dangling name."""
        name = self._stage_and_confirm()
        self.assertTrue(self._ask_as(name)["success"])
        attached = rows_referencing(name)
        self.assertIn("Comment.reference_name", attached)  # not vacuous: the real flow wrote them
        self.assertIn("Communication.reference_name", attached)
        self.assertTrue(self._reject_as(name)["success"])

        self._age_past_the_purge(name)

        self.assertFalse(frappe.db.exists(SUBMISSION, name))
        self.assertEqual(rows_referencing(name), {})

    def _rejected_application_with_a_request(self):
        name = self._stage_and_confirm()
        self.assertTrue(self._ask_as(name)["success"])
        self.assertTrue(self._reject_as(name)["success"])
        communication = frappe.get_all(
            "Communication", {"reference_doctype": SUBMISSION, "reference_name": name}, pluck="name"
        )[0]
        return name, communication

    def _raw_row(self, doctype, **values):
        """Probe shortcut, stated: a row inserted without validation or hooks, standing in for what a real flow
        would write. The claim made with it is "the purge removes / keeps this KIND", not "this flow writes it"."""
        if doctype == "Error Log":
            self.expectErrorLog("probe")  # the row is the fixture, not a failure
        doc = frappe.get_doc({"doctype": doctype, **values})
        doc.name = frappe.generate_hash(length=10)
        doc.db_insert()
        self.track_doc(doctype, doc.name)
        return doc.name

    def _file_on_disk(self, **attached):
        file = frappe.get_doc(
            {"doctype": "File", "file_name": f"{frappe.generate_hash(length=6)}.txt", "content": "passport",
             "is_private": 1, **attached}
        ).insert()
        return file.name, frappe.get_site_path(file.file_url.lstrip("/"))

    def test_purging_sweeps_every_kind_of_dependent(self):
        """Probe shortcut, stated: the dependents a real flow does not write today are inserted by hand (File, ToDo,
        Email Queue, Version, Activity Log, DocShare, Document Follow, Notification Log, View Log, Email Unsubscribe,
        a Communication timeline link), so the claim is that the sweep removes each KIND. rows_referencing asks
        information_schema, so a kind missing from this list still fails the final assertion. Error Log is the
        one reference that is KEPT: it is operator evidence with its own retention."""
        name, communication = self._rejected_application_with_a_request()
        self._raw_row("Communication Link", parent=communication, parenttype="Communication",
                      parentfield="timeline_links", link_doctype=SUBMISSION, link_name=name)
        self._file_on_disk(attached_to_doctype=SUBMISSION, attached_to_name=name)
        self._raw_row("ToDo", description="call the applicant", reference_type=SUBMISSION, reference_name=name)
        self._raw_row("Activity Log", subject="probe", reference_doctype=SUBMISSION, reference_name=name)
        self._raw_row("Version", ref_doctype=SUBMISSION, docname=name, data="{}")
        self._raw_row("DocShare", user="Administrator", share_doctype=SUBMISSION, share_name=name, read=1)
        self._raw_row("Document Follow", ref_doctype=SUBMISSION, ref_docname=name, user="Administrator")
        self._raw_row("Notification Log", subject="probe", document_type=SUBMISSION, document_name=name,
                      for_user="Administrator")
        self._raw_row("View Log", reference_doctype=SUBMISSION, reference_name=name, viewed_by="Administrator")
        self._raw_row("Email Unsubscribe", email="x@example.org", reference_doctype=SUBMISSION,
                      reference_name=name, global_unsubscribe=0)
        self._raw_row("Error Log", method="probe", error="probe", reference_doctype=SUBMISSION, reference_name=name)
        queue = self._raw_row("Email Queue", sender="a@example.org", message="x", reference_doctype=SUBMISSION,
                              reference_name=name)
        self._raw_row("Email Queue Recipient", parent=queue, parenttype="Email Queue", parentfield="recipients",
                      recipient="b@example.org")
        attached = rows_referencing(name)
        for kind in ("File.attached_to_name", "ToDo.reference_name", "Email Queue.reference_name", "Version.docname",
                     "Activity Log.reference_name", "Communication Link.link_name", "Communication.reference_name",
                     "Comment.reference_name", "DocShare.share_name", "Document Follow.ref_docname",
                     "Notification Log.document_name", "View Log.reference_name", "Email Unsubscribe.reference_name"):
            self.assertIn(kind, attached)  # not vacuous: each kind is really there to be removed

        self._age_past_the_purge(name)

        self.assertEqual(rows_referencing(name), {"Error Log.reference_name": 1})
        self.assertFalse(frappe.db.exists("Email Queue Recipient", {"parent": queue}))
        self.assertFalse(frappe.db.exists("Deleted Document", {"deleted_doctype": SUBMISSION, "deleted_name": name}))

    def test_purging_removes_files_attached_to_the_communications_rows_and_disk(self):
        """A reply's attachment sits on the Communication, not on the application. Probe shortcut, stated: the File is
        attached by hand (no inbound mail is processed here). The disk file goes only after commit, so a rollback
        cannot leave a row pointing at a deleted file; frappe.db.after_commit.run() stands in for the commit."""
        name, communication = self._rejected_application_with_a_request()
        file_name, path = self._file_on_disk(attached_to_doctype="Communication", attached_to_name=communication)
        self.assertTrue(os.path.exists(path))

        self._age_past_the_purge(name)

        self.assertFalse(frappe.db.exists("File", file_name))
        self.assertFalse(frappe.db.exists("Communication", communication))
        self.assertTrue(os.path.exists(path), "the disk file went before the commit")
        frappe.db.after_commit.run()
        self.assertFalse(os.path.exists(path))

    def test_purging_does_not_remove_a_disk_file_another_file_row_still_uses(self):
        """Control with a real row: a File of a kept application shares the content (same file_url), so the disk
        file stays when only the purged application's row goes."""
        name, _communication = self._rejected_application_with_a_request()
        file_name, path = self._file_on_disk(attached_to_doctype=SUBMISSION, attached_to_name=name)
        kept = frappe.get_doc("File", file_name)
        twin = frappe.copy_doc(kept)
        twin.attached_to_name = self._stage_and_confirm()  # a Pending Review application: kept
        twin.insert()

        self._age_past_the_purge(name)
        frappe.db.after_commit.run()

        self.assertFalse(frappe.db.exists("File", file_name))
        self.assertTrue(frappe.db.exists("File", twin.name))
        self.assertTrue(os.path.exists(path))

    def test_purging_never_deletes_a_private_file_through_an_external_url_basename(self):
        """Frappe's delete_file keeps only the BASENAME of a url and maps anything not under /files/ to
        private/files/<basename>. A File attached to the application with an external url must therefore never
        reach it: it would remove an unrelated private file of the same name. Control: a local attachment of the
        same application is still removed from disk. Probe shortcuts, stated: the Files are attached by hand
        (no real flow attaches an external url today) and frappe.db.after_commit.run() stands in for the commit."""
        name, _communication = self._rejected_application_with_a_request()
        basename = f"report_{frappe.generate_hash(length=8)}.txt"  # .pdf would make File parse the content as a PDF
        unrelated = frappe.get_doc(
            {"doctype": "File", "file_name": basename, "content": "unrelated", "is_private": 1}
        ).insert()
        unrelated_path = frappe.get_site_path(unrelated.file_url.lstrip("/"))
        self.assertTrue(unrelated_path.endswith(f"private/files/{basename}"), unrelated_path)
        external = frappe.get_doc(
            {"doctype": "File", "file_url": f"https://files.example.org/docs/{basename}",
             "thumbnail_url": f"https://files.example.org/thumbs/{basename}",
             "attached_to_doctype": SUBMISSION, "attached_to_name": name}
        ).insert()
        local_name, local_path = self._file_on_disk(attached_to_doctype=SUBMISSION, attached_to_name=name)
        self.assertTrue(os.path.exists(unrelated_path) and os.path.exists(local_path))

        self._age_past_the_purge(name)
        frappe.db.after_commit.run()

        self.assertFalse(frappe.db.exists("File", external.name), "the purge removed the external-url row")
        self.assertFalse(frappe.db.exists("File", local_name))
        self.assertFalse(os.path.exists(local_path), "control: a local attachment is removed from disk")
        self.assertTrue(os.path.exists(unrelated_path), "an unrelated private file was deleted by basename")

    def test_purging_keeps_a_global_unsubscribe_and_error_log_that_name_the_application(self):
        name, _communication = self._rejected_application_with_a_request()
        email = f"optout.{frappe.generate_hash(length=6)}@example.org"
        local = self._raw_row("Email Unsubscribe", email=email, reference_doctype=SUBMISSION,
                              reference_name=name, global_unsubscribe=0)
        opt_out = self._raw_row("Email Unsubscribe", email=email, reference_doctype=SUBMISSION,
                                reference_name=name, global_unsubscribe=1)
        error = self._raw_row("Error Log", method="probe", error="probe", reference_doctype=SUBMISSION,
                              reference_name=name)

        self._age_past_the_purge(name)

        self.assertFalse(frappe.db.exists("Email Unsubscribe", local))
        self.assertTrue(frappe.db.exists("Email Unsubscribe", opt_out), "a global opt-out was re-subscribed")
        self.assertTrue(frappe.db.exists("Error Log", error), "operator evidence was deleted")

    def test_purging_clears_an_activity_log_timeline_link_instead_of_deleting_the_row(self):
        name, _communication = self._rejected_application_with_a_request()
        own = self._raw_row("Activity Log", subject="about the application", reference_doctype=SUBMISSION,
                            reference_name=name)
        other = self._raw_row("Activity Log", subject="about a member", reference_doctype="Member",
                              reference_name="some-member", timeline_doctype=SUBMISSION, timeline_name=name)

        self._age_past_the_purge(name)

        self.assertFalse(frappe.db.exists("Activity Log", own))
        row = frappe.db.get_value("Activity Log", other, ["reference_name", "timeline_doctype", "timeline_name"], as_dict=True)
        self.assertEqual(row.reference_name, "some-member")  # the other document's log row survives
        self.assertFalse(row.timeline_doctype or row.timeline_name)

    def test_purging_touches_only_rows_of_this_doctype_with_the_same_name(self):
        """Decoys with a real row: for every table the sweep deletes from, a row of ANOTHER doctype that happens to
        carry the application's name. A sweep that matches on the name alone deletes them. Hand-inserted (probe
        shortcut): the claim is the doctype half of each filter."""
        name, communication = self._rejected_application_with_a_request()
        decoys = {
            ("Comment", "reference_doctype", "reference_name"): {"comment_type": "Info", "content": "decoy"},
            ("Version", "ref_doctype", "docname"): {"data": "{}"},
            ("ToDo", "reference_type", "reference_name"): {"description": "decoy"},
            ("DocShare", "share_doctype", "share_name"): {"user": "Administrator", "read": 1},
            ("Document Follow", "ref_doctype", "ref_docname"): {"user": "Administrator"},
            ("Notification Log", "document_type", "document_name"): {"subject": "decoy", "for_user": "Administrator"},
            ("View Log", "reference_doctype", "reference_name"): {"viewed_by": "Administrator"},
            ("Activity Log", "reference_doctype", "reference_name"): {"subject": "decoy"},
            ("Email Unsubscribe", "reference_doctype", "reference_name"): {"email": "d@example.org", "global_unsubscribe": 0},
            ("Communication", "reference_doctype", "reference_name"): {"subject": "decoy", "communication_type": "Communication"},
            ("Email Queue", "reference_doctype", "reference_name"): {"sender": "a@example.org", "message": "x"},
        }
        rows = {
            (doctype, doctype_field): self._raw_row(doctype, **{doctype_field: "Member", name_field: name}, **extra)
            for (doctype, doctype_field, name_field), extra in decoys.items()
        }
        decoy_communication = rows[("Communication", "reference_doctype")]
        rows[("Communication Link", "link_doctype")] = self._raw_row(  # parented by the decoy, not by the purged mail
            "Communication Link", parent=decoy_communication, parenttype="Communication",
            parentfield="timeline_links", link_doctype="Member", link_name=name,
        )
        file_name, _path = self._file_on_disk(attached_to_doctype="Member", attached_to_name=name)

        self._age_past_the_purge(name)

        for (doctype, doctype_field), row in rows.items():
            self.assertTrue(frappe.db.exists(doctype, row), f"a {doctype} row of another doctype was deleted")
        self.assertTrue(frappe.db.exists("File", file_name), "a File of another doctype was deleted")
        self.assertFalse(frappe.db.exists(SUBMISSION, name))

    def test_purge_keeps_everything_attached_to_an_approved_application(self):
        """Control with a real row: the Approved twin, with its own request Comment and Communication, is kept whole."""
        name = self._stage_and_confirm()
        self.assertTrue(self._ask_as(name)["success"])
        self.assertTrue(self._approve_as(name)["success"])
        before = rows_referencing(name)
        self.assertIn("Comment.reference_name", before)
        self.assertIn("Communication.reference_name", before)

        self._age_past_the_purge(name)

        self.assertTrue(frappe.db.exists(SUBMISSION, name))
        self.assertEqual(rows_referencing(name), before)


def _norm(value):
    """Compare Member values across the formats a save rewrites (IBAN groups, dates as str)."""
    if value in (None, ""):
        return None
    if isinstance(value, str):
        return value.replace(" ", "")
    return str(value) if not isinstance(value, (int, float)) else value


# Fields the approval changes on its own, whatever the application carries. Measured from a real run; a
# new unexplained change fails test_preview_matches_write. Grouped by why they are not preview rows.
_APPROVAL_OWN_WRITES = {
    # audit columns
    "modified",
    "modified_by",
    # lifecycle: Quit -> Active and the application stamp
    "status",
    "application_status",
    "application_date",
    "application_id",
    "membership_status",
    "member_since",
    "member_end_date",
    # derived from a previewed name, or the Address the approval re-creates (same text unless "address" is a row)
    "full_name",
    "primary_address",
    "address_fingerprint",
    "normalized_address_line",
    "normalized_city",
    "address_last_updated",
    # the chapter note the approval appends
    "notes",
    # the approval core: membership, schedule, billing, review stamp
    "current_membership_type",
    "current_membership_plan",
    "current_dues_schedule",
    "dues_rate",
    "next_invoice_date",
    "reviewed_by",
    "review_date",
    # stamped with the approver and the day (the preview omits them: it would only name the previewer)
    "fee_override_by",
    "fee_override_date",
}
