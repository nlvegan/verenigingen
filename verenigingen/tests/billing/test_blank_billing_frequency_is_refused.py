"""A blank or unknown billing frequency is refused, never guessed as Monthly.

The date calculators used to turn a blank or unknown frequency into one Monthly period, so a
schedule with a damaged frequency was billed a wrong period and nobody saw it. They now
refuse with an error. The refusal must stay VISIBLE and LOCAL: one schedule with a blank
frequency is named in the run's errors or in its own report row while every other schedule carries
on (a scheduled run must not abort for everybody).

How a blank value reaches the database at all: the doctype makes the field mandatory, so a blank
can only arrive through a direct database write (an import, a patch, a bulk update). These tests
write it that way (``frappe.db.set_value``) because that is the only route, and say so.

Plausible wrong fixes these tests are written to catch: keep guessing Monthly; refuse by raising
out of the loop so the other members are lost too; swallow the refusal so it is invisible.
"""

import frappe
from frappe.utils import add_days, add_months, getdate, today

from verenigingen.services.billing.billing_period_calculator import (
    UnknownBillingFrequency,
    calculate_billing_period,
    calculate_coverage_end,
    calculate_next_invoice_date,
    require_known_billing_frequency,
)
from verenigingen.services.billing.bulk_invoice_generation_service import (
    BulkGenerationResult,
    get_bulk_invoice_generation_service,
)
from verenigingen.services.billing.coverage_calculator import CoverageCalculator
from verenigingen.services.billing.dues_schedule_health_manager import DuesScheduleHealthManager
from verenigingen.services.billing.template_creation_service import get_template_creation_service
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.test_data_factory import ensure_membership_type_exists
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.schedule_frequency_fixture import ScheduleFrequencyFixtureMixin
from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
    membership_dues_coverage_analysis as report,
)

BLANK_OR_UNKNOWN = ("", None, "Fortnightly", "monthly")  # "monthly": the options are case sensitive


class TestCalculatorsRefuse(VereningingenTestCase):
    def test_every_calculator_refuses_a_blank_or_unknown_frequency(self):
        for bad in BLANK_OR_UNKNOWN:
            with self.subTest(frequency=bad):
                with self.assertRaises(UnknownBillingFrequency):
                    calculate_next_invoice_date(bad, "2025-01-15")
                with self.assertRaises(UnknownBillingFrequency):
                    calculate_coverage_end(bad, "2025-01-15")
                with self.assertRaises(UnknownBillingFrequency):
                    calculate_billing_period(bad, "2025-01-15")
                with self.assertRaises(UnknownBillingFrequency):
                    report.calculate_billing_periods_for_gap("2025-01-01", "2025-03-01", bad, 10.0)

    def test_the_refusal_is_a_validation_error_naming_the_value(self):
        with self.assertRaises(frappe.ValidationError) as caught:
            calculate_next_invoice_date("Fortnightly", "2025-01-15")
        self.assertIn("Fortnightly", str(caught.exception))

    def test_every_option_of_the_field_is_accepted(self):
        """Control: the refusal must not catch a legitimate frequency. Options are read off the
        schema, so a frequency added to the Select later cannot be refused without this failing."""
        options = frappe.get_meta("Membership Dues Schedule").get_field("billing_frequency").options
        declared = [o.strip() for o in (options or "").split("\n") if o.strip()]
        self.assertIn("Semi-Annual", declared)
        for frequency in declared:
            with self.subTest(frequency=frequency):
                self.assertEqual(require_known_billing_frequency(frequency), frequency)
                calculate_next_invoice_date(frequency, "2025-01-15", 2, "Weeks")
                calculate_coverage_end(frequency, "2025-01-15", 2, "Weeks")
                calculate_billing_period(frequency, "2025-01-15", 2, "Weeks")

    def test_the_coverage_end_step_of_the_generator_refuses_a_blank_frequency(self):
        calc = CoverageCalculator(None)
        for bad in BLANK_OR_UNKNOWN:
            calc.billing_frequency = bad
            with self.assertRaises(UnknownBillingFrequency, msg=repr(bad)):
                calc._calculate_coverage_end(getdate("2025-02-01"))


