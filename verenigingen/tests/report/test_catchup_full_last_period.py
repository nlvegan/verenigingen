"""The catch-up report bills the LAST period of a gap as a whole running period.

Policy (CLAUDE.md "The billing model"): one invoice is one FULL running period, charged at
``dues_rate`` with no proration. The catch-up used to clip its last period to the end of the
gap, so a gap that ended 5 days into a month produced a 5-day period charged the full rate.
Maintainer ruling: the last period runs its full length.

The opposite harm is billing days twice, so these tests also pin that a full last period never
overlaps coverage that already exists or that the regular generator writes next.

Plausible wrong fixes each test is written to catch:
  * clip the last period to the gap end (the old behaviour),
  * skip the partial last period,
  * add an extra period when the gap is exactly whole periods,
  * bill a full period straight over a later invoice.
"""

import frappe
from frappe.utils import add_days, add_months, getdate, today

from verenigingen.services.billing.billing_period_calculator import calculate_coverage_end
from verenigingen.services.billing.coverage_calculator import CoverageCalculator
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.schedule_frequency_fixture import ScheduleFrequencyFixtureMixin
from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
    membership_dues_coverage_analysis as report,
)

FULL_PERIOD_FREQUENCIES = ("Weekly", "Monthly", "Quarterly", "Semi-Annual", "Annual")


class TestCatchupPeriodMath(VereningingenTestCase):
    """calculate_billing_periods_for_gap on its own: no member, no invoices."""

    def test_the_last_period_runs_its_full_length_for_every_running_frequency(self):
        for frequency in FULL_PERIOD_FREQUENCIES:
            with self.subTest(frequency=frequency):
                gap_start = getdate("2025-01-15")
                second_start = add_days(calculate_coverage_end(frequency, gap_start), 1)
                second_end = calculate_coverage_end(frequency, second_start)
                gap_end = add_days(second_end, -3)  # the gap ends inside the second period

                periods = report.calculate_billing_periods_for_gap(gap_start, gap_end, frequency, 10.0)

                self.assertEqual(len(periods), 2, f"a skipped partial period would leave 1: {periods}")
                self.assertEqual(periods[1]["start"], second_start)
                self.assertEqual(periods[1]["end"], second_end, "clipped to the gap end is the old defect")
                self.assertGreater(periods[1]["end"], gap_end)
                self.assertEqual([p["amount"] for p in periods], [10.0, 10.0])

    def test_a_gap_of_whole_periods_gets_no_extra_period(self):
        """Control: when the gap ends exactly on a period end nothing is added."""
        for frequency in FULL_PERIOD_FREQUENCIES:
            with self.subTest(frequency=frequency):
                gap_start = getdate("2025-01-15")
                first_end = calculate_coverage_end(frequency, gap_start)
                second_end = calculate_coverage_end(frequency, add_days(first_end, 1))

                periods = report.calculate_billing_periods_for_gap(gap_start, second_end, frequency, 10.0)

                self.assertEqual([(p["start"], p["end"]) for p in periods][-1][1], second_end)
                self.assertEqual(len(periods), 2, periods)

    def test_a_gap_of_one_day_still_bills_one_whole_period(self):
        periods = report.calculate_billing_periods_for_gap("2025-01-15", "2025-01-15", "Monthly", 15.0)
        self.assertEqual(len(periods), 1)
        self.assertEqual(
            (periods[0]["start"], periods[0]["end"]), (getdate("2025-01-15"), getdate("2025-02-14"))
        )

    def test_a_period_that_would_run_into_later_coverage_is_flagged_not_silently_billed(self):
        later_coverage_start = getdate("2025-03-21")
        periods = report.calculate_billing_periods_for_gap(
            "2025-01-15", "2025-03-20", "Monthly", 15.0, next_coverage_start=later_coverage_start
        )
        self.assertEqual(len(periods), 3, periods)
        self.assertEqual(periods[2]["end"], getdate("2025-04-14"), "still the full period, not clipped")
        self.assertEqual(periods[2]["overlaps_coverage_from"], later_coverage_start)
        for whole in periods[:2]:
            self.assertNotIn("overlaps_coverage_from", whole, "periods that fit are not flagged")

    def test_a_gap_that_ends_just_before_later_coverage_on_a_period_boundary_is_not_flagged(self):
        """Control with a real row for the wrong behaviour to find: later coverage exists and the
        last period ends the day before it, so nothing overlaps."""
        periods = report.calculate_billing_periods_for_gap(
            "2025-01-15", "2025-03-14", "Monthly", 15.0, next_coverage_start=getdate("2025-03-15")
        )
        self.assertEqual(len(periods), 2, periods)
        self.assertTrue(all("overlaps_coverage_from" not in p for p in periods), periods)


