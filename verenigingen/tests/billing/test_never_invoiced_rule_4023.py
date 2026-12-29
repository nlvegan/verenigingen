"""Members who were never invoiced are not billed for the past; the treasurer sees them on a list (#4023).

Review round on the first slice. Each class drives one finding through the real entry points: the data
patch, the coverage report (the treasurer's list) and its generate button.

Probe shortcuts (stated, as the harness asks): an anchor, a coverage date or an invoice's `member` is
written with `db.set_value` where the test is about what the code does with that state, not about how
the state arose.
"""

import MySQLdb

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.patches.v2_2 import anchor_uninvoiced_schedules_at_current_period_4023 as patch
from verenigingen.services.billing.billing_period_calculator import calculate_coverage_end
from verenigingen.services.billing.coverage_calculator import calculate_coverage_for_payment_date
from verenigingen.services.billing.invoice_generator import InvoiceGenerator
from verenigingen.tests.billing.test_first_invoice_coverage_4023 import DAYS_BACK, IMPORT_DAYS_BACK
from verenigingen.tests.billing.test_report_not_billed_decided_4023 import RATE, ReportCase
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.support.verenigingen_settings import pin_setting, pinned_setting
from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
    membership_dues_coverage_analysis as report,
)

SIGN = "Monthly"
WINDOW_BACK = 400


def _grid_4023r(start, frequency=SIGN):
    """Period starts of the running grid from `start`, rolled here independently of the code under test."""
    period_start = getdate(start)
    while True:
        yield period_start
        period_start = add_days(calculate_coverage_end(frequency, period_start), 1)


def _starts_before_4023r(start, cutoff, after=None):
    """Grid periods that begin before `cutoff` (and after the day `after`, when given)."""
    out = []
    for period_start in _grid_4023r(start):
        if period_start >= getdate(cutoff):
            return out
        if after is None or period_start > getdate(after):
            out.append(period_start)


class _Case4023r(ReportCase):
    def _window_4023r(self):
        return add_days(self.today, -WINDOW_BACK)

    def _live_invoices_4023r(self, customer):
        return frappe.get_all(
            "Sales Invoice",
            {"customer": customer, "docstatus": ["!=", 2], "custom_coverage_start_date": ["is", "set"]},
            ["name", "docstatus", "custom_coverage_start_date as start", "custom_coverage_end_date as end"],
            order_by="custom_coverage_start_date asc",
        )

    def _bill_4023r(self, schedule, member, start, end):
        # A period far before the anchor is logged as an anchor violation: that is the situation built here.
        self.expectErrorLog("Period Anchor Violation")
        invoice = InvoiceGenerator(schedule).generate_invoice(
            coverage_start=start, coverage_end=end, member_doc=member
        )
        self.assertTrue(invoice.success, invoice.error_message)
        self.track_doc("Sales Invoice", invoice.data.name)
        return invoice.data

    def _assert_no_overlap_4023r(self, customer):
        rows = self._live_invoices_4023r(customer)
        for earlier, later in zip(rows, rows[1:]):
            self.assertLess(getdate(earlier.end), getdate(later.start), f"double billing: {rows}")


