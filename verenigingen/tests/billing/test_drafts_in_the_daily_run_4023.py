"""A period that a draft invoice already holds is taken, for the choice of the NEXT period (#4023).

The daily route used to look at submitted invoices only when it chose the next period, so a member whose
approval invoice was still a draft got the same period again (and two submitted invoices for one period
once both were submitted). The decision: for that choice a draft's period counts as taken and the run
chains past it. A draft is still not a bill for the never-invoiced rule and the list, and a deleted draft
leaves its period open again.

Probe shortcuts (stated, as the harness asks): the second member of a shared Customer is put on it by a
direct row write; an invoice's `member` is blanked or set directly where that state is under test. The
"daily run" is what the scheduler does: the due check (`should_generate_for_cutoff_period`), then
`generate_invoice(force=False)`.
"""

import frappe
from frappe.utils import add_days, getdate

from verenigingen.services.billing.billing_period_calculator import calculate_coverage_end
from verenigingen.services.billing.coverage_calculator import CoverageCalculator
from verenigingen.tests.billing.test_never_invoiced_rule_4023 import SIGN, _Case4023r
from verenigingen.tests.support.verenigingen_settings import pinned_setting

DAILY_RUN_CAP_4023D = 12


class _DraftCase4023d(_Case4023r):
    def _draft_for_4023d(self, schedule, member, start):
        with pinned_setting("auto_submit_membership_invoices", 0):
            draft = self._bill_4023r(schedule, member, start, calculate_coverage_end(SIGN, start))
        self.assertEqual(draft.docstatus, 0, "precondition: the invoice is a draft")
        return draft

    def _daily_run_4023d(self, schedule):
        """One scheduler pass over this schedule: the due check, then the generation."""
        schedule.reload()
        cutoff = CoverageCalculator(schedule).calculate_cutoff_date_for_period()
        if not schedule.should_generate_for_cutoff_period(cutoff):
            return None
        invoice = schedule.generate_invoice(force=False)
        if invoice:
            self.track_doc("Sales Invoice", invoice.name)
        return invoice

    def _forced_run_4023d(self, schedule):
        schedule.reload()
        with pinned_setting("auto_submit_membership_invoices", 0):
            invoice = schedule.generate_invoice(force=True)
        self.assertIsNotNone(invoice)
        self.track_doc("Sales Invoice", invoice.name)
        return invoice

    def _spans_4023d(self, customer):
        return [(getdate(i.start), getdate(i.end)) for i in self._live_invoices_4023r(customer)]

    def _on_a_shared_customer_4023d(self, start):
        """(member_a, schedule_a, member_b, schedule_b): both on A's Customer."""
        member_a, _msa, schedule_a = self._approved_member(SIGN, start)
        member_b, _msb, schedule_b = self._approved_member(SIGN, start)
        frappe.db.set_value("Member", member_b.name, "customer", member_a.customer, update_modified=False)
        member_b.reload()
        return member_a, schedule_a, member_b, schedule_b


