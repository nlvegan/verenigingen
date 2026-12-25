# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""A missing dues schedule is made again for the amount agreed with the member (#4903).

The daily job took the standard amount of the membership type and overwrote ``Member.dues_rate``: a
member who paid 31 was invoiced for 15 from then on. Every route that makes a missing schedule is
driven here through its real entry point. The mail service is replaced by a recorder, because its
transport is outside this app; one test renders the real template.

``frappe.db.commit`` is a no-op while a route runs, so the test transaction can be rolled back. The job
also handles other members of the site: every assertion looks at the member the test made.
"""

import json
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import add_days, flt, get_url_to_form, today

from verenigingen.services.billing import dues_schedule_auto_creator as creator
from verenigingen.services.billing.dues_schedule_creation_service import DuesScheduleCreationService
from verenigingen.services.billing.dues_schedule_health_manager import DuesScheduleHealthManager
from verenigingen.services.billing.dues_schedule_lifecycle_service import get_dues_schedule_lifecycle_service
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.operation_result import OperationResult
from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule_hooks import (
    delete_dues_schedule_with_backlink_cleanup,
)

SCHEDULE = "Membership Dues Schedule"
STANDARD = 15.0
MINIMUM = 5.0
MAIL_SERVICE = "verenigingen.services.communication.email_service.get_email_service"
RECIPIENTS = "verenigingen.services.billing.dues_schedule_auto_creator.resolve_admin_recipients"


class _AgreedAmount4903(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.type = self._type_4903("Monthly")

    # ---------------------------------------------------------------- fixtures

    def _type_4903(self, frequency, standard=STANDARD, minimum=MINIMUM, name="Agreed 4903"):
        membership_type = self.create_test_membership_type(name, amount=standard, minimum_amount=minimum)
        template = frappe.get_doc(SCHEDULE, self._template_4903(membership_type.name))
        template.billing_frequency = frequency
        template.save()
        self.assertEqual(flt(template.suggested_amount), standard, "fixture: the standard amount")
        self.assertEqual(flt(template.minimum_amount), minimum, "fixture: the minimum amount")
        return membership_type

    @staticmethod
    def _template_4903(type_name):
        return frappe.db.get_value("Membership Type", type_name, "dues_schedule_template")

    def _member_4903(self, membership_type=None):
        """An Active member with a submitted membership and the schedule its submit made."""
        member = self.create_test_member(
            first_name="Agreed", last_name=f"M{frappe.generate_hash(length=6)}", birth_date="1980-02-02"
        )
        self.create_test_membership(
            member_name=member.name, membership_type_name=(membership_type or self.type).name
        )
        self.assertEqual(len(self._live_4903(member.name)), 1, "fixture: the submit makes one schedule")
        return member.name

    def _raise_minimum_4903(self, membership_type, minimum):
        """Later the association raises its minimum: the amounts agreed before are below it."""
        doc = frappe.get_doc("Membership Type", membership_type.name)
        doc.minimum_amount = minimum
        doc.save()
        frappe.get_doc(SCHEDULE, self._template_4903(doc.name)).save()

    @staticmethod
    def _delete_schedule_4903(member):
        for name in frappe.get_all(SCHEDULE, filters={"member": member}, pluck="name"):
            delete_dues_schedule_with_backlink_cleanup(name, member)

    def _forget_schedules_4903(self, member):
        """No schedule and no fee history: nothing tells how often an amount is due."""
        doc = frappe.get_doc("Member", member)
        doc.set("fee_change_history", [])
        doc.save()
        self._delete_schedule_4903(member)

    def _agree_4903(self, member, amount, **values):
        """Staff change the schedule of the member; the app copies the amount to the Member itself."""
        schedule = frappe.get_doc(SCHEDULE, self._live_4903(member)[0].name)
        schedule.dues_rate = amount
        schedule.update(values)
        schedule.save()
        self.assertEqual(self._member_rate_4903(member), flt(amount), "fixture: Member.dues_rate follows")
        return schedule.name

    def _cancel_4903(self, member):
        name = self._live_4903(member)[0].name
        get_dues_schedule_lifecycle_service().cancel_schedule(frappe.get_doc(SCHEDULE, name), "staff 4903")
        self.assertFalse(self._live_4903(member), "fixture: no live schedule")
        self.assertEqual(
            frappe.db.get_value("Membership", {"member": member, "docstatus": 1}, "status"), "Active"
        )
        return name

    def _member_without_schedule_4903(self, amount, membership_type=None, **values):
        member = self._member_4903(membership_type)
        self._agree_4903(member, amount, **values)
        self._cancel_4903(member)
        return member

    def _agreed_on_zero_4903(self):
        """An amount of 0 is only possible for a type without a minimum."""
        return self._member_without_schedule_4903(0, self._type_4903("Monthly", minimum=0))

    def _live_4903(self, member):
        return frappe.get_all(
            SCHEDULE,
            filters={"member": member, "is_template": 0, "status": ["!=", "Cancelled"]},
            fields=["name", "dues_rate", "billing_frequency", "next_invoice_date", "membership_type"],
        )

    @staticmethod
    def _member_rate_4903(member):
        return flt(frappe.db.get_value("Member", member, "dues_rate"))

    # ------------------------------------------------------------------ routes

    def _run_4903(self, function, *args, **kwargs):
        with patch.object(frappe.db, "commit"):
            return function(*args, **kwargs)

    def _job_4903(self, send_emails=False):
        return self._run_4903(
            creator.auto_create_missing_dues_schedules_enhanced, preview_mode=False, send_emails=send_emails
        )

    def assert_schedule_4903(self, member, amount, frequency="Monthly"):
        live = self._live_4903(member)
        self.assertEqual(len(live), 1, live)
        self.assertEqual((flt(live[0].dues_rate), live[0].billing_frequency), (flt(amount), frequency))
        self.assertEqual(
            self._member_rate_4903(member), flt(amount), "Member.dues_rate keeps the agreed amount"
        )

    def assert_refused_4903(self, member, result, *words):
        """No schedule, the Member unchanged, and one line that names the member and says why."""
        self.assertFalse(self._live_4903(member), "no schedule may be made")
        rows = [row for row in result["not_created"] if row["member"] == member]
        self.assertEqual(len(rows), 1, result)
        for word in words:
            self.assertIn(word, rows[0]["reason"])
        self.assertFalse([e for e in result["errors"] if member in e], "a question for staff is not an error")
        self.assertFalse([row for row in result["created_schedules"] if row["member"] == member])
        return rows[0]["reason"]


class TestDailyJobAgreedAmount4903(_AgreedAmount4903):
    def test_the_job_keeps_an_amount_above_the_standard(self):
        member = self._member_without_schedule_4903(31)
        result = self._job_4903()
        self.assert_schedule_4903(member, 31)
        self.assertEqual(
            [flt(r["dues_rate"]) for r in result["created_schedules"] if r["member"] == member], [31]
        )

    def test_the_job_keeps_an_amount_below_the_standard(self):
        member = self._member_without_schedule_4903(8)
        self._job_4903()
        self.assert_schedule_4903(member, 8)

    def test_the_minimum_itself_is_an_agreed_amount(self):
        member = self._member_without_schedule_4903(MINIMUM)
        self._job_4903()
        self.assert_schedule_4903(member, MINIMUM)

    def test_a_member_who_never_had_an_amount_gets_the_standard_one(self):
        """Also in the frequency of the template: the amount belongs to it."""
        yearly = self._type_4903("Annual", standard=120)
        member = self._never_agreed_4903(yearly)
        self._job_4903()
        self.assert_schedule_4903(member, 120, "Annual")

    def _never_agreed_4903(self, membership_type):
        member = self._member_4903(membership_type)
        self._forget_schedules_4903(member)
        frappe.db.set_value("Member", member, {"dues_rate": 0, "application_custom_fee": 0})
        return member

    def test_the_last_schedule_counts_when_the_member_has_no_amount(self):
        member = self._member_without_schedule_4903(31)
        frappe.db.set_value("Member", member, "dues_rate", 0)
        self._job_4903()
        self.assert_schedule_4903(member, 31)

    def test_the_last_of_two_cancelled_schedules_counts(self):
        member = self._member_without_schedule_4903(31)
        self._job_4903()
        self._agree_4903(member, 27)
        self._cancel_4903(member)
        self._age_all_but_the_last_4903(member)
        self._job_4903()
        self.assert_schedule_4903(member, 27)

    def _age_all_but_the_last_4903(self, member):
        for name in frappe.get_all(
            SCHEDULE, filters={"member": member, "dues_rate": 31}, pluck="name"
        ):
            old = add_days(today(), -40)
            frappe.db.set_value(SCHEDULE, name, {"modified": old, "creation": old}, update_modified=False)

    def test_an_agreed_amount_without_any_schedule_left(self):
        """The schedule was deleted; the fee history still says what the amount was billed on."""
        member = self._member_4903()
        self._agree_4903(member, 31)
        self._delete_schedule_4903(member)
        self.assertIn(31, [flt(r.new_dues_rate) for r in frappe.get_doc("Member", member).fee_change_history])
        self._job_4903()
        self.assert_schedule_4903(member, 31)

    def test_the_amount_of_the_application_counts(self):
        """Approved, but the schedule was never made: the applicant chose it for the standard template."""
        member = self._never_agreed_4903(self.type)
        frappe.db.set_value("Member", member, {"dues_rate": 22, "application_custom_fee": 22})
        self._job_4903()
        self.assert_schedule_4903(member, 22)

    def test_an_imported_amount_that_was_not_used_yet_counts(self):
        member = self._never_agreed_4903(self.type)
        frappe.db.set_value("Member", member, "csv_import_custom_fee", 23)
        self._job_4903()
        self.assert_schedule_4903(member, 23)

    def test_an_amendment_that_is_not_applied_does_not_count(self):
        for status, amount in (("Pending Approval", 41), ("Approved", 42)):
            member = self._member_without_schedule_4903(31)
            amendment = frappe.get_doc(
                {
                    "doctype": "Contribution Amendment Request",
                    "member": member,
                    "membership": frappe.db.get_value("Membership", {"member": member, "docstatus": 1}),
                    "amendment_type": "Fee Change",
                    "requested_amount": amount,
                    "effective_date": add_days(today(), 30),
                    "reason": "test 4903",
                }
            ).insert()
            frappe.db.set_value("Contribution Amendment Request", amendment.name, "status", status)
            self._job_4903()
            self.assert_schedule_4903(member, 31)


class TestAgreedAmountThatNeedsStaff4903(_AgreedAmount4903):
    def test_zero(self):
        member = self._agreed_on_zero_4903()
        self.assert_refused_4903(member, self._job_4903(), "0")
        self.assertEqual(self._member_rate_4903(member), 0)

    def test_below_the_minimum(self):
        member = self._member_without_schedule_4903(8)
        self._raise_minimum_4903(self.type, 10)
        self.assert_refused_4903(member, self._job_4903(), "8.00", "10.00", "minimum")
        self.assertEqual(self._member_rate_4903(member), 8)

    def test_a_yearly_amount_is_not_billed_every_month(self):
        member = self._member_without_schedule_4903(120, billing_frequency="Annual")
        self.assert_refused_4903(member, self._job_4903(), "120.00", "Annual", "Monthly")
        self.assertEqual(self._member_rate_4903(member), 120)

    def test_a_monthly_amount_is_not_billed_every_year(self):
        yearly = self._type_4903("Annual", standard=120)
        member = self._member_without_schedule_4903(31, yearly, billing_frequency="Monthly")
        self.assert_refused_4903(member, self._job_4903(), "31.00", "Annual", "Monthly")
        self.assertEqual(self._member_rate_4903(member), 31)

    def test_the_standard_amount_of_another_frequency(self):
        """The number is the same, but 15 a year is not 15 a month."""
        member = self._member_without_schedule_4903(STANDARD, billing_frequency="Annual")
        self.assert_refused_4903(member, self._job_4903(), "Annual", "Monthly")

    def test_the_member_and_the_last_schedule_contradict_each_other(self):
        member = self._member_without_schedule_4903(31)
        frappe.db.set_value("Member", member, "dues_rate", 25)
        self.assert_refused_4903(member, self._job_4903(), "25.00", "31.00")
        self.assertEqual(self._member_rate_4903(member), 25)

    def test_an_amount_of_which_nobody_knows_the_frequency(self):
        member = self._member_4903()
        self._forget_schedules_4903(member)
        frappe.db.set_value("Member", member, "dues_rate", 31)
        self.assert_refused_4903(member, self._job_4903(), "31.00")
        self.assertEqual(self._member_rate_4903(member), 31)

    def test_another_member_still_gets_a_schedule(self):
        refused = self._agreed_on_zero_4903()
        fine = self._member_without_schedule_4903(31)
        self.assert_refused_4903(refused, self._job_4903())
        self.assert_schedule_4903(fine, 31)


class TestOtherRoutesAgreedAmount4903(_AgreedAmount4903):
    def test_the_preview_shows_what_the_job_does(self):
        fine = self._member_without_schedule_4903(31)
        refused = self._member_without_schedule_4903(120, billing_frequency="Annual")
        result = creator.auto_create_missing_dues_schedules_enhanced(preview_mode=True, send_emails=False)
        rows = {r["member"]: r for r in result["created_schedules"]}
        self.assertEqual((flt(rows[fine]["dues_rate"]), rows[fine]["billing_frequency"]), (31, "Monthly"))
        self.assert_refused_4903(refused, result, "120.00")
        self.assertFalse(self._live_4903(fine), "a preview makes nothing")

    def test_the_preview_shows_the_frequency_of_the_template(self):
        yearly = self._type_4903("Annual", standard=120)
        member = self._member_without_schedule_4903(140, yearly)
        result = creator.auto_create_missing_dues_schedules_enhanced(preview_mode=True, send_emails=False)
        row = next(r for r in result["created_schedules"] if r["member"] == member)
        self.assertEqual((flt(row["dues_rate"]), row["billing_frequency"]), (140, "Annual"))

    def test_the_admin_page_lists_the_agreed_amount(self):
        fine = self._member_without_schedule_4903(31)
        refused = self._agreed_on_zero_4903()
        rows = {r.member_name: r for r in creator.preview_missing_dues_schedules()}
        self.assertEqual(flt(rows[fine].dues_rate), 31)
        self.assertFalse(rows[fine].not_created_reason)
        self.assertIsNone(rows[refused].dues_rate)
        self.assertTrue(rows[refused].not_created_reason)

    def test_the_preview_amount_of_one_member(self):
        fine = self._member_without_schedule_4903(31)
        refused = self._member_without_schedule_4903(120, billing_frequency="Annual")
        self.assertEqual(flt(creator._get_validated_dues_rate(frappe._dict(member_name=fine))), 31)
        self.assertEqual(creator._get_validated_dues_rate(frappe._dict(member_name=refused)), 0)

    def test_the_manual_run_for_selected_members(self):
        fine = self._member_without_schedule_4903(31)
        refused = self._agreed_on_zero_4903()
        result = self._run_4903(creator.create_dues_schedules_for_members, json.dumps([fine, refused]))
        self.assert_schedule_4903(fine, 31)
        self.assert_refused_4903(refused, result)
        self.assertEqual((result["created_count"], result["error_count"]), (1, 0))

    def test_the_manual_run_bills_a_yearly_amount_every_year(self):
        """It always made a Monthly schedule: 120 a year became 120 a month."""
        yearly = self._type_4903("Annual", standard=120)
        member = self._member_without_schedule_4903(140, yearly)
        self._run_4903(creator.create_dues_schedules_for_members, json.dumps([member]))
        self.assert_schedule_4903(member, 140, "Annual")
        self.assertEqual(
            self._live_4903(member)[0].next_invoice_date,
            frappe.utils.getdate(creator._calculate_next_invoice_date("Annual")),
        )

    def _button_4903(self, member):
        from verenigingen.verenigingen.report.members_without_dues_schedule import (
            members_without_dues_schedule as report,
        )

        return report._create_membership_and_schedule(
            member, frappe.get_doc("Member", member), report._membership_type_dues_info(self.type.name)
        )

    def _report_type_4903(self):
        """This report reads the frequency from the type itself, not from its template."""
        frappe.db.set_value("Membership Type", self.type.name, "billing_period", "Monthly")
        frappe.clear_document_cache("Membership Type", self.type.name)

    def test_the_button_of_the_report_keeps_the_amount(self):
        self._report_type_4903()
        member = self._member_without_schedule_4903(31)
        self.assertTrue(self._button_4903(member)["success"])
        self.assert_schedule_4903(member, 31)

    def test_the_button_of_the_report_says_why_it_makes_nothing(self):
        self._report_type_4903()
        member = self._member_without_schedule_4903(120, billing_frequency="Annual")
        result = self._button_4903(member)
        self.assertFalse(result["success"])
        self.assertIn("Annual", result["message"])
        self.assertFalse(self._live_4903(member))
        self.assertEqual(self._member_rate_4903(member), 120)

    def test_the_button_reports_the_schedule_that_its_new_membership_made(self):
        """The submit made the schedule already, in the frequency of the template: that is a success."""
        self._report_type_4903()  # the type says Monthly
        template = frappe.get_doc(SCHEDULE, self._template_4903(self.type.name))
        template.billing_frequency = "Annual"
        template.save()
        member = self._member_without_schedule_4903(31)
        frappe.db.set_value("Membership", {"member": member}, "status", "Expired")
        result = self._button_4903(member)
        self.assertTrue(result["success"], result)
        self.assert_schedule_4903(member, 31, "Annual")

    def test_the_health_repair_uses_the_same_rule(self):
        yearly = self._type_4903("Annual", standard=120)
        fine = self._member_without_schedule_4903(140, yearly)
        refused = self._member_without_schedule_4903(31, yearly, billing_frequency="Monthly")
        manager = DuesScheduleHealthManager()
        self.assertTrue(manager.reconstruct_dues_schedule(fine), manager.results["errors"])
        self.assert_schedule_4903(fine, 140, "Annual")
        self.assertIsNone(manager.reconstruct_dues_schedule(refused))
        self.assertTrue([e for e in manager.results["errors"] if refused in e and "Annual" in e])
        self.assertEqual(self._member_rate_4903(refused), 31)

    def _retry_4903(self, member, membership_type):
        membership = frappe.db.get_value("Membership", {"member": member, "docstatus": 1})
        with patch(MAIL_SERVICE, return_value=MagicMock()), patch(
            "verenigingen.utils.notification_helpers.notify_administrators"
        ) as alert:
            result = DuesScheduleCreationService().create_schedule_with_retry(
                member, membership, membership_type.name
            )
        return result, alert

    def test_the_retry_keeps_the_amount(self):
        member = self._member_without_schedule_4903(31)
        result, _alert = self._retry_4903(member, self.type)
        self.assertTrue(result.success, result.error_message)
        self.assert_schedule_4903(member, 31)

    def test_the_retry_does_not_bill_a_monthly_amount_every_year(self):
        yearly = self._type_4903("Annual", standard=20)
        member = self._member_without_schedule_4903(31, yearly, billing_frequency="Monthly")
        result, alert = self._retry_4903(member, yearly)
        self.assertFalse(result.success)
        self.assertFalse(result.metadata.get("will_retry"), "trying again gives the same answer")
        self.assertIn("Annual", alert.call_args.args[1])
        self.assertFalse(self._live_4903(member))

    def test_the_retry_takes_a_new_choice_of_the_same_number(self):
        """The member applied again and chose 31 for the yearly template: that is a new agreement."""
        yearly = self._type_4903("Annual", standard=20)
        member = self._member_without_schedule_4903(31, yearly, billing_frequency="Monthly")
        frappe.db.set_value(
            "Member",
            member,
            {"application_custom_fee": 31, "application_dues_schedule": self._template_4903(yearly.name)},
        )
        result, _alert = self._retry_4903(member, yearly)
        self.assertTrue(result.success, result.error_message)
        self.assert_schedule_4903(member, 31, "Annual")


class TestStaffAreToldOnce4903(_AgreedAmount4903):
    def setUp(self):
        super().setUp()
        self.mail = MagicMock(name="EmailService")
        self.mail.send_templated_email.return_value = OperationResult.ok({})
        for target, value in ((MAIL_SERVICE, self.mail), (RECIPIENTS, ["treasurer-4903@example.org"])):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _mails_4903(self):
        """The text of every mail since the last call."""
        calls = self.mail.send_templated_email.call_args_list[:]
        self.mail.send_templated_email.reset_mock()
        return [call.kwargs["context"]["action_required"] for call in calls]

    def _daily_4903(self):
        return self._run_4903(creator._auto_create_missing_dues_schedules_impl)

    def test_the_summary_names_the_member_and_the_reason_once(self):
        member = self._member_without_schedule_4903(120, billing_frequency="Annual")
        self._daily_4903()
        mails = self._mails_4903()
        self.assertEqual(len(mails), 1, "one mail, also when nothing was made")
        self.assertEqual(mails[0].count(f'href="{get_url_to_form("Member", member)}"'), 1)
        self.assertIn("120.00", mails[0])

        self._daily_4903()
        self.assertEqual(self._mails_4903(), [], "the next day staff know already")
        self.assertFalse(self._live_4903(member))

    def test_a_summary_that_goes_out_anyway_still_lists_the_member(self):
        waiting = self._agreed_on_zero_4903()
        self._daily_4903()
        self._mails_4903()
        self._member_without_schedule_4903(31)
        self._daily_4903()
        mails = self._mails_4903()
        self.assertEqual(len(mails), 1)
        self.assertIn(waiting, mails[0])

    def test_another_reason_is_told_again(self):
        member = self._agreed_on_zero_4903()
        self._daily_4903()
        self._mails_4903()
        frappe.db.set_value("Member", member, "dues_rate", 25)  # and the last schedule has 0
        self._daily_4903()
        mails = self._mails_4903()
        self.assertEqual(len(mails), 1)
        self.assertIn("25.00", mails[0])

    def test_a_mail_that_was_not_sent_is_tried_again(self):
        self._agreed_on_zero_4903()
        for result in (OperationResult.fail("no mail"), OperationResult.ok({"skipped": True})):
            self.mail.send_templated_email.return_value = result
            self._daily_4903()
            self.assertEqual(len(self._mails_4903()), 1)
        self.mail.send_templated_email.return_value = OperationResult.ok({})
        self._daily_4903()
        self.assertEqual(len(self._mails_4903()), 1)
        self._daily_4903()
        self.assertEqual(self._mails_4903(), [])

    def test_one_mail_for_a_run_with_a_question_and_an_error(self):
        self._agreed_on_zero_4903()
        broken = self._type_4903("Monthly", name="Broken 4903")
        self._member_without_schedule_4903(31, broken)
        frappe.db.set_value("Membership Type", broken.name, "dues_schedule_template", "No such template 4903")
        result = self._daily_4903()
        self.assertEqual((result["created"], result["not_created"], result["errors"]), (0, 1, 1))
        self.assertEqual(len(self._mails_4903()), 1)

    def test_a_mail_that_fails_is_logged_and_tried_again(self):
        self._agreed_on_zero_4903()
        reason = f"mail server 4903 {frappe.generate_hash(length=8)}"
        self.mail.send_templated_email.side_effect = OSError(reason)
        self._daily_4903()
        self._mails_4903()
        self.assertEqual(frappe.db.count("Error Log", {"error": ["like", f"%{reason}%"]}), 1)
        self.mail.send_templated_email.side_effect = None
        self._daily_4903()
        self.assertEqual(len(self._mails_4903()), 1)

    def test_no_mail_when_the_caller_wants_none(self):
        member = self._agreed_on_zero_4903()
        self._job_4903(send_emails=False)
        self.assertEqual(self._mails_4903(), [])
        self._daily_4903()
        self.assertIn(member, self._mails_4903()[0], "a run without mail told nobody")

    def test_a_name_is_text_in_the_mail_and_the_list_is_readable(self):
        cooperative = self._type_4903("Monthly", name="Wit & 'Zwart' 4903")
        member = self._member_without_schedule_4903(8, cooperative)
        self._raise_minimum_4903(cooperative, 10)  # this reason has the name of the type in it
        frappe.db.set_value("Member", member, "full_name", "O'Neil <b>& Zn")
        self._daily_4903()
        context = self.mail.send_templated_email.call_args.kwargs["context"]
        template = frappe.db.get_value("Email Template", "payment_notification", "response_html")
        html = frappe.render_template(template, context)
        self.assertIn(f'<a href="{get_url_to_form("Member", member)}"', html, "links, not source text")
        self.assertNotIn("<b>& Zn", html)
        self.assertIn("&lt;b&gt;", html)
        self._mails_4903()
        self._daily_4903()
        self.assertEqual(self._mails_4903(), [], "special characters do not make it a new message")


class TestCancelledOnPurpose4903(_AgreedAmount4903):
    """What happens now, not a decision: only the amount changed with #4903."""

    def test_the_next_day_the_job_makes_a_new_schedule(self):
        member = self._member_without_schedule_4903(31)
        self._job_4903()
        self.assert_schedule_4903(member, 31)

    def test_a_paused_schedule_is_left_alone(self):
        member = self._member_4903()
        name = self._agree_4903(member, 31)
        get_dues_schedule_lifecycle_service().pause_schedule(frappe.get_doc(SCHEDULE, name), "staff 4903")
        self._job_4903()
        self.assertEqual([row.name for row in self._live_4903(member)], [name])