class TestScheduleWithBlankFrequency(ScheduleFrequencyFixtureMixin, VereningingenTestCase):
    """One blank schedule next to a good one, driven through the real loops."""

    BOOK_YEAR_FIELDS = (
        ("book_year_start_month", 1),
        ("book_year_start_day", 1),
        ("book_year_end_month", 12),
        ("book_year_end_day", 31),
    )

    def setUp(self):
        super().setUp()
        self._orig_book_year = {
            field: frappe.db.get_single_value("Verenigingen Settings", field)
            for field, _ in self.BOOK_YEAR_FIELDS
        }
        for field, value in self.BOOK_YEAR_FIELDS:
            frappe.db.set_single_value("Verenigingen Settings", field, value)

    def tearDown(self):
        for field, orig in self._orig_book_year.items():
            frappe.db.set_single_value("Verenigingen Settings", field, orig)
        super().tearDown()

    def _monthly_member(self, start_days_ago):
        member, _type, schedule = self._member_billed_by_template(
            "Monthly", "Monthly", start_date=add_days(today(), -start_days_ago)
        )
        return member, schedule.name

    def _blank_the_frequency(self, schedule_name):
        # Probe shortcut: the doctype refuses a blank frequency, so only a direct write gets it there.
        frappe.db.set_value("Membership Dues Schedule", schedule_name, "billing_frequency", "")

    def _members_with_one_blank(self):
        blank_member, blank_schedule = self._monthly_member(start_days_ago=45)
        good_member, good_schedule = self._monthly_member(start_days_ago=45)
        self._blank_the_frequency(blank_schedule)
        return blank_member, blank_schedule, good_member, good_schedule

    # --------------------------------------------------------- the doctype is the first line

    def test_the_doctype_still_refuses_to_save_a_blank_frequency(self):
        _member, schedule_name = self._monthly_member(start_days_ago=45)
        schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
        schedule.billing_frequency = ""
        with self.assertRaises(frappe.MandatoryError):
            schedule.save()

    # --------------------------------------------------------- the catch-up report

    def test_the_report_refuses_the_blank_member_in_its_row_and_keeps_every_other_row(self):
        blank_member, _bs, good_member, _gs = self._members_with_one_blank()

        _columns, data = report.execute(
            {"from_date": add_days(today(), -60), "to_date": today(), "member": blank_member.name}
        )
        blank_rows = [row for row in data if row["member"] == blank_member.name]
        self.assertEqual(len(blank_rows), 1, "the refused member must still appear in the report")
        self.assertIn("billing frequency is blank", blank_rows[0]["catchup_periods"].lower())
        self.assertEqual(blank_rows[0]["catchup_required"], 0)

        # The catch-up filter must not drop it: a refused member is a reason to look, not "nothing to do"
        _columns, filtered = report.execute(
            {"show_only_catchup_required": 1, "member": blank_member.name}
        )
        self.assertEqual([row["member"] for row in filtered], [blank_member.name])
        self.assertEqual(filtered[0]["catchup_attention"], 1)

        _columns, data = report.execute({"from_date": add_days(today(), -60), "to_date": today()})
        good_rows = [row for row in data if row["member"] == good_member.name]
        self.assertEqual(len(good_rows), 1, "one blank schedule must not remove the others")
        self.assertEqual(good_rows[0]["catchup_required"], 1)

    def test_catchup_generation_refuses_the_blank_member_by_name_and_bills_the_rest(self):
        blank_member, _bs, good_member, _gs = self._members_with_one_blank()

        result = report.generate_catchup_invoices(
            [{"member": blank_member.name}, {"member": good_member.name}],
            add_days(today(), -60),
            today(),
        )

        self.assertTrue(
            any(blank_member.name in error and "blank" in error.lower() for error in result["errors"]),
            result["errors"],
        )
        billed_for = {row["member"] for row in result["generated_invoices"]}
        self.assertEqual(billed_for, {good_member.name}, "only the member with a valid frequency is billed")
        blank_customer = frappe.db.get_value("Member", blank_member.name, "customer")
        self.assertFalse(
            frappe.db.exists(
                "Sales Invoice",
                {
                    "customer": blank_customer,
                    "custom_coverage_start_date": ["is", "set"],
                    "docstatus": ["!=", 2],
                },
            ),
            "nothing is invoiced to the blank schedule's member, and not as a Monthly guess either",
        )

    # --------------------------------------------------------- the scheduled generator

    def test_a_scheduled_run_refuses_the_blank_schedule_visibly_and_still_bills_the_others(self):
        blank_member, blank_schedule, good_member, good_schedule = self._members_with_one_blank()
        for name in (blank_schedule, good_schedule):
            frappe.db.set_value("Membership Dues Schedule", name, "next_invoice_date", today())
        service = get_bulk_invoice_generation_service()
        result = BulkGenerationResult()

        # The blank schedule is FIRST: a run that aborted on it would never reach the good one.
        service._process_sequential([blank_schedule, good_schedule], getdate(today()), False, result)

        self.assertTrue(
            any(blank_schedule in error for error in result.errors),
            f"the refusal must name the schedule: {result.errors}",
        )
        self.assertEqual(
            [row["schedule"] for row in result.invoices],
            [good_schedule],
            "the good schedule is still billed in the same run",
        )
        blank_customer = frappe.db.get_value("Member", blank_member.name, "customer")
        self.assertFalse(
            frappe.db.exists("Sales Invoice", {"customer": blank_customer, "docstatus": ["!=", 2]}),
            "no invoice is written for the blank schedule",
        )