class TestFutureAnchor4023r(_Case4023r):
    """A member whose anchor is still ahead is not billed before it, by ANY route, and the past is listed."""

    def _waiting_4023n(self, days_ahead=40, start_back=WINDOW_BACK - 5):
        start = add_days(self.today, -start_back)
        member, _ms, schedule = self._import_member(SIGN, start)
        anchor = add_days(self.today, days_ahead)
        frappe.db.set_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date", anchor)
        return start, member, schedule, anchor

    def test_the_button_bills_nothing_before_a_future_anchor(self):
        start, member, _schedule, anchor = self._waiting_4023n()

        report.generate_catchup_invoices([{"member": member.name}], start, today())

        customer = frappe.db.get_value("Member", member.name, "customer")
        before = [i for i in self._live_invoices_4023r(customer) if getdate(i.start) < anchor]
        self.assertEqual(before, [], "nothing may be billed before the anchor")

    def test_the_list_shows_the_past_periods_not_the_wait_until_the_anchor(self):
        start, member, _schedule, anchor = self._waiting_4023n()
        expected = len(_starts_before_4023r(start, self.today))
        self.assertGreater(expected, 10, "precondition: the past is a year back")

        rows = self._row(member, start, show_only_not_billed=1)

        self.assertEqual(len(rows), 1, "unbilled past periods must be listed although the anchor is ahead")
        self.assertEqual(rows[0]["periods_not_billed"], expected)
        self.assertEqual(rows[0]["not_billed_amount"], RATE * expected)
        self.assertEqual(getdate(rows[0]["first_billed_period"]), anchor)

    def test_a_membership_that_started_today_has_nothing_to_list_but_is_still_not_billed_early(self):
        member, _ms, schedule = self._approved_member(SIGN, self.today)
        frappe.db.set_value(
            "Membership Dues Schedule", schedule.name, "coverage_anchor_date", add_days(self.today, 40)
        )
        anchor = add_days(self.today, 40)

        report.generate_catchup_invoices([{"member": member.name}], add_days(self.today, -1), today())

        customer = frappe.db.get_value("Member", member.name, "customer")
        self.assertEqual([i for i in self._live_invoices_4023r(customer) if getdate(i.start) < anchor], [])
        self.assertEqual(self._row(member, add_days(self.today, -1), show_only_not_billed=1), [])

    def test_a_future_anchor_with_an_own_invoice_still_stops_the_button_and_lists_the_gap(self):
        """The member's own first period is billed; every other past period is held back by the anchor
        ahead and so is on the list (it used to be neither billed nor listed: 0 periods, not listed)."""
        start, member, schedule, anchor = self._waiting_4023n()
        first_end = calculate_coverage_end(SIGN, start)
        self._bill_4023r(schedule, member, start, first_end)

        report.generate_catchup_invoices([{"member": member.name}], start, today())

        customer = frappe.db.get_value("Member", member.name, "customer")
        later = [i for i in self._live_invoices_4023r(customer) if getdate(i.start) > getdate(first_end)]
        self.assertEqual([i for i in later if getdate(i.start) < anchor], [])
        expected = len(_starts_before_4023r(start, self.today)) - 1
        self.assertGreater(expected, 10, "precondition: the gap is a year long")
        rows = self._row(member, start, show_only_not_billed=1)
        self.assertEqual(len(rows), 1, "the unbilled past of an invoiced member is listed too")
        self.assertEqual(rows[0]["periods_not_billed"], expected)
        self.assertEqual(rows[0]["not_billed_amount"], RATE * expected)
        self.assertEqual(getdate(rows[0]["first_billed_period"]), anchor)

    def test_an_own_invoice_and_an_anchor_that_is_reached_lists_nothing(self):
        """Control: the same member once the anchor has come is an ordinary invoiced member."""
        start, member, schedule, _anchor = self._waiting_4023n(days_ahead=0)
        self._bill_4023r(schedule, member, start, calculate_coverage_end(SIGN, start))

        self.assertIsNone(report.get_held_back_span(member.name))
        self.assertEqual(self._row(member, start, show_only_not_billed=1), [])

    def test_an_own_invoice_that_covers_the_whole_past_lists_nothing(self):
        """Control: with every past period billed there is nothing to list although the anchor is ahead."""
        start, member, schedule, _anchor = self._waiting_4023n(start_back=40)
        first = start
        while first < self.today:
            end = calculate_coverage_end(SIGN, first)
            self._bill_4023r(schedule, member, first, end)
            first = add_days(end, 1)

        self.assertEqual(self._row(member, start, show_only_not_billed=1), [])

    def test_the_daily_run_bills_nothing_before_a_future_anchor(self):
        _start_4023n, member, schedule, anchor = self._waiting_4023n()
        schedule.reload()

        try:
            schedule.generate_invoice(force=True)
        except frappe.ValidationError:
            pass

        customer = frappe.db.get_value("Member", member.name, "customer")
        self.assertEqual([i for i in self._live_invoices_4023r(customer) if getdate(i.start) < anchor], [])

    def test_a_reached_anchor_is_unchanged(self):
        """Control: with the anchor today the old behaviour stays (clamp from the anchor, list the rest)."""
        start, member, schedule, _anchor_4023n = self._waiting_4023n(days_ahead=0)
        expected = len(_starts_before_4023r(start, self.today))

        rows = self._row(member, start, show_only_not_billed=1)

        self.assertEqual(rows[0]["periods_not_billed"], expected)


