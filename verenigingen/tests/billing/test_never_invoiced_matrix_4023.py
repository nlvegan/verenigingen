"""Every past period of a member is billed or on the treasurer's list, by every route (#4023).

Nine member situations x three routes: the report row (the list), the daily generation and the
generate button. Each situation is built fresh per route; the checks are derived from the fixture's own
dates. The daily route is run as many times as it takes (the scheduler's due check, then the generation),
moving `next_invoice_date`, and afterwards every past period is billed or on the list, like the button's. Each test prints one `MATRIX|` line (first and last period billed, number of invoices, listed or
not) so the table can be read from the run.

Probe shortcuts: an anchor, a coverage date or an invoice's `member` is written directly where the
situation (not the way it arose) is what is under test.
"""

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.patches.v2_2 import anchor_uninvoiced_schedules_at_current_period_4023 as patch
from verenigingen.services.billing.billing_period_calculator import calculate_coverage_end
from verenigingen.services.billing.coverage_calculator import CoverageCalculator
from verenigingen.tests.billing.test_never_invoiced_rule_4023 import (
    SIGN,
    WINDOW_BACK,
    _Case4023r,
    _starts_before_4023r,
)
from verenigingen.tests.support.verenigingen_settings import pinned_setting
from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
    membership_dues_coverage_analysis as report,
)

SCENARIOS_4023M = (
    "never invoiced",
    "invoiced, up to date",
    "invoiced, with a gap",
    "future anchor",
    "draft only",
    "shared, attributable",
    "shared, not attributable",
    "approval draft",
    "invoiced, with a gap, future anchor",
)
DAILY_RUNS_4023M = 40
# Cells where a draft's period is taken (it is neither billed nor on the list): the approval invoice of a
# member without an anchor. In "draft only" the patch anchored the member, so the draft's period is listed.
DRAFT_TAKES_ITS_PERIOD_4023M = ("approval draft",)


class _Matrix4023m(_Case4023r):
    def _start_4023n(self):
        return add_days(self.today, -(WINDOW_BACK - 5))

    def _build_4023n(self, scenario):
        """-> (member, schedule, start)"""
        start = self._start_4023n()
        if scenario == "never invoiced":
            member, _ms, schedule = self._import_member(SIGN, start)
        elif scenario == "invoiced, up to date":
            start = add_days(self.today, -70)
            member, _ms, schedule = self._approved_member(SIGN, start)
            report.generate_catchup_invoices([{"member": member.name}], start, today())
        elif scenario == "invoiced, with a gap":
            member, _ms, schedule = self._approved_member(SIGN, start)
            self._bill_4023r(schedule, member, start, calculate_coverage_end(SIGN, start))
        elif scenario == "future anchor":
            member, _ms, schedule = self._import_member(SIGN, start)
            frappe.db.set_value(
                "Membership Dues Schedule", schedule.name, "coverage_anchor_date", add_days(self.today, 40)
            )
        elif scenario == "draft only":
            member, _ms, schedule = self._approved_member(SIGN, start)
            with pinned_setting("auto_submit_membership_invoices", 0):
                self._bill_4023r(schedule, member, start, calculate_coverage_end(SIGN, start))
            patch.execute()
        elif scenario == "shared, attributable":
            other, _ms, _s = self._import_member(SIGN, start)
            member, _ms, schedule = self._import_member(SIGN, start, customer=other.customer)
            invoice = self._bill_4023r(schedule, member, start, calculate_coverage_end(SIGN, start))
            frappe.db.set_value("Sales Invoice", invoice.name, "member", member.name)
        elif scenario == "approval draft":
            start = add_days(self.today, -70)
            member, _ms, schedule = self._approved_member(SIGN, start)
            with pinned_setting("auto_submit_membership_invoices", 0):
                self._bill_4023r(schedule, member, start, calculate_coverage_end(SIGN, start))
        elif scenario == "invoiced, with a gap, future anchor":
            member, _ms, schedule = self._import_member(SIGN, start)
            self._bill_4023r(schedule, member, start, calculate_coverage_end(SIGN, start))
            frappe.db.set_value(
                "Membership Dues Schedule", schedule.name, "coverage_anchor_date", add_days(self.today, 40)
            )
        else:  # shared, not attributable
            other, _ms, schedule_a = self._import_member(SIGN, start)
            member, _ms, schedule = self._import_member(SIGN, start, customer=other.customer)
            first = start
            for _ in range(3):
                end = calculate_coverage_end(SIGN, first)
                invoice = self._bill_4023r(schedule_a, other, first, end)
                frappe.db.set_value("Sales Invoice", invoice.name, "member", None)
                first = add_days(end, 1)
        member.reload()
        return member, schedule, start

    def _snapshot_4023n(self, member):
        customer = frappe.db.get_value("Member", member.name, "customer")
        return {i.name: i for i in self._live_invoices_4023r(customer)}, customer

    def _report_4023n(self, scenario, route, member, before, customer, listed_periods, listed):
        after = self._live_invoices_4023r(customer)
        new = [i for i in after if i.name not in before]
        first = min((getdate(i.start) for i in new), default=None)
        last = max((getdate(i.end) for i in new), default=None)
        print(f"MATRIX|{scenario}|{route}|first={first}|last={last}|invoices={len(new)}|listed={listed}|periods_listed={listed_periods}")
        return new, after

    def _offered_4023n(self, member, start):
        """[(start, end)] the report's catch-up offers the treasurer for this member."""
        analysis = report.calculate_coverage_timeline(
            member.name, min(start, add_days(self.today, -WINDOW_BACK)), today()
        )
        return [(getdate(p["start"]), getdate(p["end"])) for p in analysis["catchup"]["periods"]]

    def _accounted_4023n(self, scenario, start, after, listed_periods, offered=()):
        """Past periods (start before today) that are billed by some invoice or counted on the list.

        `offered` (daily route only): a past period that is still unbilled but is offered by the report's
        catch-up stands on the treasurer's list too; the daily run does not take it (the anchor floors it)
        and the button does. It is counted here as listed, and printed, so the cell says so."""
        past = _starts_before_4023r(start, self.today)
        # a draft is not a bill: its period is on the list while it is a draft, unless it holds the period
        # of a member who has no anchor (then no list can carry it and the draft stands for it)
        taken = (0, 1) if scenario in DRAFT_TAKES_ITS_PERIOD_4023M else (1,)
        billed = [
            p
            for p in past
            if any(i.docstatus in taken and getdate(i.start) <= p <= getdate(i.end) for i in after)
        ]
        waiting = [p for p in past if p not in billed and any(a <= p <= b for a, b in offered)]
        if waiting:
            print(f"MATRIX|{scenario}|offered by the catch-up, not billed|{len(waiting)}")
        return len(past), len(billed), listed_periods + len(waiting)

    def _daily_runs_4023n(self, scenario, schedule):
        """What the scheduler does, repeated until it has nothing more to bill; the number of runs.

        The harness has no clock, so the day stays and the date the run keys on is moved: before each pass
        the schedule is made due today, and the due check of the bulk run decides whether to generate.
        """
        keep_drafts = scenario in DRAFT_TAKES_ITS_PERIOD_4023M
        with pinned_setting("auto_submit_membership_invoices", 0 if keep_drafts else 1):
            for runs in range(DAILY_RUNS_4023M):
                frappe.db.set_value("Membership Dues Schedule", schedule.name, "next_invoice_date", self.today)
                schedule.reload()
                cutoff = CoverageCalculator(schedule).calculate_cutoff_date_for_period()
                if not schedule.should_generate_for_cutoff_period(cutoff):
                    return runs
                try:
                    invoice = schedule.generate_invoice(force=False)
                except frappe.ValidationError as refusal:
                    print(f"MATRIX|{scenario}|daily|run {runs} refused: {refusal}")
                    return runs
                if invoice is None:
                    return runs
        self.fail(f"{scenario}: the daily run was still generating after {DAILY_RUNS_4023M} runs")

    def _list_4023n(self, member, start):
        rows = self._row(member, min(start, add_days(self.today, -WINDOW_BACK)), show_only_not_billed=1)
        return (rows[0]["periods_not_billed"] if rows else 0), bool(rows)


