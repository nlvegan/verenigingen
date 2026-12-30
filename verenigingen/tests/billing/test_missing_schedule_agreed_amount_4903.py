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
from frappe.utils import add_days, add_months, flt, get_url_to_form, today

from verenigingen.services.billing import dues_schedule_auto_creator as creator
from verenigingen.services.billing.billing_period_calculator import calculate_next_invoice_date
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

    def _custom_type_4903(self):
        """A type that is billed 50 every 3 months, through a Custom frequency."""
        membership_type = self._type_4903("Quarterly", standard=50, name="Custom 4903")
        template = frappe.get_doc(SCHEDULE, self._template_4903(membership_type.name))
        template.update(
            {"billing_frequency": "Custom", "custom_frequency_number": 3, "custom_frequency_unit": "Months"}
        )
        template.save()
        return membership_type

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

    def _history_4903(self, member, *rows):
        """Only a fee history is left: rows of (days ago, amount, frequency), added in this order."""
        self._forget_schedules_4903(member)
        doc = frappe.get_doc("Member", member)
        for days, amount, frequency in rows:
            doc.append(
                "fee_change_history",
                {
                    "change_date": add_days(today(), -days),
                    "new_dues_rate": amount,
                    "billing_frequency": frequency,
                    "change_type": "Schedule Created",
                    "reason": "test 4903",
                    "changed_by": "Administrator",
                },
            )
        doc.save()
        frappe.db.set_value("Member", member, "dues_rate", 0)

    def _other_type_4903(self, amount=STANDARD, standard=50):
        """The last schedule was made for another membership type than the member has now."""
        member = self._member_without_schedule_4903(amount)
        now = self._type_4903("Monthly", standard=standard, name="Other 4903")
        frappe.db.set_value("Membership", {"member": member, "docstatus": 1}, "membership_type", now.name)
        return member, now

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
            fields=[
                "name",
                "dues_rate",
                "billing_frequency",
                "custom_frequency_number",
                "custom_frequency_unit",
                "next_invoice_date",
            ],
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

    def test_the_newest_row_of_the_history_counts(self):
        """By date, not by place; and of two rows of one moment the one that was added last."""
        for rows in (
            [(1, 27, "Monthly"), (30, 31, "Monthly")],
            [(30, 31, "Monthly"), (1, 27, "Monthly")],
            [(1, 31, "Monthly"), (1, 27, "Monthly")],
        ):
            with self.subTest(rows=rows):
                member = self._member_4903()
                self._history_4903(member, *rows)
                self._job_4903()
                self.assert_schedule_4903(member, 27)

    def test_the_newest_frequency_of_the_same_amount_counts(self):
        member = self._member_4903()
        self._history_4903(member, (30, 31, "Annual"), (1, 31, "Monthly"))
        self._job_4903()
        self.assert_schedule_4903(member, 31)

    def test_custom_in_the_history_says_nothing_about_the_frequency(self):
        """The history writes Custom also when it did not know the frequency; the row before it did."""
        member = self._member_4903()
        self._history_4903(member, (30, 31, "Monthly"), (1, 31, "Custom"))
        self._job_4903()
        self.assert_schedule_4903(member, 31)

    def test_the_amount_of_the_member_goes_before_the_history(self):
        """The order of the health check; a 0 in the history only counts if the member has no amount."""
        member = self._member_4903()
        self._history_4903(member, (30, 31, "Monthly"), (1, 0, "Monthly"))
        frappe.db.set_value("Member", member, "dues_rate", 31)
        self._job_4903()
        self.assert_schedule_4903(member, 31)

    def test_one_cent_is_no_contradiction(self):
        """The amount of the schedule counts: that is what was invoiced."""
        for cent in (0.01, -0.01):
            member = self._member_without_schedule_4903(31)
            frappe.db.set_value("Member", member, "dues_rate", 31 + cent)
            self._job_4903()
            self.assert_schedule_4903(member, 31)

    def test_a_test_schedule_says_nothing_about_the_agreed_amount(self):
        member = self._member_without_schedule_4903(31)
        self._job_4903()
        self._agree_4903(member, 27, test_mode=1)
        self._cancel_4903(member)
        self._age_all_but_the_last_4903(member)
        frappe.db.set_value("Member", member, "dues_rate", 31)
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

    def test_zero_that_only_the_history_still_knows(self):
        """An agreed 0 is not the same as never having had an amount."""
        member = self._member_4903()
        self._history_4903(member, (30, 31, "Monthly"), (1, 0, "Monthly"))
        self.assert_refused_4903(member, self._job_4903(), "history", "0")
        self.assertEqual(self._member_rate_4903(member), 0)

    def test_zero_in_the_history_goes_before_the_application(self):
        member = self._member_4903()
        self._history_4903(member, (1, 0, "Monthly"))
        frappe.db.set_value("Member", member, "application_custom_fee", 22)
        self.assert_refused_4903(member, self._job_4903(), "history")

    def test_the_amount_of_another_membership_type(self):
        member, now = self._other_type_4903()
        self.assert_refused_4903(member, self._job_4903(), self.type.name, "15.00", now.name, "50.00")
        self.assertEqual(self._member_rate_4903(member), STANDARD)

    def test_a_difference_of_two_cents_is_a_contradiction(self):
        member = self._member_without_schedule_4903(31)
        frappe.db.set_value("Member", member, "dues_rate", 31.02)
        self.assert_refused_4903(member, self._job_4903(), "31.02", "31.00")

    def test_the_frequency_of_the_template_that_the_applicant_chose(self):
        """The applicant chose 31 a year; the standard template of the type is billed every month."""
        chosen = self.ensure_dues_schedule_template(
            f"Chosen 4903 {frappe.generate_hash(length=6)}",
            {
                "membership_type": self.type.name,
                "dues_rate": 31,
                "suggested_amount": 31,
                "billing_frequency": "Annual",
            },
        )
        member = self._member_4903()
        self._forget_schedules_4903(member)
        frappe.db.set_value(
            "Member",
            member,
            {"dues_rate": 31, "application_custom_fee": 31, "application_dues_schedule": chosen.name},
        )
        self.assert_refused_4903(member, self._job_4903(), "31.00", "Annual", "Monthly")

    def test_each_minimum_counts_alone(self):
        template = self._template_4903(self.type.name)
        for doctype, name in (("Membership Type", self.type.name), (SCHEDULE, template)):
            with self.subTest(doctype=doctype):
                member = self._member_without_schedule_4903(8)
                frappe.db.set_value(doctype, name, "minimum_amount", 10)
                self.assert_refused_4903(member, self._job_4903(), "8.00", "10.00")
                frappe.db.set_value(doctype, name, "minimum_amount", MINIMUM)

    def test_custom_frequencies_of_another_length(self):
        """Every 3 months is not every 2 months, though both are Custom."""
        custom = self._custom_type_4903()
        member = self._member_without_schedule_4903(31, custom)
        template = frappe.get_doc(SCHEDULE, self._template_4903(custom.name))
        template.custom_frequency_number = 2
        template.save()
        self.assert_refused_4903(member, self._job_4903(), "Custom (3 Months)", "Custom (2 Months)")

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
            frappe.utils.getdate(calculate_next_invoice_date("Annual")),
        )

    def test_a_custom_frequency_keeps_its_length_on_every_route(self):
        routes = {
            "job": lambda member: self._job_4903(),
            "manual": lambda member: self._run_4903(
                creator.create_dues_schedules_for_members, json.dumps([member])
            ),
            "repair": lambda member: DuesScheduleHealthManager().reconstruct_dues_schedule(member),
        }
        for route, make in routes.items():
            with self.subTest(route=route):
                member = self._member_without_schedule_4903(60, self._custom_type_4903())
                make(member)
                self.assert_schedule_4903(member, 60, "Custom")
                schedule = self._live_4903(member)[0]
                self.assertEqual(
                    (schedule.custom_frequency_number, schedule.custom_frequency_unit), (3, "Months")
                )
                self.assertEqual(schedule.next_invoice_date, frappe.utils.getdate(add_months(today(), 3)))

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


    def test_the_retry_takes_the_standard_amount_of_the_new_membership(self):
        """20 is what this type costs a year, whatever the member paid before."""
        yearly = self._type_4903("Annual", standard=20)
        member = self._member_without_schedule_4903(20, yearly, billing_frequency="Monthly")
        result, _alert = self._retry_4903(member, yearly)
        self.assertTrue(result.success, result.error_message)
        self.assert_schedule_4903(member, 20, "Annual")

    def test_the_retry_asks_staff_after_a_change_of_type(self):
        member, now = self._other_type_4903(amount=31)
        result, alert = self._retry_4903(member, now)
        self.assertFalse(result.success)
        for word in (self.type.name, "31.00", "50.00"):
            self.assertIn(word, alert.call_args.args[1])
        self.assertFalse(self._live_4903(member))

    def test_an_old_application_is_no_choice_for_the_new_type(self):
        """The application was for the type of the last schedule."""
        member, now = self._other_type_4903(amount=31)
        application = {
            "application_custom_fee": 31,
            "application_dues_schedule": None,
            "selected_membership_type": self.type.name,
        }
        frappe.db.set_value("Member", member, application)
        self.assertFalse(self._retry_4903(member, now)[0].success)

        applied_again = {"selected_membership_type": now.name, "application_date": frappe.utils.now()}
        frappe.db.set_value("Member", member, applied_again)
        self.assertTrue(self._retry_4903(member, now)[0].success)
        self.assert_schedule_4903(member, 31)

    def test_a_refusal_does_not_open_the_circuit_breaker(self):
        """Ten refusals in a row stopped the creation for every other member."""
        service = DuesScheduleCreationService()
        service._record_success()
        self.addCleanup(service._record_success)
        yearly = self._type_4903("Annual", standard=20)
        refused = self._member_without_schedule_4903(31, yearly, billing_frequency="Monthly")
        for _attempt in range(service.CIRCUIT_BREAKER_THRESHOLD):
            self.assertFalse(self._retry_4903(refused, yearly)[0].success)
        fine = self._member_without_schedule_4903(31)
        result, _alert = self._retry_4903(fine, self.type)
        self.assertTrue(result.success, result.error_message)

        # Control: a failure of the system still counts
        broken = self._type_4903("Monthly", name="Broken 4903")
        failing = self._member_without_schedule_4903(31, broken)
        frappe.db.set_value("Membership Type", broken.name, "dues_schedule_template", None)
        with patch.object(DuesScheduleCreationService, "_enqueue_retry", return_value=None):
            for _attempt in range(service.CIRCUIT_BREAKER_THRESHOLD):
                self._retry_4903(failing, broken)
        self.assertTrue(service._should_circuit_break())