class TestSharedCustomerNotAttributable4023r(_Case4023r):
    """Invoices that name no member, on a customer two members share: both stay listed, with a TRUE row."""

    def _household_4023n(self):
        start = add_days(self.today, -IMPORT_DAYS_BACK[SIGN])
        member_a, _msa, schedule_a = self._import_member(SIGN, start)
        member_b, _msb, schedule_b = self._import_member(SIGN, start, customer=member_a.customer)
        frappe.db.set_value("Membership Dues Schedule", schedule_b.name, "dues_rate", 17.5)
        grid = list(_starts_before_4023r(start, add_days(start, 5 * 31 * 3)))
        billed = []
        for first in grid[:3]:
            end = calculate_coverage_end(SIGN, first)
            invoice = self._bill_4023r(schedule_a, member_a, first, end)
            frappe.db.set_value("Sales Invoice", invoice.name, "member", None)
            billed.append((first, getdate(end)))
        return start, member_a, member_b, billed

    def _expected_4023n(self, start, schedule_name, last_end):
        anchor = getdate(frappe.db.get_value("Membership Dues Schedule", schedule_name, "coverage_anchor_date"))
        return len(_starts_before_4023r(start, anchor, after=last_end))

    def test_both_rows_count_only_the_periods_after_the_unattributed_invoices(self):
        start, member_a, member_b, billed = self._household_4023n()
        last_end = billed[-1][1]

        for member in (member_a, member_b):
            schedule = frappe.db.get_value("Membership Dues Schedule", {"member": member.name, "is_template": 0})
            expected = self._expected_4023n(start, schedule, last_end)
            rows = self._row(member, self._window_4023r(), show_only_not_billed=1)
            self.assertEqual(len(rows), 1, f"{member.name} must stay on the list")
            self.assertEqual(rows[0]["periods_not_billed"], expected, member.name)
            rate = frappe.db.get_value("Membership Dues Schedule", schedule, "dues_rate")
            self.assertEqual(rows[0]["not_billed_amount"], rate * expected)

    def test_the_row_says_that_invoices_without_a_member_name_need_checking(self):
        start, _a, member_b, billed = self._household_4023n()

        row = self._row(member_b, self._window_4023r(), show_only_not_billed=1)[0]

        text = row["catchup_periods"]
        self.assertIn("without a member name", text)
        self.assertIn(str(billed[0][0]), text)
        self.assertIn(str(billed[-1][1]), text)

    def test_a_member_with_nothing_left_to_count_stays_listed(self):
        """Control for 'nothing may be silently missed': the unattributed invoices cover EVERY past period."""
        start, _a, member_b, _billed = self._household_4023n()
        schedule = frappe.db.get_value("Membership Dues Schedule", {"member": member_b.name, "is_template": 0})
        anchor = getdate(frappe.db.get_value("Membership Dues Schedule", schedule, "coverage_anchor_date"))
        invoices = frappe.get_all("Sales Invoice", {"customer": member_b.customer, "docstatus": 1}, pluck="name")
        frappe.db.set_value("Sales Invoice", invoices[0], "custom_coverage_end_date", anchor)

        rows = self._row(member_b, self._window_4023r(), show_only_not_billed=1)

        self.assertEqual(len(rows), 1, "listed, with the instruction to check")
        self.assertEqual(rows[0]["periods_not_billed"], 0)
        self.assertIn("without a member name", rows[0]["catchup_periods"])