def _make_tests_4023n():
    for scenario in SCENARIOS_4023M:
        key = scenario.replace(",", "").replace(" ", "_")

        def row_test(self, scenario=scenario):
            member, _schedule, start = self._build_4023n(scenario)
            before, customer = self._snapshot_4023n(member)
            periods, listed = self._list_4023n(member, start)
            self._report_4023n(scenario, "list row", member, before, customer, periods, listed)
            if scenario in (
                "never invoiced",
                "future anchor",
                "draft only",
                "shared, not attributable",
                "invoiced, with a gap, future anchor",
            ):
                self.assertTrue(listed, scenario)
            if scenario in ("invoiced, up to date", "invoiced, with a gap", "shared, attributable", "approval draft"):
                self.assertFalse(listed, scenario)

        def daily_test(self, scenario=scenario):
            member, schedule, start = self._build_4023n(scenario)
            before, customer = self._snapshot_4023n(member)
            anchor = frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")
            self._daily_runs_4023n(scenario, schedule)
            periods, listed = self._list_4023n(member, start)
            new, after = self._report_4023n(scenario, "daily", member, before, customer, periods, listed)
            self._assert_no_overlap_4023r(customer)
            if anchor:
                self.assertEqual(
                    [i for i in new if getdate(i.start) < getdate(anchor)], [], "billed before the anchor"
                )
            offered = self._offered_4023n(member, start)
            total, billed, listed_count = self._accounted_4023n(scenario, start, after, periods, offered)
            self.assertEqual(
                total, billed + listed_count, f"{scenario}: a period is neither billed nor listed (daily)"
            )

        def button_test(self, scenario=scenario):
            member, _schedule, start = self._build_4023n(scenario)
            before, customer = self._snapshot_4023n(member)
            periods, listed = self._list_4023n(member, start)
            report.generate_catchup_invoices(
                [{"member": member.name}], min(start, add_days(self.today, -WINDOW_BACK)), today()
            )
            _new, after = self._report_4023n(scenario, "button", member, before, customer, periods, listed)
            self._assert_no_overlap_4023r(customer)
            total, billed, listed_count = self._accounted_4023n(scenario, start, after, periods)
            self.assertEqual(
                total, billed + listed_count, f"{scenario}: a period is neither billed nor listed"
            )

        setattr(_Matrix4023m, f"test_{key}_list_row", row_test)
        setattr(_Matrix4023m, f"test_{key}_daily_generation", daily_test)
        setattr(_Matrix4023m, f"test_{key}_button", button_test)


_make_tests_4023n()
TestMatrix4023m = _Matrix4023m
del _Matrix4023m