class TestLifetimeMembership4903(_AgreedAmount4903):
    """A Lifetime membership has no dues schedule (#4450): nothing is missing, so there is nothing to ask.
    What was agreed for it is paid once: no other membership may bill it every month or year."""

    ONCE = 500

    def setUp(self):
        super().setUp()
        self.lifetime = self._lifetime_type_4903()

    def _lifetime_type_4903(self):
        """As the app makes it: billing period Lifetime, and a template that says Annual."""
        membership_type = self._type_4903("Annual", standard=300, name="Lifetime 4903")
        frappe.db.set_value("Membership Type", membership_type.name, "billing_period", "Lifetime")
        return membership_type

    def _applicant_4903(self, membership_type, amount, template=True):
        member = self.create_test_member(
            first_name="Agreed", last_name=f"L{frappe.generate_hash(length=6)}", birth_date="1980-02-02"
        ).name
        self._apply_4903(member, membership_type, amount, template)
        return member

    def _apply_4903(self, member, membership_type, amount, template=True):
        values = {
            "selected_membership_type": membership_type.name,
            "application_dues_schedule": self._template_4903(membership_type.name) if template else None,
            "application_custom_fee": amount,
            "application_date": frappe.utils.now(),
            "dues_rate": amount,
        }
        frappe.db.set_value("Member", member, values)

    def _lifetime_member_4903(self, amount=ONCE, template=True):
        member = self._applicant_4903(self.lifetime, amount, template)
        self.create_test_membership(member_name=member, membership_type_name=self.lifetime.name)
        self.assertFalse(self._live_4903(member), "fixture: a Lifetime membership gets no schedule")
        return member

    @staticmethod
    def _end_membership_4903(member):
        frappe.db.set_value("Membership", {"member": member, "status": "Active"}, "status", "Expired")

    def _now_has_4903(self, member, membership_type):
        """Without the submit hook: the state that the daily job looks for."""
        self._end_membership_4903(member)
        membership = frappe.get_doc(
            {
                "doctype": "Membership",
                "member": member,
                "membership_type": membership_type.name,
                "start_date": today(),
            }
        ).insert()
        membership.flags.skip_dues_schedule_creation = True
        membership.submit()
        return membership.name

    def _retry_current_4903(self, member, membership_type):
        membership = frappe.db.get_value("Membership", {"member": member, "status": "Active", "docstatus": 1})
        with patch("verenigingen.utils.notification_helpers.notify_administrators") as alert:
            result = DuesScheduleCreationService().create_schedule_with_retry(
                member, membership, membership_type.name
            )
        return result, alert

    def test_no_route_makes_a_schedule_or_asks_staff(self):
        member = self._lifetime_member_4903()

        with patch.object(creator, "_send_summary_email", return_value=True) as mail:
            job = self._job_4903(send_emails=True)
        for rows in (job["created_schedules"], job["not_created"]):
            self.assertNotIn(member, [row["member"] for row in rows])
        self.assertFalse([e for e in job["errors"] if member in e])
        for call in mail.call_args_list:
            self.assertNotIn(member, str(call))

        self.assertNotIn(member, [row.member_name for row in creator.preview_missing_dues_schedules()])

        selected = self._run_4903(creator.create_dues_schedules_for_members, json.dumps([member]))
        self.assertEqual((selected["not_created"], selected["errors"], len(selected["skipped"])), ([], [], 1))

        manager = DuesScheduleHealthManager()
        self.assertIsNone(manager.reconstruct_dues_schedule(member))
        self.assertEqual(manager.results["errors"], [])

        result, alert = self._retry_current_4903(member, self.lifetime)
        self.assertTrue(result.success, result.error_message)
        alert.assert_not_called()
        self.assertFalse(self._live_4903(member))

    def test_staff_are_no_longer_asked_once_the_member_has_a_lifetime_membership(self):
        member, _now = self._other_type_4903(amount=31)
        self.assertIn(member, [row["member"] for row in self._job_4903()["not_created"]])
        self._now_has_4903(member, self.lifetime)
        self.assertNotIn(member, [row["member"] for row in self._job_4903()["not_created"]])

    def test_an_amount_that_is_paid_once_is_not_billed_every_period(self):
        yearly = self._type_4903("Annual", standard=20, name="Yearly 4903")
        for membership_type in (yearly, self.type):
            for template in (True, False):
                with self.subTest(membership_type=membership_type.name, chose_a_template=template):
                    member = self._lifetime_member_4903(template=template)
                    self._now_has_4903(member, membership_type)
                    refused = [r for r in self._job_4903()["not_created"] if r["member"] == member]
                    self.assertEqual(len(refused), 1, "the daily job asks staff")
                    self.assertIn("500.00", refused[0]["reason"])
                    result, alert = self._retry_current_4903(member, membership_type)
                    self.assertFalse(result.success, "a new membership asks staff too")
                    self.assertIn("Lifetime", alert.call_args.args[1])
                    self.assertFalse(self._live_4903(member))

    def test_an_amount_that_did_not_come_with_the_application(self):
        """Staff filled it in for the Lifetime membership; nothing says so but that membership."""
        member = self._lifetime_member_4903()
        frappe.db.set_value("Member", member, "application_custom_fee", 0)
        self._now_has_4903(member, self.type)
        self.assertIn(member, [row["member"] for row in self._job_4903()["not_created"]])
        self.assertFalse(self._retry_current_4903(member, self.type)[0].success)
        self.assertFalse(self._live_4903(member))

    def test_a_refusal_is_not_forgotten_at_the_next_change(self):
        member = self._lifetime_member_4903()
        frappe.db.set_value("Member", member, "application_custom_fee", 0)
        yearly = self._type_4903("Annual", standard=20, name="Yearly 4903")
        for membership_type in (yearly, self.type):
            with self.subTest(membership_type=membership_type.name):
                self._now_has_4903(member, membership_type)
                self.assertFalse(self._retry_current_4903(member, membership_type)[0].success)
                self.assertIn(member, [row["member"] for row in self._job_4903()["not_created"]])
                self.assertFalse(self._live_4903(member))

    def test_a_lifetime_template_without_a_frequency(self):
        """It is not read as Monthly."""
        template = self._template_4903(self.lifetime.name)
        frappe.db.set_value(SCHEDULE, template, "billing_frequency", None)
        member = self._lifetime_member_4903()
        self._now_has_4903(member, self.type)
        self.assertIn(member, [row["member"] for row in self._job_4903()["not_created"]])
        self.assertFalse(self._retry_current_4903(member, self.type)[0].success)

    def test_a_new_choice_or_the_standard_amount_after_a_lifetime_membership(self):
        yearly = self._type_4903("Annual", standard=20, name="Yearly 4903")
        chosen, standard = self._lifetime_member_4903(), self._lifetime_member_4903()
        self._apply_4903(chosen, yearly, self.ONCE)
        frappe.db.set_value("Member", standard, "dues_rate", 20)
        for member, amount in ((chosen, self.ONCE), (standard, 20)):
            self._now_has_4903(member, yearly)
            result, _alert = self._retry_current_4903(member, yearly)
            self.assertTrue(result.success, result.error_message)
            self.assert_schedule_4903(member, amount, "Annual")

    def test_to_lifetime_and_back(self):
        """The schedule that the Lifetime membership ended still has the amount and the frequency."""
        for back_to_the_same_type in (True, False):
            with self.subTest(back_to_the_same_type=back_to_the_same_type):
                member = self._member_4903()
                self._agree_4903(member, 31)
                self._end_membership_4903(member)
                self.create_test_membership(member_name=member, membership_type_name=self.lifetime.name)
                self.assertFalse(self._live_4903(member), "fixture: the Lifetime membership ends it")
                now = self.type if back_to_the_same_type else self._type_4903("Monthly", name="Back 4903")
                self._now_has_4903(member, now)
                result = self._job_4903()
                if back_to_the_same_type:
                    self.assert_schedule_4903(member, 31)
                else:
                    self.assertIn(member, [row["member"] for row in result["not_created"]])
                    self.assertFalse(self._live_4903(member))

    def test_the_approval(self):
        """A Lifetime applicant with an amount of their own: a membership, and no schedule."""
        from verenigingen.services.member.approval.membership_creation_service import (
            get_membership_creation_service,
        )

        approve = get_membership_creation_service().create_membership_on_approval
        member = self._applicant_4903(self.lifetime, self.ONCE)
        membership = approve(frappe.get_doc("Member", member), create_invoice=False)
        self.assertEqual((membership.status, membership.membership_type), ("Active", self.lifetime.name))
        self.assertFalse(self._live_4903(member))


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

    def test_a_new_case_with_the_same_reason_is_told_again(self):
        """Staff solved it with a schedule; that one was cancelled too."""
        member = self._member_without_schedule_4903(120, billing_frequency="Annual")
        self._daily_4903()
        self._daily_4903()
        self.assertEqual(len(self._mails_4903()), 1)

        by_staff = frappe.copy_doc(frappe.get_last_doc(SCHEDULE, {"member": member}))
        by_staff.update({"status": "Active", "schedule_name": f"By staff {frappe.generate_hash(length=8)}"})
        by_staff.insert()
        self._cancel_4903(member)
        self._daily_4903()
        self.assertEqual(len(self._mails_4903()), 1, "a new case")
        self._daily_4903()
        self.assertEqual(self._mails_4903(), [], "and that one is told once too")

    def test_other_staff_are_told_if_the_summary_has_no_recipients(self):
        member = self._agreed_on_zero_4903()
        with patch(RECIPIENTS, side_effect=self._only_system_managers_4903):
            for field in ("stuck_schedule_notification_emails", "member_contact_email"):
                frappe.db.set_single_value("Verenigingen Settings", field, "")
            with patch.object(creator, "get_payments_settings", return_value=None):
                self._daily_4903()
        calls = self.mail.send_templated_email.call_args_list
        self.assertEqual([call.kwargs["recipients"] for call in calls], [["manager-4903@example.org"]])
        self.assertIn(member, self._mails_4903()[0])

    @staticmethod
    def _only_system_managers_4903(default_roles=(), **kwargs):
        return ["manager-4903@example.org"] if "System Manager" in default_roles else []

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
