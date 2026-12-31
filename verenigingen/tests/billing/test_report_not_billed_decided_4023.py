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


def _periods_before(start, anchor, frequency, after=None):
    """Running periods from `start` that begin before `anchor` (and after the day `after`, when given),
    rolled independently of the report."""
    count, period_start = 0, getdate(start)
    while period_start < getdate(anchor):
        if after is None or period_start > getdate(after):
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

    def _lifetime_type(self, like):
        """A copy of the type `like` with billing period Lifetime (probe shortcut: written directly)."""
        lifetime = frappe.copy_doc(frappe.get_doc("Membership Type", like))
        lifetime.membership_type_name = f"Lifetime {frappe.generate_hash(length=8)}"
        lifetime.default_for_new_members = 0
        lifetime.insert()
        frappe.db.set_value("Membership Type", lifetime.name, "billing_period", "Lifetime")
        return lifetime.name

    def _add_membership(self, membership, **values):
        """Another submitted membership of the same member (probe shortcut: no schedule hooks)."""
        other = frappe.copy_doc(frappe.get_doc("Membership", membership.name))
        other.update({"name": f"MB-{frappe.generate_hash(length=10)}", "docstatus": 1, **values})
        other.db_insert()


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


class TestLifetimeMemberIsNotListed(ReportCase):
    """A Lifetime membership is paid once (#4450): it has no past periods that were "not billed"."""

    def _imported_with_membership(self):
        start = add_days(self.today, -IMPORT_DAYS_BACK["Monthly"])
        member, membership, schedule = self._import_member("Monthly", start)
        anchor = getdate(frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date"))
        self.assertTrue(
            self._row(member, self._window_start(), show_only_not_billed=1), "precondition: listed as Monthly"
        )
        return start, member, membership, anchor

    def test_a_lifetime_member_is_not_listed_for_an_ended_earlier_term(self):
        _start, member, membership, anchor = self._imported_with_membership()
        # The schedule stands in for one made before #4450; such schedules are left as they are.
        self._add_membership(membership, status="Cancelled", cancellation_date=add_days(self.today, -100))
        lifetime = self._lifetime_type(membership.membership_type)
        frappe.db.set_value("Membership", membership.name, "membership_type", lifetime)

        self.assertEqual(len(self._row(member, self._window_start())), 1, "precondition: the report has a row")
        self.assertEqual(self._row(member, self._window_start(), show_only_not_billed=1), [])
        held_back = report.get_held_back_span(member.name)
        self.assertEqual(held_back["first_billed_period"], anchor, "nothing before the anchor is billed")
        self.assertGreater(held_back["periods"], 0, "still held back, only not listed")

    def test_a_newer_lifetime_membership_does_not_shorten_the_count(self):
        start, member, membership, anchor = self._imported_with_membership()
        self._add_membership(
            membership,
            membership_type=self._lifetime_type(membership.membership_type),
            start_date=add_days(start, 200),
            status="Active",
        )

        rows = self._row(member, self._window_start(), show_only_not_billed=1)

        self.assertTrue(rows)  # the report has one row per active membership
        expected = _periods_before(start, anchor, "Monthly")
        self.assertEqual({row["periods_not_billed"] for row in rows}, {expected})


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


class TestSharedCustomer(ReportCase):
    """Two members on one Customer: only an invoice that is the member's OWN lifts the hold-back.

    The second member is put on the first one's Customer by a direct row write (a probe shortcut for
    however a household came to share it).
    """

    SHARED_RATE = 17.5

    def _household(self, invoice_member):
        """Member A with an invoice on a Customer, member B imported years back on the same Customer.

        `invoice_member` is what A's invoice carries in Sales Invoice.member (many rows are blank).
        """
        member_a, _ms, schedule_a = self._approved_member("Monthly", add_days(self.today, -70))
        invoice = self._generate_first_invoice(schedule_a)
        frappe.db.set_value("Sales Invoice", invoice.name, "member", invoice_member(member_a))
        start = add_days(self.today, -IMPORT_DAYS_BACK["Monthly"])
        member_b, _msb, schedule_b = self._import_member("Monthly", start, customer=member_a.customer)
        frappe.db.set_value("Membership Dues Schedule", schedule_b.name, "dues_rate", self.SHARED_RATE)
        anchor = getdate(frappe.db.get_value("Membership Dues Schedule", schedule_b.name, "coverage_anchor_date"))
        self.assertTrue(getdate(invoice.custom_coverage_start_date) < anchor, "precondition: A's invoice is earlier")
        return member_a, member_b, start, anchor

    def _assert_held_back(self, member_b, start, anchor, after=None):
        held = report.get_held_back_span(member_b.name)
        expected = _periods_before(start, anchor, "Monthly", after=after)
        self.assertIsNotNone(held, "B has no invoice of its own: the periods before the anchor stay held back")
        self.assertEqual(held["periods"], expected)
        self.assertEqual(held["amount"], self.SHARED_RATE * expected)

    def test_an_invoice_with_no_member_on_a_shared_customer_is_not_proven_to_be_bs(self):
        member_a, member_b, start, anchor = self._household(lambda a: None)
        a_end = frappe.db.get_value(
            "Sales Invoice", {"customer": member_a.customer, "docstatus": 1}, "custom_coverage_end_date"
        )
        self._assert_held_back(member_b, start, anchor, after=a_end)

    def test_an_invoice_that_names_the_other_member_is_not_bs(self):
        _a, member_b, start, anchor = self._household(lambda a: a.name)
        self._assert_held_back(member_b, start, anchor)

    def test_the_generate_button_bills_b_nothing_before_the_anchor(self):
        _a, member_b, _start, anchor = self._household(lambda a: None)

        result = report.generate_catchup_invoices([{"member": member_b.name}], self._window_start(), today())

        own = frappe.get_all(
            "Sales Invoice",
            {"member": member_b.name, "docstatus": ["!=", 2]},
            ["custom_coverage_start_date as start"],
        )
        for row in own:
            self.assertGreaterEqual(getdate(row.start), anchor, (row, result))

    def test_an_invoice_that_names_b_lifts_the_hold_back(self):
        """Control: B's OWN earlier invoice (member = B) means B's chain is not new."""
        member_a, member_b, _start, _anchor = self._household(lambda a: None)
        invoice = frappe.get_all("Sales Invoice", {"customer": member_a.customer}, pluck="name")[0]
        frappe.db.set_value("Sales Invoice", invoice, "member", member_b.name)

        self.assertIsNone(report.get_held_back_span(member_b.name))

    def test_a_customer_used_by_one_member_keeps_its_rule(self):
        """Control: B alone on a Customer; an earlier invoice with a blank member is B's."""
        member, _ms, schedule = self._approved_member("Monthly", add_days(self.today, -70))
        invoice = self._generate_first_invoice(schedule)
        frappe.db.set_value("Sales Invoice", invoice.name, "member", None)
        frappe.db.set_value(
            "Membership Dues Schedule", schedule.name, "coverage_anchor_date", add_days(self.today, -10)
        )

        self.assertIsNone(report.get_held_back_span(member.name))


class TestAnchorInTheFuture(ReportCase):
    def test_an_anchor_ahead_of_today_still_stops_billing_before_it(self):
        """The anchor is "never bill before this date" whether or not it is reached yet; the unbilled
        past (up to today, not the wait until the anchor) is listed."""
        start, member, schedule, _anchor = self._imported_monthly()
        ahead = add_days(self.today, 30)
        frappe.db.set_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date", ahead)

        held = report.get_held_back_span(member.name)

        self.assertEqual(getdate(held["first_billed_period"]), ahead)
        self.assertEqual(held["periods"], _periods_before(start, self.today, "Monthly"))
        self.assertEqual(len(self._row(member, self._window_start(), show_only_not_billed=1)), 1)

    def test_an_anchor_of_today_is_still_listed(self):
        """Control: the boundary is inclusive, so the check cannot be an always-None."""
        _start, member, schedule, _anchor = self._imported_monthly()
        frappe.db.set_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date", self.today)

        self.assertIsNotNone(report.get_held_back_span(member.name))
