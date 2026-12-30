"""The catch-up report bills the LAST period of a gap as a whole running period.

Policy (CLAUDE.md "The billing model"): one invoice is one FULL running period, charged at
``dues_rate`` with no proration. The catch-up used to clip its last period to the end of the
gap, so a gap that ended 5 days into a month produced a 5-day period charged the full rate.
The last period now runs its full length.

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

    def test_a_period_ending_exactly_on_the_first_day_of_later_coverage_is_flagged(self):
        """Both days belong to two invoices, so it is an overlap; one day earlier it is not."""
        # gap 15 Jan..20 Jan -> one full month, 15 Jan..14 Feb
        flagged = report.calculate_billing_periods_for_gap(
            "2025-01-15", "2025-01-20", "Monthly", 15.0, next_coverage_start=getdate("2025-02-14")
        )
        self.assertEqual(flagged[-1]["end"], getdate("2025-02-14"))
        self.assertEqual(flagged[-1]["overlaps_coverage_from"], getdate("2025-02-14"))

    def test_a_period_ending_the_day_before_later_coverage_is_not_flagged(self):
        periods = report.calculate_billing_periods_for_gap(
            "2025-01-15", "2025-01-20", "Monthly", 15.0, next_coverage_start=getdate("2025-02-15")
        )
        self.assertEqual(periods[-1]["end"], getdate("2025-02-14"))
        self.assertNotIn("overlaps_coverage_from", periods[-1])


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

    # ------------------------------------------------------------ what the user is told

    def _member_with_a_gap_before_a_later_invoice(self):
        start = add_days(today(), -100)
        member, _schedule = self._monthly_member_since(start)
        self._cover(member, start, add_days(start, 29))
        self._cover(member, add_days(start, 50), today())
        return member

    def test_a_member_with_only_a_held_back_period_stays_in_the_filtered_report_with_the_reason(self):
        member = self._member_with_a_gap_before_a_later_invoice()
        filters = {"show_only_catchup_required": 1, "member": member.name}

        _columns, data = report.execute(filters)

        self.assertEqual([row["member"] for row in data], [member.name], "the row must not vanish")
        row = data[0]
        self.assertEqual((row["catchup_required"], row["catchup_attention"]), (0, 1))
        self.assertIn("Not billed", row["catchup_periods"])
        self.assertIn("uncovered", row["catchup_periods"])
        self.assertIn("would overlap the coverage that starts", row["catchup_periods"])
        self.assertNotIn("None required", row["catchup_periods"])

    def test_the_held_back_period_names_the_uncovered_dates_and_shows_on_every_later_run(self):
        start = add_days(today(), -100)
        member, _schedule = self._monthly_member_since(start)
        first_end = add_days(start, 29)
        later_start = add_days(start, 50)
        self._cover(member, start, first_end)
        self._cover(member, later_start, today())
        filters = {"show_only_catchup_required": 1, "member": member.name}

        for run in (1, 2, 3):
            with self.subTest(run=run):
                _columns, data = report.execute(filters)
                self.assertEqual([row["member"] for row in data], [member.name], "it fell out of the report")
                self.assertEqual(data[0]["catchup_attention"], 1)
                self.assertIn(
                    f"{add_days(first_end, 1)} to {add_days(later_start, -1)} is uncovered",
                    data[0]["catchup_periods"],
                )
                report.generate_catchup_invoices([{"member": member.name}])

    def test_a_member_with_nothing_to_flag_is_still_filtered_out(self):
        """Control for the filter: only rows that need billing or attention are kept."""
        start = add_days(today(), -20)
        member, _schedule = self._monthly_member_since(start)
        self._cover(member, start, add_days(start, 59))

        _columns, data = report.execute({"show_only_catchup_required": 1, "member": member.name})

        self.assertEqual(data, [])

    def test_the_endpoint_lists_a_held_back_period_and_writes_the_error_log(self):
        member = self._member_with_a_gap_before_a_later_invoice()
        logged_before = frappe.db.count("Error Log", {"method": "Catchup: invoices not generated"})

        result = report.generate_catchup_invoices([{"member": member.name}])

        self.assertEqual(result["generated_invoices"], [])
        self.assertTrue(
            any(member.name in e and "would overlap" in e for e in result["errors"]), result["errors"]
        )
        self.assertIn("Error Log", result["message"])
        self.assertEqual(
            frappe.db.count("Error Log", {"method": "Catchup: invoices not generated"}), logged_before + 1
        )

    # ------------------------------------------------------------ the boundary against a real invoice

    def _gap_whose_one_period_ends_on(self, later_invoice_offset):
        """Covered first month, then a one-period gap; a later invoice starts `later_invoice_offset`
        days after that period's last day."""
        start = add_days(today(), -100)
        member, _schedule = self._monthly_member_since(start)
        first_end = calculate_coverage_end("Monthly", start)
        gap_start = add_days(first_end, 1)
        period_end = calculate_coverage_end("Monthly", gap_start)
        later_start = add_days(period_end, later_invoice_offset)
        self._cover(member, start, first_end)
        self._cover(member, later_start, calculate_coverage_end("Monthly", later_start))
        return member, gap_start, period_end

    def test_a_period_ending_on_the_later_invoices_first_day_is_not_billed(self):
        member, gap_start, period_end = self._gap_whose_one_period_ends_on(0)

        analysis = report.calculate_coverage_timeline(member.name)
        result = report.generate_catchup_invoices([{"member": member.name}], to_date=add_days(period_end, -1))

        self.assertEqual(
            [(c["start"], c["end"]) for c in analysis["catchup"]["conflicts"]][:1], [(gap_start, period_end)]
        )
        self.assertNotIn((gap_start, period_end), self._coverage_chain(member))
        self.assertEqual(result["generated_invoices"], [])

    def test_a_period_ending_the_day_before_the_later_invoice_is_billed(self):
        member, gap_start, period_end = self._gap_whose_one_period_ends_on(1)

        result = report.generate_catchup_invoices([{"member": member.name}], to_date=period_end)

        self.assertIn((gap_start, period_end), self._coverage_chain(member), result)
        self.assertEqual(result["errors"], [])

    # ------------------------------------------------------------ a member who leaves

    def _running_chain_from(self, start):
        """The (start, end) running periods from `start` up to and including the one that starts today or
        before today, built the way the coverage sequence is built."""
        chain, period_start = [], getdate(start)
        while period_start <= getdate(today()):
            period_end = calculate_coverage_end("Monthly", period_start)
            chain.append((period_start, period_end))
            period_start = add_days(period_end, 1)
        return chain

    def _leaving_member(self, end_date_of_period_index, days_into_it=3):
        """Billed Monthly from 100 days ago, nothing invoiced; returns the member and the chain."""
        start = add_days(today(), -100)
        member, _schedule = self._monthly_member_since(start)
        chain = self._running_chain_from(start)
        self.assertGreaterEqual(len(chain), 3, chain)
        index = end_date_of_period_index if end_date_of_period_index >= 0 else len(chain) + end_date_of_period_index
        leaving_on = add_days(chain[index][0], days_into_it)
        return member, chain, min(leaving_on, getdate(today()))

    def test_the_last_started_period_of_a_member_with_an_end_date_is_billed_in_full(self):
        """Red before: a period within a week of today was clipped to the end date."""
        member, chain, leaving_on = self._leaving_member(-1, days_into_it=0)
        frappe.db.set_value("Member", member.name, "member_end_date", leaving_on)

        result = report.generate_catchup_invoices([{"member": member.name}])

        self.assertEqual(self._coverage_chain(member), chain, result)
        self.assertEqual(chain[-1][1], calculate_coverage_end("Monthly", chain[-1][0]))
        self.assertGreaterEqual(chain[-1][1], leaving_on)

    def test_no_period_starting_after_the_end_date_is_billed(self):
        """Red before: every period up to today was billed, however long ago the member left."""
        member, chain, leaving_on = self._leaving_member(1)
        frappe.db.set_value("Member", member.name, "member_end_date", leaving_on)

        result = report.generate_catchup_invoices([{"member": member.name}])

        self.assertEqual(self._coverage_chain(member), chain[:2], result)

    def test_the_amount_of_a_period_billed_past_the_end_date_is_unchanged(self):
        member, chain, leaving_on = self._leaving_member(-1, days_into_it=0)
        frappe.db.set_value("Member", member.name, "member_end_date", leaving_on)
        dues_rate = frappe.db.get_value(
            "Membership Dues Schedule", {"member": member.name, "is_template": 0}, "dues_rate"
        )

        result = report.generate_catchup_invoices([{"member": member.name}])

        self.assertEqual({row["amount"] for row in result["generated_invoices"]}, {dues_rate})
        customer = frappe.db.get_value("Member", member.name, "customer")
        totals = frappe.get_all(
            "Sales Invoice", filters={"customer": customer, "docstatus": ["!=", 2]}, pluck="grand_total"
        )
        self.assertEqual(set(totals), {dues_rate})

    def test_a_cancelled_membership_is_billed_to_its_last_day_and_no_further(self):
        member, chain, cancelled_on = self._leaving_member(1)
        membership = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        frappe.db.set_value(
            "Membership",
            membership,
            {"cancellation_date": cancelled_on, "renewal_date": add_days(cancelled_on, 1)},
        )

        result = report.generate_catchup_invoices([{"member": member.name}])

        # #4996: up to and including the last day, no longer the whole last period
        self.assertEqual(self._coverage_chain(member), [chain[0], (chain[1][0], cancelled_on)], result)
        self.assertGreater(chain[1][1], cancelled_on, "the period runs past the cancellation date")

    def _back_after(self, days_into_the_last_period, back_on, covered_first=False):
        """A member who left in the second period, which was not billed, and came back in it."""
        member, chain, _cancelled_on = self._leaving_member(1)
        last_day = add_days(chain[1][0], days_into_the_last_period - 1)
        membership = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        frappe.db.set_value(
            "Membership",
            membership,
            {"cancellation_date": last_day, "cancellation_type": "Immediate", "status": "Cancelled"},
        )
        rejoined_on = add_days(last_day, back_on)
        self.assertLess(rejoined_on, chain[1][1], "precondition: inside the old period")
        self._submit_membership_via_template(
            member, "Monthly", "Monthly", start_date=rejoined_on, skip_schedule=True
        )
        if covered_first:
            self._cover(member, rejoined_on, calculate_coverage_end("Monthly", rejoined_on))
        result = report.generate_catchup_invoices([{"member": member.name}])
        self.assertEqual(result["errors"], [])
        again = report.generate_catchup_invoices([{"member": member.name}])
        self.assertEqual(again["generated_invoices"], [])
        amounts = {row["period"][:10]: row["amount"] for row in result["generated_invoices"]}
        return chain, last_day, rejoined_on, self._coverage_chain(member), amounts

    def test_rejoining_before_the_old_last_period_was_billed(self):
        """#4996: that period ends with the old membership, also when the member is back by then."""
        for covered_first in (False, True):
            with self.subTest(covered_first=covered_first):
                chain, last_day, back, after, amounts = self._back_after(10, 3, covered_first)
                self.assertEqual(after[:3], [chain[0], (chain[1][0], last_day), (back, after[2][1])])
                self._assert_chain_is_contiguous_and_never_overlaps(after[2:])
                self.assertLess(amounts[str(chain[1][0])], amounts[str(chain[0][0])])
                self.assertEqual(amounts.get(str(back), amounts[str(chain[0][0])]), amounts[str(chain[0][0])])

    def test_the_free_last_days_of_the_old_membership_stay_free_after_a_return(self):
        chain, _last_day, back, after, _amounts = self._back_after(2, 3)
        self.assertEqual([start for start, _end in after[:2]], [chain[0][0], back])

    def test_rejoining_inside_the_paid_period_does_not_bill_those_days_twice(self):
        member, chain, cancelled_on = self._leaving_member(1)
        membership = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        frappe.db.set_value("Membership", membership, "cancellation_date", cancelled_on)
        frappe.db.set_value("Membership", membership, "status", "Cancelled")
        report.generate_catchup_invoices([{"member": member.name}])
        billed = [chain[0], (chain[1][0], cancelled_on)]  # #4996: up to and including the last day
        self.assertEqual(self._coverage_chain(member), billed)
        rejoined_on = add_days(chain[1][0], 10)
        self._submit_membership_via_template(
            member, "Monthly", "Monthly", start_date=rejoined_on, skip_schedule=True
        )

        result = report.generate_catchup_invoices([{"member": member.name}])

        after = self._coverage_chain(member)
        self.assertEqual(after[:2], billed, result)
        self.assertEqual(after[2][0], rejoined_on, "the days without a membership are not billed")
        self._assert_chain_is_contiguous_and_never_overlaps(after[2:])

    # ------------------------------------------------------------ where the end date stops billing

    def _billed_with(self, end_date_of, status=None):
        """Catch-up for a Monthly member from 100 days ago. `end_date_of(chain)` gives the member's
        end date (or None); returns (chain, what was billed, the report row for the member)."""
        start = add_days(today(), -100)
        member, _schedule = self._monthly_member_since(start)
        chain = self._running_chain_from(start)
        end_date = end_date_of(chain)
        frappe.db.set_value("Member", member.name, "member_end_date", end_date)
        if status:
            frappe.db.set_value("Member", member.name, "status", status)
        _columns, rows = report.execute({"show_only_catchup_required": 1, "member": member.name})
        before = rows[0] if rows else None
        report.generate_catchup_invoices([{"member": member.name}])
        _columns, after = report.execute({"show_only_catchup_required": 1, "member": member.name})
        return chain, self._coverage_chain(member), before, after

    def test_an_end_date_one_day_before_a_periods_start_excludes_that_period(self):
        chain, billed, before, after = self._billed_with(lambda c: add_days(c[2][0], -1))
        self.assertEqual(billed, chain[:2])
        self.assertNotIn(str(chain[2][0]), before["catchup_periods"], "the report lists what is owed, no more")
        self.assertEqual(after, [], "the row clears when nothing is left to bill")

    def test_an_end_date_on_a_periods_first_day_includes_that_period_in_full(self):
        chain, billed, _before, _after = self._billed_with(lambda c: c[2][0])
        self.assertEqual(billed, chain[:3])

    def test_an_end_date_on_a_periods_last_day_stops_after_that_period(self):
        chain, billed, _before, _after = self._billed_with(lambda c: c[1][1])
        self.assertEqual(billed, chain[:2])

    def test_a_blank_or_future_end_date_does_not_bound_the_catchup(self):
        for name, end_of in (("blank", lambda c: None), ("future", lambda c: add_days(today(), 30))):
            with self.subTest(end_date=name):
                chain, billed, _before, _after = self._billed_with(end_of)
                self.assertEqual(billed, chain)

    def test_a_stale_end_date_from_before_the_membership_does_not_block_the_catchup(self):
        """Red before the rule: an Active member whose old end date was never cleared on re-join was
        never billed."""
        chain, billed, _before, _after = self._billed_with(lambda c: add_days(c[0][0], -40))
        self.assertEqual(billed, chain)

    def test_an_end_date_equal_to_the_start_of_the_membership_is_stale(self):
        """A same-day re-join: the end date was written on the day the new membership starts.
        Red before: it counted as a live bound and every period after the first went unbilled."""
        chain, billed, _before, _after = self._billed_with(lambda c: c[0][0])
        self.assertEqual(billed, chain)

    def test_an_end_date_one_day_after_the_start_of_the_membership_still_bounds_billing(self):
        """Control with a real row for an 'always stale' wrong fix to find."""
        chain, billed, _before, _after = self._billed_with(lambda c: add_days(c[0][0], 1))
        self.assertEqual(billed, chain[:1])

    def test_a_cancelled_newer_membership_does_not_make_the_end_date_stale(self):
        """Only a submitted membership counts as the member's current one. A newer membership that
        was submitted and then cancelled (docstatus 2) never started."""
        start = add_days(today(), -100)
        member, _schedule = self._monthly_member_since(start)
        chain = self._running_chain_from(start)
        end_date = add_days(chain[1][0], 3)
        frappe.db.set_value("Member", member.name, "member_end_date", end_date)
        older = frappe.db.get_value("Membership", {"member": member.name, "docstatus": 1}, "name")
        # Only one membership can be Active at a time, so the older one is set aside while the
        # newer one is submitted, and put back before the newer one is cancelled.
        frappe.db.set_value("Membership", older, "status", "Cancelled")
        newer = self._submit_membership_via_template(
            member, "Monthly", "Monthly", start_date=add_days(end_date, 20), skip_schedule=True
        )
        frappe.db.set_value("Membership", older, "status", "Active")
        newer.cancel()  # with the older one live again, the member's schedule is kept
        self.assertEqual(frappe.db.get_value("Membership", newer.name, "docstatus"), 2)
        self.assertEqual(frappe.db.get_value("Membership", older, "status"), "Active")

        report.generate_catchup_invoices([{"member": member.name}])

        self.assertEqual(self._coverage_chain(member), chain[:2])

    def test_a_suspended_member_with_an_end_date_is_still_billed(self):
        """The regular generator bills Suspended members; the end date written for them must not stop it."""
        chain, billed, _before, _after = self._billed_with(lambda c: add_days(c[1][0], 3), status="Suspended")
        self.assertEqual(billed, chain)