class TestHealthManagerFrequencyDefault(EnhancedTestCase):
    """Creation time: a source that names no frequency gives Monthly."""

    def setUp(self):
        super().setUp()
        ensure_membership_type_exists("Monthly Membership", amount=5.0)
        self.manager = DuesScheduleHealthManager()

    def _member_with_only_a_fee_history_row(self, history_frequency):
        member = self.create_test_member(
            first_name="FreqDefault", last_name="Test", birth_date="1990-01-01"
        )
        self.create_test_membership(member.name, "Monthly Membership")
        for name in frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member.name, "status": "Active", "is_template": 0},
            pluck="name",
        ):
            frappe.db.set_value("Membership Dues Schedule", name, "status", "Cancelled")
        frappe.db.set_value("Member", member.name, "dues_rate", 0)
        member_doc = frappe.get_doc("Member", member.name)
        member_doc.set("fee_change_history", [])
        row = member_doc.append("fee_change_history", {})
        row.change_date = frappe.utils.now()
        row.new_dues_rate = 42.0
        row.billing_frequency = history_frequency
        row.change_type = "Fee Adjustment"
        row.reason = "Source of the reconstructed frequency"
        row.changed_by = frappe.session.user
        member_doc.save()
        return member

    def test_a_blank_frequency_in_the_source_gives_a_monthly_schedule(self):
        member = self._member_with_only_a_fee_history_row("")

        schedule_name = self.manager.reconstruct_dues_schedule(member.name)

        self.assertIsNotNone(schedule_name, self.manager.results["errors"])
        schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
        self.assertEqual(schedule.billing_frequency, "Monthly")
        self.assertEqual(getdate(schedule.next_invoice_date), add_months(getdate(today()), 1))

    def test_a_blank_frequency_in_the_source_follows_the_types_billing_period(self):
        """Red before: the rebuilt schedule was Monthly although the type bills Annually."""
        original = frappe.db.get_value("Membership Type", "Monthly Membership", "billing_period")
        frappe.db.set_value("Membership Type", "Monthly Membership", "billing_period", "Annual")
        self.addCleanup(frappe.db.set_value, "Membership Type", "Monthly Membership", "billing_period", original)
        member = self._member_with_only_a_fee_history_row("")

        schedule_name = self.manager.reconstruct_dues_schedule(member.name)

        self.assertIsNotNone(schedule_name, self.manager.results["errors"])
        schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
        self.assertEqual(schedule.billing_frequency, "Annual")
        self.assertEqual(getdate(schedule.next_invoice_date), calculate_next_invoice_date("Annual"))

    def test_a_named_frequency_in_the_source_is_kept(self):
        """Control with a real row for a wrong 'always Monthly' fix to find."""
        member = self._member_with_only_a_fee_history_row("Quarterly")

        schedule_name = self.manager.reconstruct_dues_schedule(member.name)

        self.assertIsNotNone(schedule_name, self.manager.results["errors"])
        schedule = frappe.get_doc("Membership Dues Schedule", schedule_name)
        self.assertEqual(schedule.billing_frequency, "Quarterly")
        self.assertEqual(getdate(schedule.next_invoice_date), add_months(getdate(today()), 3))


