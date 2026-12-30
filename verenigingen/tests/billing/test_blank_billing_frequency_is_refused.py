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
    BILLING_PERIOD_TO_FREQUENCY,
    UnknownBillingFrequency,
    calculate_billing_period,
    calculate_coverage_end,
    calculate_next_invoice_date,
    get_periods_per_year,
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
from verenigingen.verenigingen.doctype.membership_dues_schedule.membership_dues_schedule_hooks import (
    delete_dues_schedule_with_backlink_cleanup,
)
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
    """Rebuilding a missing schedule: the amount and its period come from the same source.

    The measure is the amount PER YEAR (rate x periods per year) before and after the rebuild:
    a rate must not change what the member pays in a year because the type names another period.
    When the period of an agreed amount is unknown, or is not the one the type bills now, no schedule
    is made and staff decide (#4903); before that, an unknown period became Monthly.
    """

    TYPE_NAME = "Frequency Source Membership"

    def setUp(self):
        super().setUp()
        ensure_membership_type_exists(self.TYPE_NAME, amount=5.0)
        self.manager = DuesScheduleHealthManager()

    def _type_bills(self, period, minimum_amount):
        """The type bills `period` and its minimum amount is `minimum_amount`; its templates agree, on
        the period too (a template below the type's minimum is refused). Restored after the test."""
        templates = frappe.get_all(
            "Membership Dues Schedule",
            filters={"is_template": 1, "membership_type": self.TYPE_NAME},
            pluck="name",
        )
        rate_fields = ["dues_rate", "suggested_amount", "minimum_amount"]
        template_terms = {
            **dict.fromkeys(rate_fields, minimum_amount),
            "billing_frequency": BILLING_PERIOD_TO_FREQUENCY[period],
        }
        saved = [
            ("Membership Type", self.TYPE_NAME, frappe.db.get_value(
                "Membership Type", self.TYPE_NAME, ["billing_period", "billing_period_in_months", "minimum_amount", "dues_schedule_template"],
                as_dict=True
            ))
        ] + [
            ("Membership Dues Schedule", t, frappe.db.get_value(
                "Membership Dues Schedule", t, list(template_terms), as_dict=True
            ))
            for t in templates
        ]
        frappe.db.set_value(
            "Membership Type", self.TYPE_NAME, {"billing_period": period, "minimum_amount": minimum_amount}
        )
        for template in templates:
            frappe.db.set_value("Membership Dues Schedule", template, template_terms)
        frappe.clear_document_cache("Membership Type", self.TYPE_NAME)
        self.addCleanup(self._restore_type_terms, saved)

    def _restore_type_terms(self, saved):
        for doctype, name, values in saved:
            frappe.db.set_value(doctype, name, dict(values))
        frappe.clear_document_cache("Membership Type", self.TYPE_NAME)

    def _member_with_one_rate_source(self, source, rate, history_frequency=None, period="Monthly"):
        """A member whose ONLY rate source is `source`: the first schedule is deleted, because an ended
        one says itself what was agreed (test_missing_schedule_agreed_amount_4903)."""
        # Back to the type's creation-friendly terms: an earlier subtest may have changed them. `period` is
        # the one of the moment on which an amount of an application was agreed.
        self._type_bills(period, 5.0)
        member = self.create_test_member(first_name="FreqSource", last_name="Test", birth_date="1990-01-01")
        self.create_test_membership(member.name, self.TYPE_NAME)
        for name in frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": member.name, "status": "Active", "is_template": 0},
            pluck="name",
        ):
            delete_dues_schedule_with_backlink_cleanup(name, member.name)
        frappe.db.set_value(
            "Member",
            member.name,
            {
                "dues_rate": rate if source == "member_dues_rate_field" else 0,
                "application_custom_fee": rate if source == "application_custom_fee" else 0,
            },
        )
        member_doc = frappe.get_doc("Member", member.name)
        member_doc.set("fee_change_history", [])
        if source == "fee_change_history":
            row = member_doc.append("fee_change_history", {})
            row.change_date = frappe.utils.now()
            row.new_dues_rate = rate
            row.billing_frequency = history_frequency
            row.change_type = "Fee Adjustment"
            row.reason = "Source of the reconstructed frequency"
            row.changed_by = frappe.session.user
        member_doc.save()
        return member

    def _rebuilt(self, member):
        schedule_name = self.manager.reconstruct_dues_schedule(member.name)
        self.assertIsNotNone(schedule_name, self.manager.results["errors"])
        return frappe.get_doc("Membership Dues Schedule", schedule_name)

    def _assert_staff_must_decide(self, member, reason):
        self.manager = DuesScheduleHealthManager()
        self.assertIsNone(self.manager.reconstruct_dues_schedule(member.name))
        self.assertIn(reason, " ".join(self.manager.results["errors"]))
        self.assertFalse(
            frappe.db.exists("Membership Dues Schedule", {"member": member.name, "is_template": 0}),
            "a schedule with a guessed period would be invoiced",
        )

    @staticmethod
    def _per_year(rate, frequency, number=None, unit=None):
        return rate * get_periods_per_year(frequency, number, unit)

    def test_the_amount_per_year_survives_a_rebuild_for_every_rate_source(self):
        # (source, rate, frequency the source carries, period of the type, amount per year it stands for)
        # An application is for a template, so its amount has the period that the template had then; here it
        # did not change. Rates differ from every fixture default (5.0, 15.0) so a hardcoded value cannot pass.
        cases = [
            ("application_custom_fee", 7.0, None, "Monthly", 84.0),
            ("application_custom_fee", 7.0, None, "Annual", 7.0),
            ("fee_change_history", 25.0, "Quarterly", "Quarterly", 100.0),
            ("fee_change_history", 25.0, "Annual", "Annual", 25.0),
            ("membership_type_minimum", 60.0, None, "Annual", 60.0),
            ("membership_type_minimum", 7.0, None, "Monthly", 84.0),
        ]
        for source, rate, carried, type_period, per_year in cases:
            with self.subTest(source=source, rate=rate, type_period=type_period):
                member = self._member_with_one_rate_source(source, rate, carried, period=type_period)
                # The other sources keep the type's own minimum (5.0), which must NOT be used.
                standard = source == "membership_type_minimum"
                if source != "application_custom_fee":  # for that one the template must stay as it was
                    self._type_bills(type_period, rate if standard else 5.0)

                schedule = self._rebuilt(member)

                self.assertIn("membership_type_standard" if standard else source, schedule.notes)
                self.assertEqual(schedule.dues_rate, rate)
                self.assertEqual(schedule.billing_frequency, type_period)
                self.assertEqual(self._per_year(schedule.dues_rate, schedule.billing_frequency), per_year)

    CANNOT_BE_SHOWN = "it cannot be shown how often the agreed amount"

    def _template_of_the_type(self):
        return frappe.db.get_value("Membership Type", self.TYPE_NAME, "dues_schedule_template")

    def _staff_change(self, doctype, name, **terms):
        doc = frappe.get_doc(doctype, name)
        doc.update(terms)
        doc.save(ignore_version=False)  # a test run writes no Version by itself, a site does

    def _staff_change_the_template(self, **terms):
        self._staff_change("Membership Dues Schedule", self._template_of_the_type(), **terms)

    def _another_template(self, frequency):
        return self.ensure_dues_schedule_template(
            f"Other {frappe.generate_hash(length=6)}",
            {
                "membership_type": self.TYPE_NAME,
                "dues_rate": 5,
                "suggested_amount": 5,
                "minimum_amount": 5,
                "billing_frequency": frequency,
            },
        ).name

    def _member_who_applied_for_7_a_month(self):
        """The change log goes back to before the application, as on a site that never cleared it."""
        self._type_bills("Monthly", 5.0)
        self._staff_change_the_template(suggested_amount=5.5)
        self._staff_change("Membership Type", self.TYPE_NAME, description=frappe.generate_hash(length=6))
        return self._member_with_one_rate_source("application_custom_fee", 7.0)

    def test_an_amount_of_an_application_is_not_billed_on_a_later_period_of_the_template(self):
        """Agreed on 7 a month. The template is Annual now: neither 7 a year nor 84 a year was agreed."""
        member = self._member_who_applied_for_7_a_month()
        self._staff_change_the_template(billing_frequency="Annual")
        self._assert_staff_must_decide(member, self.CANNOT_BE_SHOWN)

    def test_the_standard_amount_does_not_hide_that_the_period_changed(self):
        member = self._member_who_applied_for_7_a_month()
        self._staff_change_the_template(billing_frequency="Annual", dues_rate=7.0, suggested_amount=7.0)
        self._assert_staff_must_decide(member, self.CANNOT_BE_SHOWN)

    def test_a_change_after_which_the_log_was_cleared(self):
        """Admin Tools can clear the whole change log, or its older part (version_cleanup.py)."""
        for case in ("everything", "older part"):
            with self.subTest(case=case):
                member = self._member_who_applied_for_7_a_month()
                self._staff_change_the_template(billing_frequency="Annual")
                frappe.db.delete("Version", {"ref_doctype": "Membership Dues Schedule"})
                if case == "older part":
                    self._staff_change_the_template(suggested_amount=6.0)
                self._assert_staff_must_decide(member, self.CANNOT_BE_SHOWN)

    def test_a_change_that_is_not_in_the_log(self):
        """A row about an earlier save does not explain the last one."""
        member = self._member_who_applied_for_7_a_month()
        self._staff_change_the_template(suggested_amount=6.0)
        frappe.db.set_value(
            "Membership Dues Schedule", self._template_of_the_type(), "billing_frequency", "Annual"
        )
        self._assert_staff_must_decide(member, self.CANNOT_BE_SHOWN)

    def test_another_template_became_the_standard(self):
        for old_one_is_deleted in (False, True):
            with self.subTest(old_one_is_deleted=old_one_is_deleted):
                self._type_bills("Monthly", 5.0)
                other = self._another_template("Annual")
                old = self._template_of_the_type()
                member = self._member_who_applied_for_7_a_month()
                self._staff_change("Membership Type", self.TYPE_NAME, dues_schedule_template=other)
                # Shortcut: a template that was Annual long before, so that only the type can tell
                frappe.db.set_value(
                    "Membership Dues Schedule",
                    other,
                    {"billing_frequency": "Annual", "modified": member.creation},
                    update_modified=False,
                )
                if old_one_is_deleted:
                    frappe.db.delete("Membership Dues Schedule", {"name": old})
                self._assert_staff_must_decide(member, self.CANNOT_BE_SHOWN)

    def test_the_template_that_the_applicant_chose_is_deleted(self):
        member = self._member_who_applied_for_7_a_month()
        frappe.db.set_value("Member", member.name, "application_dues_schedule", "Deleted template")
        self._assert_staff_must_decide(member, self.CANNOT_BE_SHOWN)

    def test_an_amount_that_was_chosen_for_another_type(self):
        """Without a chosen template, the type that was applied for says the period, not the type of today."""
        yearly = self.create_test_membership_type("Applied For Yearly", minimum_amount=5)
        frappe.db.set_value(
            "Membership Dues Schedule", yearly.dues_schedule_template, "billing_frequency", "Annual"
        )
        member = self._member_who_applied_for_7_a_month()
        frappe.db.set_value("Member", member.name, "selected_membership_type", yearly.name)
        self._assert_staff_must_decide(member, "is billed Annual, but the new dues schedule would be billed Monthly")

    def test_a_type_that_had_no_template_at_the_application(self):
        """The applicant was billed on the period of the type itself; the new template says nothing about it."""
        member = self._member_who_applied_for_7_a_month()
        frappe.db.set_value(
            "Membership Type",
            self.TYPE_NAME,
            {"billing_period": "Annual", "dues_schedule_template": None},
            update_modified=False,
        )
        frappe.clear_document_cache("Membership Type", self.TYPE_NAME)
        self._staff_change(
            "Membership Type", self.TYPE_NAME, dues_schedule_template=self._another_template("Monthly")
        )
        self._assert_staff_must_decide(member, self.CANNOT_BE_SHOWN)

    def test_a_period_that_came_back_is_not_certain(self):
        """An import does not say when it was: it can have been between the two changes."""
        member = self._member_who_applied_for_7_a_month()
        frappe.db.set_value(
            "Member",
            member.name,
            {"application_custom_fee": 0, "dues_rate": 7.0, "csv_import_custom_fee": 7.0},
        )
        self._staff_change_the_template(billing_frequency="Annual")
        self._staff_change_the_template(billing_frequency="Monthly")
        self._assert_staff_must_decide(member, self.CANNOT_BE_SHOWN)

    def test_a_custom_period_that_became_longer(self):
        member = self._member_who_applied_for_7_a_month()
        custom = {"billing_frequency": "Custom", "custom_frequency_unit": "Months"}
        self._staff_change_the_template(**custom, custom_frequency_number=2)
        frappe.db.set_value("Member", member.name, "application_date", frappe.utils.now())
        self._staff_change_the_template(**custom, custom_frequency_number=3)
        self._assert_staff_must_decide(member, self.CANNOT_BE_SHOWN)

    def test_a_save_that_leaves_no_trace_on_the_template(self):
        """A save that changes nothing gives the log no row, just as a direct write that did change something."""
        member = self._member_who_applied_for_7_a_month()
        self._staff_change_the_template()
        self._assert_staff_must_decide(member, self.CANNOT_BE_SHOWN)

    def test_other_changes_send_nobody_to_staff(self):
        """Controls: another amount or description, and a change of the period before the application."""
        for case in (
            "amount of the template",
            "text of the type",
            "type and template",
            "period before the application",
        ):
            with self.subTest(case=case):
                member = self._member_who_applied_for_7_a_month()
                period = "Monthly"
                if case == "amount of the template":
                    self._staff_change_the_template(suggested_amount=6.0, dues_rate=6.0)
                elif case == "text of the type":  # does not save the template since #4972
                    self._staff_change("Membership Type", self.TYPE_NAME, description="Another text")
                elif case == "type and template":
                    self._staff_change("Membership Type", self.TYPE_NAME, description="Another text")
                    self._staff_change_the_template(suggested_amount=6.0)
                else:
                    period = "Annual"
                    self._staff_change_the_template(billing_frequency=period)
                    frappe.db.set_value("Member", member.name, "application_date", frappe.utils.now())

                schedule = self._rebuilt(member)

                self.assertEqual((schedule.dues_rate, schedule.billing_frequency), (7.0, period))

    def test_an_amount_whose_period_is_unknown_or_another_one_is_left_to_staff(self):
        """Neither Monthly nor the type's period is guessed: each would change the amount per year."""
        unknown, another = "it is not known how often", "but the new dues schedule would be billed"
        cases = [
            ("member_dues_rate_field", 10.0, None, "Monthly", unknown),
            ("member_dues_rate_field", 10.0, None, "Annual", unknown),
            ("fee_change_history", 42.0, "", "Monthly", unknown),
            ("fee_change_history", 42.0, "", "Annual", unknown),
            ("fee_change_history", 25.0, "Quarterly", "Annual", another),
            ("fee_change_history", 6.0, "Weekly", "Monthly", another),
        ]
        for source, rate, carried, type_period, reason in cases:
            with self.subTest(source=source, carried=carried, type_period=type_period):
                member = self._member_with_one_rate_source(source, rate, carried)
                self._type_bills(type_period, 5.0)
                self._assert_staff_must_decide(member, reason)

    def test_the_types_minimum_with_a_custom_period_keeps_its_interval(self):
        """Without a template the rate is the type's own minimum, priced for the type's own period."""
        member = self._member_with_one_rate_source("membership_type_minimum", 30.0)
        self._type_bills("Custom", 30.0)
        frappe.db.set_value(
            "Membership Type", self.TYPE_NAME, {"billing_period_in_months": 3, "dues_schedule_template": None}
        )
        frappe.clear_document_cache("Membership Type", self.TYPE_NAME)

        schedule = self._rebuilt(member)

        self.assertEqual(
            (schedule.billing_frequency, schedule.custom_frequency_number, schedule.custom_frequency_unit),
            ("Custom", 3, "Months"),
        )
        self.assertEqual(self._per_year(30.0, "Custom", 3, "Months"), 120.0)

    def test_a_named_frequency_in_the_source_is_kept(self):
        """Control with a real row for a wrong 'always Monthly' fix to find."""
        member = self._member_with_one_rate_source("fee_change_history", 42.0, "Quarterly")
        self._type_bills("Quarterly", 5.0)

        schedule = self._rebuilt(member)

        self.assertEqual(schedule.billing_frequency, "Quarterly")
        self.assertEqual(getdate(schedule.next_invoice_date), add_months(getdate(today()), 3))


class TestTemplateBuilderFrequencyDefault(ScheduleFrequencyFixtureMixin, VereningingenTestCase):
    """create_from_template skips blank template values, which leaves the doctype's own default."""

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

    def test_a_blank_template_frequency_is_not_combined_with_the_types_period(self):
        """The amount comes from the template, so its period must not come from the type.

        Reads the same for every type period: the schedule gets the doctype's own default
        (develop's behaviour), not the type's period."""
        results = {}
        for period in ("Annual", "Monthly", "Quarterly"):
            for blank in ("", None):
                with self.subTest(billing_period=period, blank=blank):
                    schedule = self._schedule_built_from_template_with(blank, billing_period=period)
                    results[(period, blank)] = schedule.billing_frequency
        self.assertEqual(len(set(results.values())), 1, results)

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