class TestTheDailyRunChainsPastDrafts4023d(_DraftCase4023d):
    def test_a_forced_run_does_not_bill_the_period_of_the_draft_again(self):
        start = add_days(self.today, -5)
        member, _ms, schedule = self._approved_member(SIGN, start)
        draft = self._draft_for_4023d(schedule, member, start)

        self._forced_run_4023d(schedule)

        customer = frappe.db.get_value("Member", member.name, "customer")
        spans = self._spans_4023d(customer)
        self.assertEqual(len(spans), len(set(spans)), f"a period is held by two invoices: {spans}")
        self.assertEqual(spans[1][0], add_days(getdate(draft.custom_coverage_end_date), 1))

    def test_submitting_the_drafts_leaves_one_submitted_invoice_per_period(self):
        start = add_days(self.today, -5)
        member, _ms, schedule = self._approved_member(SIGN, start)
        draft = self._draft_for_4023d(schedule, member, start)
        forced = self._forced_run_4023d(schedule)

        for name in (draft.name, forced.name):
            frappe.get_doc("Sales Invoice", name).submit()

        customer = frappe.db.get_value("Member", member.name, "customer")
        submitted = frappe.get_all(
            "Sales Invoice",
            {"customer": customer, "docstatus": 1},
            ["custom_coverage_start_date as start", "custom_coverage_end_date as end"],
        )
        keys = [(i.start, i.end) for i in submitted]
        self.assertEqual(len(keys), len(set(keys)), f"two submitted invoices cover one period: {keys}")

    def test_the_daily_run_keeps_getting_the_next_period_while_invoices_stay_drafts(self):
        start = add_days(self.today, -70)
        member, _ms, schedule = self._approved_member(SIGN, start)
        customer = frappe.db.get_value("Member", member.name, "customer")

        runs = 0
        with pinned_setting("auto_submit_membership_invoices", 0):
            while runs < DAILY_RUN_CAP_4023D and self._daily_run_4023d(schedule):
                runs += 1

        self.assertLess(runs, DAILY_RUN_CAP_4023D, "the run never stopped")
        spans = self._spans_4023d(customer)
        self.assertGreaterEqual(len(spans), 3, f"the run stopped at the first draft: {spans}")
        self.assertEqual(spans[0][0], start)
        for (_s, earlier_end), (later_start, _e) in zip(spans, spans[1:]):
            self.assertEqual(later_start, add_days(earlier_end, 1), f"a gap or an overlap: {spans}")
        self.assertGreaterEqual(spans[-1][1], self.today, "the member is not covered up to today")

    def test_two_drafts_are_both_taken(self):
        start = add_days(self.today, -40)
        member, _ms, schedule = self._approved_member(SIGN, start)
        first = self._draft_for_4023d(schedule, member, start)
        second_start = add_days(getdate(first.custom_coverage_end_date), 1)
        second = self._draft_for_4023d(schedule, member, second_start)

        third = self._forced_run_4023d(schedule)

        self.assertEqual(
            getdate(third.custom_coverage_start_date), add_days(getdate(second.custom_coverage_end_date), 1)
        )

    def test_a_draft_that_names_nobody_on_a_customer_of_one_member_is_that_members(self):
        start = add_days(self.today, -5)
        member, _ms, schedule = self._approved_member(SIGN, start)
        draft = self._draft_for_4023d(schedule, member, start)
        frappe.db.set_value("Sales Invoice", draft.name, "member", None)

        forced = self._forced_run_4023d(schedule)

        self.assertEqual(
            getdate(forced.custom_coverage_start_date), add_days(getdate(draft.custom_coverage_end_date), 1)
        )


class TestADraftOfAnotherMemberIsNotMine4023d(_DraftCase4023d):
    def test_a_draft_that_names_the_other_member_does_not_move_my_period(self):
        start = add_days(self.today, -5)
        _a, schedule_a, member_b, schedule_b = self._on_a_shared_customer_4023d(start)
        self._draft_for_4023d(schedule_a, _a, start)

        mine = self._forced_run_4023d(schedule_b)

        self.assertEqual(getdate(mine.custom_coverage_start_date), start, "B's first period was moved by A's draft")

    def test_a_draft_that_names_me_does(self):
        """Control, with a real row for the wrong behaviour above to miss: the same shape, my own draft."""
        start = add_days(self.today, -5)
        _a, _schedule_a, member_b, schedule_b = self._on_a_shared_customer_4023d(start)
        own = self._draft_for_4023d(schedule_b, member_b, start)
        self.assertEqual(frappe.db.get_value("Sales Invoice", own.name, "member"), member_b.name)

        mine = self._forced_run_4023d(schedule_b)

        self.assertEqual(
            getdate(mine.custom_coverage_start_date), add_days(getdate(own.custom_coverage_end_date), 1)
        )

    def test_on_a_shared_customer_a_draft_that_names_nobody_is_not_proven_mine(self):
        start = add_days(self.today, -5)
        member_a, schedule_a, _b, schedule_b = self._on_a_shared_customer_4023d(start)
        draft = self._draft_for_4023d(schedule_a, member_a, start)
        frappe.db.set_value("Sales Invoice", draft.name, "member", None)

        mine = self._forced_run_4023d(schedule_b)

        self.assertEqual(getdate(mine.custom_coverage_start_date), start)


class TestADeletedDraftLeavesItsPeriodOpen4023d(_DraftCase4023d):
    def test_the_period_comes_back_to_the_daily_run_and_to_the_report(self):
        member, _ms, schedule = self._approved_member(SIGN, self.today)
        draft = self._draft_for_4023d(schedule, member, self.today)
        self.assertIsNone(self._daily_run_4023d(schedule), "the draft's period is taken and covers the cutoff")

        frappe.delete_doc("Sales Invoice", draft.name, force=True)

        self.assertEqual(
            [r for r in self._live_invoices_4023r(frappe.db.get_value("Member", member.name, "customer"))],
            [],
            "precondition: the draft is gone",
        )
        row = self._row(member, add_days(self.today, -1))[0]
        self.assertEqual(row["catchup_required"], 1)
        self.assertIn(str(self.today), row["catchup_periods"], "the period is a gap in the report again")
        again = self._daily_run_4023d(schedule)
        self.assertIsNotNone(again, "the daily run bills the period again")
        self.assertEqual(getdate(again.custom_coverage_start_date), self.today)