class TestDraftFirstInvoice4023r(_Case4023r):
    """A draft is not a bill: the member is anchored AND listed, and submitting the draft later is safe."""

    def _draft_member_4023n(self, start_back=WINDOW_BACK - 5):
        start = add_days(self.today, -start_back)
        member, _ms, schedule = self._approved_member(SIGN, start)
        with pinned_setting("auto_submit_membership_invoices", 0):
            draft = self._bill_4023r(schedule, member, start, calculate_coverage_end(SIGN, start))
        self.assertEqual(draft.docstatus, 0, "precondition: the first invoice is a draft")
        return start, member, schedule, draft

    def _anchor_4023n(self, schedule):
        value = frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")
        return getdate(value) if value else None

    def test_a_draft_only_member_is_anchored_and_listed(self):
        start, member, schedule, _draft = self._draft_member_4023n()

        patch.execute()

        anchor = self._anchor_4023n(schedule)
        self.assertIsNotNone(anchor)
        rows = self._row(member, start, show_only_not_billed=1)
        self.assertEqual(len(rows), 1, "anchored by the patch, so it must be on the list")
        self.assertEqual(rows[0]["periods_not_billed"], len(_starts_before_4023r(start, anchor)))

    def test_draft_then_button_then_submit_double_bills_nothing_and_loses_nothing(self):
        start, member, schedule, draft = self._draft_member_4023n()
        patch.execute()
        anchor = self._anchor_4023n(schedule)
        customer = frappe.db.get_value("Member", member.name, "customer")
        anchor_end = calculate_coverage_end(SIGN, anchor)
        with pinned_setting("auto_submit_membership_invoices", 0):
            on_anchor = self._bill_4023r(schedule, member, anchor, anchor_end)

        report.generate_catchup_invoices([{"member": member.name}], start, today())
        for name in (draft.name, on_anchor.name):
            frappe.get_doc("Sales Invoice", name).submit()
        self._assert_no_overlap_4023r(customer)
        report.generate_catchup_invoices([{"member": member.name}], start, today())

        self._assert_no_overlap_4023r(customer)
        covering_anchor = [i for i in self._live_invoices_4023r(customer) if getdate(i.start) == anchor]
        self.assertEqual(len(covering_anchor), 1, "the anchor period is billed once")
        self.assertEqual(self._row(member, start, show_only_not_billed=1), [], "now an invoiced member")
        starts = [getdate(i.start) for i in self._live_invoices_4023r(customer)]
        self.assertEqual(starts, sorted(set(starts)))


class TestPatchWriteErrors4023r(_Case4023r):
    """A write error fails the patch (all or nothing, as Frappe rolls a failed patch back); a lock error stops it at once."""

    def _legacy_4023n(self):
        return self._approved_member(SIGN, add_days(self.today, -WINDOW_BACK))

    def _anchor_4023n(self, schedule):
        return frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")

    def _run_with_failing_rows_4023n(self, *bad):
        """Run the patch the way Frappe runs one, with a write error injected for each of `bad`:
        in one transaction that is rolled back when the patch raises (a savepoint stands in for the whole
        transaction, which a test cannot roll back). -> (error raised, times fired)."""
        error = None
        names = [row.name for row in bad]
        savepoint = "patch_run_4023n"
        frappe.db.savepoint(savepoint)
        with driver_fault(
            1064,
            error_class=MySQLdb.ProgrammingError,
            message="injected ordinary error",
            predicate=lambda text, args: "`tabMembership Dues Schedule`" in text
            and any(name in str(args) for name in names),
            write_only=True,
            persistent=True,
        ) as fired:
            try:
                patch.execute()
            except Exception as e:  # swallow-ok: the raise is what is under test
                error = e
        if error:
            frappe.db.rollback(save_point=savepoint)  # execute_patch: "except Exception: frappe.db.rollback()"
        return error, fired

    def test_an_ordinary_write_error_fails_the_patch_and_the_rollback_keeps_nothing_of_the_run(self):
        _m, _ms, bad = self._legacy_4023n()
        _m, _ms, also_bad = self._legacy_4023n()
        _m, _ms, good = self._legacy_4023n()

        error, fired = self._run_with_failing_rows_4023n(bad, also_bad)

        self.assertTrue(fired, "the write error never fired")
        self.assertIsNotNone(error, "a row that could not be anchored must fail the migrate")
        text = str(error)
        self.assertIn(bad.name, text)
        self.assertIn(also_bad.name, text, "every failing row is named, not only the first")
        self.assertNotIn(good.name, text)
        self.assertIn("injected ordinary error", text, "the reason is in the message")
        self.assertIn("Coverage Anchor Date", text, "the message says how to set the anchor by hand")
        self.assertIsNone(self._anchor_4023n(bad), "a write error must not move the member's period grid")
        self.assertIsNone(
            self._anchor_4023n(good), "all or nothing: the rollback takes the anchors of the run with it"
        )

    def test_a_failed_run_is_redone_in_full_and_an_anchor_set_by_hand_is_kept(self):
        _m, _ms, bad = self._legacy_4023n()
        _m, _ms, good = self._legacy_4023n()
        error, _fired = self._run_with_failing_rows_4023n(bad)
        self.assertIn(bad.name, str(error), "precondition: the first run failed on the bad row")
        by_hand = add_days(self.today, -3)
        frappe.db.set_value("Membership Dues Schedule", bad.name, "coverage_anchor_date", by_hand)

        patch.execute()

        self.assertEqual(getdate(self._anchor_4023n(bad)), by_hand, "a hand-set anchor is skipped, not moved")
        self.assertIsNotNone(self._anchor_4023n(good), "the rolled-back row is done on the next run")
        anchors = self._anchors_4023n(bad, good)
        patch.execute()  # a run that finds nothing to do changes nothing
        self.assertEqual(anchors, self._anchors_4023n(bad, good))

    def _anchors_4023n(self, *schedules):
        return {
            r.name: r.coverage_anchor_date
            for r in frappe.get_all(
                "Membership Dues Schedule",
                {"name": ["in", [s.name for s in schedules]]},
                ["name", "coverage_anchor_date"],
            )
        }

    def test_the_patch_cannot_be_skipped_by_migrate_skip_failing(self):
        from frappe.modules.patch_handler import should_never_skip

        never_skip = set(frappe.get_hooks("never_skip_patches"))

        self.assertTrue(should_never_skip(patch.__name__, never_skip), sorted(never_skip))
        self.assertFalse(should_never_skip("verenigingen.patches.v2_2.some_other_patch", never_skip))

    def test_a_deadlock_on_the_write_stops_the_run(self):
        _m, _ms, bad = self._legacy_4023n()
        with driver_fault(1213, match=bad.name, write_only=True) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                patch.execute()
        self.assertTrue(fired)

    def test_a_lock_timeout_on_the_write_stops_the_run(self):
        _m, _ms, bad = self._legacy_4023n()
        with driver_fault(1205, match=bad.name, write_only=True) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                patch.execute()
        self.assertTrue(fired)


