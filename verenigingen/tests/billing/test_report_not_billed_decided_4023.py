"""The coverage report and its "generate" button respect the anchor (#4023).

A member with no invoice before the schedule's anchor is not offered, and cannot be billed for,
the periods before it; the report lists them as one "not billed, decided" line and in a filter.
Derived live from the anchor and the membership: nothing is stored.
"""

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.services.billing.billing_period_calculator import calculate_coverage_end
from verenigingen.tests.billing.test_first_invoice_coverage_4023 import (
    DAYS_BACK,
    IMPORT_DAYS_BACK,
    FirstInvoiceCase,
)
from verenigingen.tests.integration.test_fixed_date_billing_3450 import FixedDateCase
from verenigingen.tests.support.verenigingen_settings import pin_setting
from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
    membership_dues_coverage_analysis as report,
)

RATE = 12.0


def _periods_before(start, anchor, frequency):
    """Running periods from `start` that begin before `anchor`, rolled independently of the report."""
    count, period_start = 0, getdate(start)
    while period_start < getdate(anchor):
        count += 1
        period_start = add_days(calculate_coverage_end(frequency, period_start), 1)
    return count


def _pin_book_year(case):
    for field, value in (
        ("book_year_start_month", 1),
        ("book_year_start_day", 1),
        ("book_year_end_month", 12),
        ("book_year_end_day", 31),
    ):
        pin_setting(case, field, value)


class ReportCase(FirstInvoiceCase):
    def setUp(self):
        super().setUp()
        _pin_book_year(self)

    def _invoices(self, member):
        customer = frappe.db.get_value("Member", member.name, "customer")
        return frappe.get_all(
            "Sales Invoice",
            {"customer": customer, "docstatus": ["!=", 2], "custom_coverage_start_date": ["is", "set"]},
            ["custom_coverage_start_date as start", "custom_coverage_end_date as end"],
            order_by="custom_coverage_start_date asc",
        )

    def _row(self, member, start, **filters):
        _columns, data = report.execute(
            {"member": member.name, "from_date": start, "to_date": today(), **filters}
        )
        return [row for row in data if row["member"] == member.name]

    def _window_start(self):
        """The report refuses a window over 1825 days; the held-back span does not depend on the window."""
        return add_days(self.today, -400)

    def _imported_monthly(self):
        start = add_days(self.today, -IMPORT_DAYS_BACK["Monthly"])
        member, _membership, schedule = self._import_member("Monthly", start)
        anchor = getdate(frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date"))
        return start, member, schedule, anchor


class TestImportedMemberInTheReport(ReportCase):
    def test_the_report_lists_the_decided_periods_in_one_line_and_a_filter(self):
        start, member, _schedule, anchor = self._imported_monthly()
        expected = _periods_before(start, anchor, "Monthly")
        self.assertGreater(expected, 12, "precondition: the import is years back")

        rows = self._row(member, self._window_start(), show_only_not_billed=1)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["periods_not_billed"], expected)
        self.assertEqual(getdate(row["first_billed_period"]), anchor)
        self.assertEqual(row["not_billed_amount"], RATE * expected)
        self.assertIn("Not billed (decided)", row["catchup_periods"])
        self.assertIn(str(start), row["catchup_periods"])
        # what is still offered starts at the anchor, on the member's own grid
        self.assertTrue(row["catchup_periods"].startswith(str(anchor)), row["catchup_periods"])

    def test_the_filter_leaves_out_a_member_whose_periods_are_all_billed(self):
        member, _membership, _schedule = self._approved_member("Monthly", add_days(self.today, -70))

        self.assertEqual(self._row(member, add_days(self.today, -70), show_only_not_billed=1), [])
        row = self._row(member, add_days(self.today, -70))[0]
        self.assertEqual(row["periods_not_billed"], 0)
        self.assertEqual(row["catchup_required"], 1)

    def test_the_generate_button_bills_nothing_before_the_anchor(self):
        _start, member, _schedule, anchor = self._imported_monthly()

        result = report.generate_catchup_invoices(
            [{"member": member.name}], self._window_start(), today()
        )

        self.assertEqual(result["errors"], [], result)
        starts = [getdate(i.start) for i in self._invoices(member)]
        self.assertTrue(starts, "the period from the anchor on is still offered")
        self.assertEqual(min(starts), anchor)
        self.assertEqual(len(starts), len(set(starts)))

    def test_regular_run_then_catch_up_agree(self):
        _start, member, schedule, anchor = self._imported_monthly()
        regular = self._generate_first_invoice(schedule)

        report.generate_catchup_invoices([{"member": member.name}], self._window_start(), today())

        starts = [getdate(i.start) for i in self._invoices(member)]
        self.assertEqual(starts[0], getdate(regular.custom_coverage_start_date))
        self.assertEqual(starts[0], anchor)
        self.assertEqual(len(starts), len(set(starts)), "no period is billed twice")

    def test_catch_up_then_regular_run_agree(self):
        _start, member, schedule, anchor = self._imported_monthly()

        report.generate_catchup_invoices([{"member": member.name}], self._window_start(), today())
        schedule.reload()
        regular = schedule.generate_invoice(force=False)

        invoices = self._invoices(member)
        self.assertEqual(getdate(invoices[0].start), anchor)
        for previous, current in zip(invoices, invoices[1:]):
            self.assertEqual(getdate(current.start), add_days(getdate(previous.end), 1), invoices)
        self.assertIsNotNone(regular, "the regular run bills the period after the catch-up's")
        self.assertEqual(getdate(invoices[-1].start), getdate(regular.custom_coverage_start_date))