class TestCatchupAgainstRealInvoices(ScheduleFrequencyFixtureMixin, VereningingenTestCase):
    """The catch-up and the regular generator, over real members, schedules and invoices."""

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

    # ------------------------------------------------------------ helpers

    def _monthly_member_since(self, start_date):
        member, _membership_type, schedule = self._member_billed_by_template(
            "Monthly", "Monthly", start_date=start_date
        )
        self.assertEqual(schedule.billing_frequency, "Monthly", "fixture must bill Monthly")
        return member, schedule

    def _cover(self, member, coverage_start, coverage_end):
        invoice = self.create_test_sales_invoice(
            member=member.name,
            custom_coverage_start_date=coverage_start,
            custom_coverage_end_date=coverage_end,
        )
        invoice.submit()
        frappe.db.set_value("Sales Invoice", invoice.name, "outstanding_amount", 0)
        return invoice

    def _coverage_chain(self, member):
        """(start, end) of every live invoice of the member, in order."""
        customer = frappe.db.get_value("Member", member.name, "customer")
        rows = frappe.get_all(
            "Sales Invoice",
            filters={
                "customer": customer,
                "docstatus": ["!=", 2],
                "custom_coverage_start_date": ["is", "set"],
            },
            fields=["custom_coverage_start_date", "custom_coverage_end_date"],
            order_by="custom_coverage_start_date asc",
        )
        return [(getdate(r.custom_coverage_start_date), getdate(r.custom_coverage_end_date)) for r in rows]

    def _assert_chain_is_contiguous_and_never_overlaps(self, chain):
        for (_s1, e1), (s2, _e2) in zip(chain, chain[1:]):
            self.assertEqual(s2, add_days(e1, 1), f"coverage must chain without overlap or hole: {chain}")

    # ------------------------------------------------------------ end of the gap

    def test_the_whole_gap_to_today_is_billed_in_full_periods_and_then_nothing_is_missing(self):
        start = add_days(today(), -45)
        member, schedule = self._monthly_member_since(start)

        result = report.generate_catchup_invoices([{"member": member.name}])

        self.assertEqual(result["errors"], [], result)
        chain = self._coverage_chain(member)
        self.assertGreaterEqual(len(chain), 2, chain)
        for period_start, period_end in chain:
            self.assertEqual(
                period_end,
                calculate_coverage_end("Monthly", period_start),
                "every invoice, the last one included, is one full running period",
            )
        self.assertGreater(chain[-1][1], getdate(today()), "the full last period runs past today")
        self._assert_chain_is_contiguous_and_never_overlaps(chain)

        again = report.generate_catchup_invoices([{"member": member.name}])
        self.assertEqual(again["generated_invoices"], [], "a second run finds nothing missing")
        self.assertEqual(self._coverage_chain(member), chain)

    def test_the_regular_generator_continues_after_the_full_last_period_without_overlap(self):
        start = add_days(today(), -45)
        member, schedule = self._monthly_member_since(start)
        report.generate_catchup_invoices([{"member": member.name}])
        chain = self._coverage_chain(member)

        schedule_doc = frappe.get_doc("Membership Dues Schedule", schedule.name)
        member_doc = frappe.get_doc("Member", member.name)
        result = CoverageCalculator(schedule_doc).calculate_next_coverage_period(
            member_doc, use_sequential=True
        )

        self.assertTrue(result.success, result)
        next_start = getdate(result.data.start_date)
        self.assertEqual(next_start, add_days(chain[-1][1], 1))
        self.assertGreater(next_start, max(end for _start, end in chain), "the next period overlaps nothing")

    def test_a_catchup_after_the_regular_generator_wrote_the_first_period_chains_on_without_overlap(self):
        start = add_days(today(), -75)
        member, _schedule = self._monthly_member_since(start)
        first_end = calculate_coverage_end("Monthly", getdate(start))
        self._cover(member, start, first_end)

        result = report.generate_catchup_invoices([{"member": member.name}])

        self.assertEqual(result["errors"], [], result)
        chain = self._coverage_chain(member)
        self.assertGreaterEqual(len(chain), 3, chain)
        self._assert_chain_is_contiguous_and_never_overlaps(chain)
        self.assertEqual(chain[-1][1], calculate_coverage_end("Monthly", chain[-1][0]))

    # ------------------------------------------------------------ a gap between invoices

    def test_a_gap_between_invoices_never_bills_over_the_later_invoice(self):
        start = add_days(today(), -100)
        member, _schedule = self._monthly_member_since(start)
        first_end = add_days(start, 29)
        later_start = add_days(start, 50)  # 20 days of gap; a full month from day 30 would reach day 59
        self._cover(member, start, first_end)
        self._cover(member, later_start, today())
        before = self._coverage_chain(member)

        analysis = report.calculate_coverage_timeline(member.name)
        result = report.generate_catchup_invoices([{"member": member.name}])

        self.assertEqual(self._coverage_chain(member), before, "nothing is billed over the later invoice")
        self.assertEqual(result["generated_invoices"], [])
        self.assertEqual(len(analysis["catchup"]["conflicts"]), 1, analysis["catchup"])
        self.assertEqual(analysis["catchup"]["periods"], [])
        self.assertFalse(analysis["catchup"]["required"])
        self.assertIn("overlap", analysis["catchup"]["summary"])

    def test_a_period_that_overlaps_a_draft_invoice_is_refused_visibly(self):
        """The generator's own guard. A DRAFT invoice is invisible to the report's gap analysis
        (it reads submitted invoices) but is live billing: a catch-up period that overlaps it,
        without being identical to it, must be refused and named, not billed on top."""
        start = add_days(today(), -100)
        member, _schedule = self._monthly_member_since(start)
        draft = self.create_test_sales_invoice(
            member=member.name,
            custom_coverage_start_date=add_days(start, 10),
            custom_coverage_end_date=add_days(start, 40),
        )
        self.assertEqual(frappe.db.get_value("Sales Invoice", draft.name, "docstatus"), 0)

        result = report.generate_catchup_invoices([{"member": member.name}])

        self.assertTrue(
            any(draft.name in error and "overlaps" in error for error in result["errors"]),
            result["errors"],
        )
        draft_span = (getdate(add_days(start, 10)), getdate(add_days(start, 40)))
        for period_start, period_end in self._coverage_chain(member):
            if (period_start, period_end) != draft_span:
                self.assertFalse(
                    period_start <= draft_span[1] and period_end >= draft_span[0],
                    f"{period_start}..{period_end} was billed over the draft {draft_span}",
                )

    def test_the_catchup_period_never_runs_into_an_invoice_outside_the_report_filters(self):
        """The overlap is read from the invoices themselves, not from the date-filtered coverage map."""
        start = add_days(today(), -100)
        member, _schedule = self._monthly_member_since(start)
        self._cover(member, start, add_days(start, 29))
        later_start = add_days(start, 50)
        self._cover(member, later_start, add_days(later_start, 29))
        before = self._coverage_chain(member)
        to_date = add_days(start, 45)  # the report is filtered to end BEFORE the later invoice starts

        result = report.generate_catchup_invoices([{"member": member.name}], start, to_date)

        self.assertEqual(self._coverage_chain(member), before, result)
        self.assertEqual(result["generated_invoices"], [])