class TestPatchWithALifetimeMembership4023r(_Case4023r):
    """A Lifetime membership has no periods (#4450), so the anchor is on the ordinary membership's grid."""

    def _anchor_after_patch_4023n(self, schedule):
        patch.execute()
        anchor = frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")
        return anchor and getdate(anchor)

    def test_an_older_lifetime_membership_does_not_move_the_ordinary_grid(self):
        start = add_days(self.today, -(WINDOW_BACK - 5))
        _member, membership, schedule = self._approved_member(SIGN, start)
        older = add_days(start, -45)
        lifetime = self._lifetime_type(membership.membership_type)
        self._add_membership(membership, membership_type=lifetime, start_date=older, status="Active")
        grid = _starts_before_4023r(start, add_days(self.today, 1))
        self.assertNotEqual(
            grid[-1], _starts_before_4023r(older, add_days(self.today, 1))[-1], "precondition: the grids differ"
        )

        self.assertEqual(self._anchor_after_patch_4023n(schedule), grid[-1])

    def test_a_lifetime_only_member_with_an_older_schedule_is_still_not_billed_for_the_past(self):
        start = add_days(self.today, -(WINDOW_BACK - 5))
        _member, membership, schedule = self._approved_member(SIGN, start)
        lifetime = self._lifetime_type(membership.membership_type)
        frappe.db.set_value("Membership", membership.name, "membership_type", lifetime)

        expected = _starts_before_4023r(start, add_days(self.today, 1))[-1]
        self.assertEqual(self._anchor_after_patch_4023n(schedule), expected)


class TestFirstInvoiceWithALifetimeMembership4023r(_Case4023r):
    """No patch and no anchor here: the first period itself starts at the ordinary membership's start."""

    def _with_an_older_lifetime_4023n(self, start):
        member, membership, schedule = self._approved_member(SIGN, start)
        lifetime = self._lifetime_type(membership.membership_type)
        older = add_days(self.today, -WINDOW_BACK)
        # Made before the ordinary one, as in practice: billing compares the schedule with the newest row (#5032).
        self._add_membership(
            membership, membership_type=lifetime, start_date=older, status="Active", creation=f"{older} 09:00:00"
        )
        return member, schedule

    def test_the_first_invoice_starts_at_the_ordinary_membership(self):
        start = add_days(self.today, -DAYS_BACK[SIGN])  # long enough ago for the first invoice to be due
        _member, schedule = self._with_an_older_lifetime_4023n(start)

        invoice = self._generate_first_invoice(schedule)

        self.assertEqual(getdate(invoice.custom_coverage_start_date), start)
        violations = frappe.get_all("Error Log", {"method": ["like", f"Period Anchor Violation - {schedule.name[:50]}%"]})
        self.assertEqual(violations, [], "the generator's own check uses the same start")

    def test_an_ordinary_membership_that_starts_later_is_not_billed_for_the_time_before(self):
        start = add_days(self.today, 20)
        _member, schedule = self._with_an_older_lifetime_4023n(start)
        patch.execute()

        schedule.reload()
        self.assertEqual(getdate(schedule.calculate_next_coverage_period()[0]), start)

    def test_a_payment_is_placed_on_the_ordinary_membership_grid(self):
        start = add_days(self.today, -10)
        member, _schedule = self._with_an_older_lifetime_4023n(start)

        coverage_start, _end = calculate_coverage_for_payment_date(member.name, self.today)

        self.assertEqual(getdate(coverage_start), start)