class TestApprovedMemberKeepsItsCatchUp(ReportCase):
    """An approved member with a late first invoice is billed from the membership start, in either order."""

    def _assert_one_unbroken_chain(self, member, start):
        invoices = self._invoices(member)
        self.assertEqual(getdate(invoices[0].start), start)
        for previous, current in zip(invoices, invoices[1:]):
            self.assertEqual(getdate(current.start), add_days(getdate(previous.end), 1), invoices)

    def test_regular_run_then_catch_up(self):
        start = add_days(self.today, -70)
        member, _membership, schedule = self._approved_member("Monthly", start)
        self._generate_first_invoice(schedule)

        report.generate_catchup_invoices([{"member": member.name}], start, today())

        self._assert_one_unbroken_chain(member, start)
        self.assertGreater(len(self._invoices(member)), 1)

    def test_catch_up_then_regular_run(self):
        start = add_days(self.today, -70)
        member, _membership, schedule = self._approved_member("Monthly", start)

        report.generate_catchup_invoices([{"member": member.name}], start, today())
        schedule.reload()
        schedule.generate_invoice(force=False)

        self._assert_one_unbroken_chain(member, start)

    def test_a_rejoiner_is_not_held_back(self):
        """A rejoin anchors the schedule at the new membership's start: no period lies before it."""
        start = add_days(self.today, -DAYS_BACK["Monthly"] - 30)
        member, _membership, schedule = self._approved_member("Monthly", start)
        frappe.db.set_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date", start)

        row = self._row(member, start, show_only_catchup_required=1)[0]

        self.assertEqual(row["periods_not_billed"], 0)
        self.assertEqual(self._row(member, start, show_only_not_billed=1), [])
        self.assertEqual(row["catchup_required"], 1, "a rejoiner's own periods are still offered")


class TestFixedDatePlanIsNotListed(FixedDateCase):
    def test_a_member_waiting_for_a_fixed_date_is_not_on_the_list(self):
        _pin_book_year(self)
        anchor = self._anchor_in(30)
        door, template = self._fixed_door(anchor)
        _application, result = self._apply_and_approve(door, template, create_invoice=False)
        member = result["member"] if isinstance(result, dict) and "member" in result else None
        member = member or frappe.db.get_value(
            "Membership Dues Schedule", {"coverage_anchor_date": anchor, "is_template": 0}, "member"
        )
        self.assertEqual(
            getdate(self._fixed_schedule(member).coverage_anchor_date), anchor, "precondition: it is anchored"
        )

        _columns, data = report.execute({"member": member, "show_only_not_billed": 1})
        _columns, everyone = report.execute({"member": member})

        self.assertEqual(data, [])
        self.assertEqual([r["periods_not_billed"] for r in everyone], [0])