class TestTemplateBuilderFrequencyDefault(ScheduleFrequencyFixtureMixin, VereningingenTestCase):
    """create_from_template skips blank template values, which left the doctype's own default
    (Annual). a template that names no frequency gives Monthly."""

    def _schedule_built_from_template_with(self, frequency, billing_period=None):
        member = self._create_schedule_test_member()
        membership_type = self.create_test_membership_type()
        if billing_period:
            frappe.db.set_value("Membership Type", membership_type.name, "billing_period", billing_period)
        template = frappe.db.get_value(
            "Membership Dues Schedule", {"is_template": 1, "membership_type": membership_type.name}
        )
        # Fixture shortcut: the doctype will not save a blank frequency, a direct write does.
        frappe.db.set_value("Membership Dues Schedule", template, "billing_frequency", frequency)
        membership = self.create_test_membership(member=member.name, membership_type=membership_type.name)
        membership.flags.skip_dues_schedule_creation = True
        membership.submit()
        name = get_template_creation_service().create_from_template(
            member.name, template_name=template, membership_name=membership.name
        )
        return frappe.get_doc("Membership Dues Schedule", name)

    def test_a_blank_template_frequency_gives_a_monthly_schedule(self):
        for blank in ("", None):
            with self.subTest(blank=blank):
                schedule = self._schedule_built_from_template_with(blank)
                self.assertEqual(schedule.billing_frequency, "Monthly")
                self.assertEqual(getdate(schedule.next_invoice_date), add_months(getdate(today()), 1))

    def test_a_blank_template_frequency_follows_the_types_billing_period(self):
        schedule = self._schedule_built_from_template_with("", billing_period="Annual")
        self.assertEqual(schedule.billing_frequency, "Annual")
        self.assertEqual(getdate(schedule.next_invoice_date), calculate_next_invoice_date("Annual"))

    def test_the_auto_created_template_keeps_annual_and_its_fixed_amount_whatever_the_types_period(self):
        for period in ("Daily", "Monthly", "Quarterly"):
            with self.subTest(billing_period=period):
                membership_type = self.create_test_membership_type(billing_period=period)
                template = frappe.db.get_value(
                    "Membership Dues Schedule",
                    {"is_template": 1, "membership_type": membership_type.name},
                    ["billing_frequency", "suggested_amount"],
                    as_dict=True,
                )
                self.assertEqual((template.billing_frequency, template.suggested_amount), ("Annual", 15.0))

    def test_the_default_template_keeps_its_annual_frequency_whatever_the_types_period(self):
        for period in ("Daily", "Monthly", "Biannual"):
            with self.subTest(billing_period=period):
                membership_type = self.create_test_membership_type()
                frappe.db.set_value("Membership Type", membership_type.name, "billing_period", period)
                template = get_template_creation_service().create_default_template(membership_type.name)
                self.assertEqual((template.billing_frequency, template.suggested_amount), ("Annual", 15.0))

    def test_a_named_template_frequency_is_kept(self):
        """Control with a real row for an 'always Monthly' wrong fix to find."""
        schedule = self._schedule_built_from_template_with("Quarterly")
        self.assertEqual(schedule.billing_frequency, "Quarterly")
        self.assertEqual(getdate(schedule.next_invoice_date), add_months(getdate(today()), 3))