class TestOneRuleForPatchAndReport4023r(_Case4023r):
    """The patch and the report are run over ONE table of cases and must agree with it."""

    def _invoice_4023n(self, schedule, member, name_on_invoice):
        start = getdate(frappe.db.get_value("Membership", {"member": member.name}, "start_date"))
        invoice = self._bill_4023r(schedule, member, start, calculate_coverage_end(SIGN, start))
        frappe.db.set_value("Sales Invoice", invoice.name, "member", name_on_invoice)
        return invoice

    def _co_holder_4023n(self, member, status="Active"):
        other = self.create_test_member(auto_create_customer=True)
        frappe.db.set_value("Member", other.name, {"customer": member.customer, "status": status})
        return other

    def _cases_4023n(self):
        """name -> (setup(member, schedule), is the member never invoiced?)"""

        def none(m, s):
            pass

        def own(m, s):
            self._invoice_4023n(s, m, m.name)

        def draft(m, s):
            with pinned_setting("auto_submit_membership_invoices", 0):
                self._invoice_4023n(s, m, m.name)

        def no_coverage_dates(m, s):
            invoice = self._invoice_4023n(s, m, m.name)
            frappe.db.set_value(
                "Sales Invoice",
                invoice.name,
                {"custom_coverage_start_date": None, "custom_coverage_end_date": None},
            )

        def cancelled(m, s):
            frappe.get_doc("Sales Invoice", self._invoice_4023n(s, m, m.name).name).cancel()

        def returned(m, s):
            from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

            credit_note = make_sales_return(self._invoice_4023n(s, m, m.name).name)
            credit_note.insert()
            credit_note.submit()

        def shared_blank(m, s):
            self._co_holder_4023n(m)
            self._invoice_4023n(s, m, None)

        def shared_other(m, s):
            other = self._co_holder_4023n(m)
            self._invoice_4023n(s, m, other.name)

        def shared_named(m, s):
            self._co_holder_4023n(m)
            self._invoice_4023n(s, m, m.name)

        def alone_blank(m, s):
            self._invoice_4023n(s, m, None)

        def inactive_co_holder_blank(m, s):
            self._co_holder_4023n(m, status="Suspended")
            self._invoice_4023n(s, m, None)

        def inactive_co_holder_named(m, s):
            self._co_holder_4023n(m, status="Suspended")
            self._invoice_4023n(s, m, m.name)

        return {
            "never invoiced": (none, True),
            "own submitted invoice": (own, False),
            "draft only": (draft, True),
            "submitted invoice without coverage dates": (no_coverage_dates, True),
            "cancelled only": (cancelled, True),
            "invoice and a return": (returned, False),
            "shared, invoice names nobody": (shared_blank, True),
            "shared, invoice names the other member": (shared_other, True),
            "shared, invoice names the member": (shared_named, False),
            "alone on the customer, invoice names nobody": (alone_blank, False),
            "co-holder not Active, invoice names nobody": (inactive_co_holder_blank, True),
            "co-holder not Active, invoice names the member": (inactive_co_holder_named, False),
        }

    def test_the_patch_and_the_report_agree_with_the_table(self):
        start = add_days(self.today, -WINDOW_BACK)
        built = {}
        for name, (setup, never) in self._cases_4023n().items():
            member, _ms, schedule = self._approved_member(SIGN, start)
            setup(member, schedule)
            built[name] = (member, schedule, never)

        patch.execute()

        for name, (member, schedule, never) in built.items():
            anchor = frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")
            self.assertEqual(bool(anchor), never, f"patch: {name}")
            if not anchor:  # the report's rule on the same case, with the anchor the patch would have set
                anchor = add_days(self.today, -10)
                frappe.db.set_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date", anchor)
            held = report.get_held_back_span(member.name)
            self.assertEqual(bool(held and held["listed"]), never, f"report: {name}")
