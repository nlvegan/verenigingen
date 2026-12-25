"""The first invoice never takes its period from the calendar (#4023).

Every case goes through MembershipDuesSchedule.generate_invoice(force=False), the entry point the
scheduler and the manual-generation API use. Dates are derived from today and the fixture, never
hardcoded: "today" is the real date, the membership start is moved into the past.
"""

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.patches.v2_2 import anchor_uninvoiced_schedules_at_current_period_4023 as patch
from verenigingen.services.billing.billing_period_calculator import calculate_coverage_end
from verenigingen.services.billing.coverage_calculator import CoverageCalculator
from verenigingen.services.billing.running_period_anchor import running_period_start_containing
from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService
from verenigingen.tests.support.verenigingen_settings import pin_setting
from verenigingen.tests.utils.base import VereningingenTestCase

# How far back a member starts so that the start lies before the calendar period that holds today,
# per frequency (a month, a quarter, a year, plus slack).
DAYS_BACK = {"Daily": 5, "Weekly": 20, "Monthly": 40, "Quarterly": 200, "Annual": 400}
# An import's start date, per frequency. They differ on purpose: one shared offset would give every
# frequency the same day-of-month and let a grid computed for the wrong frequency pass.
IMPORT_DAYS_BACK = {"Daily": 400, "Weekly": 1000, "Monthly": 1855, "Quarterly": 1861, "Annual": 1870}
FIVE_YEARS = 365 * 5 + 30


def _end(frequency, start):
    return getdate(calculate_coverage_end(frequency, start))


def _grid_period_containing(frequency, start, on_date):
    """The same answer as running_period_start_containing, rolled here period by period (independent)."""
    period_start = getdate(start)
    while _end(frequency, period_start) < getdate(on_date):
        period_start = add_days(_end(frequency, period_start), 1)
    return period_start


class FirstInvoiceCase(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        pin_setting(self, "enable_sequential_coverage", 1)
        pin_setting(self, "auto_submit_membership_invoices", 1)
        self.today = getdate(today())

    def _approved_member(self, frequency, start):
        """A member with a submitted membership from `start`, a schedule on `frequency`, no invoice."""
        member = self.create_test_member(auto_create_customer=True)
        membership_type = self.create_test_membership_type(minimum_amount=5.0)
        membership = self.create_test_membership(
            member=member.name, membership_type=membership_type.name, start_date=self.today
        )
        membership.submit()
        frappe.db.set_value("Membership", membership.name, "start_date", start, update_modified=False)
        return member, membership, self._schedule_on(member, frequency)

    def _schedule_on(self, member, frequency):
        name = frappe.db.get_value(
            "Membership Dues Schedule", {"member": member.name, "is_template": 0, "status": "Active"}
        )
        self.assertTrue(name, "submitting a Membership should create an Active dues schedule")
        schedule = frappe.get_doc("Membership Dues Schedule", name)
        schedule.billing_frequency = frequency
        schedule.dues_rate = 12.0
        schedule.save()
        return schedule

    def _generate_first_invoice(self, schedule):
        invoice = schedule.generate_invoice(force=False)
        self.assertIsNotNone(invoice, "generate_invoice returned no invoice")
        self.track_doc("Sales Invoice", invoice.name)
        schedule.reload()
        return invoice

    def _import_member(self, frequency, start, customer=None):
        """The CSV import's own call: historic start date, no invoice, is_csv_import.

        `customer` puts the member on an existing Customer (a household): set directly on the row,
        which stands in for however the two Members came to share it.
        """
        member = self.create_test_member(auto_create_customer=True)
        if customer:
            frappe.db.set_value("Member", member.name, "customer", customer, update_modified=False)
            member.reload()
        membership_type = self.create_test_membership_type(minimum_amount=5.0)
        member.selected_membership_type = membership_type.name
        member.save()
        # The schedule is created from the type's template, so the frequency must be on the template
        # before approval: the import anchor is computed on that frequency's grid at creation.
        frappe.db.set_value(
            "Membership Dues Schedule", membership_type.dues_schedule_template, "billing_frequency", frequency
        )
        service = MembershipCreationService()
        membership = service.create_membership_on_approval(
            member, start_date=start, create_invoice=False, is_csv_import=True
        )
        schedule = self._schedule_on(member, frequency)
        return member, membership, schedule


class TestApprovedMemberFirstInvoice(FirstInvoiceCase):
    def test_first_period_starts_at_the_membership_start_not_the_calendar(self):
        for frequency, days in DAYS_BACK.items():
            with self.subTest(frequency=frequency):
                start = add_days(self.today, -days)
                member, _membership, schedule = self._approved_member(frequency, start)

                invoice = self._generate_first_invoice(schedule)

                self.assertEqual(getdate(invoice.custom_coverage_start_date), start)
                self.assertEqual(getdate(invoice.custom_coverage_end_date), _end(frequency, start))

    def test_the_next_period_chains_on_the_members_own_grid(self):
        start = add_days(self.today, -DAYS_BACK["Monthly"])
        member, _membership, schedule = self._approved_member("Monthly", start)
        first = self._generate_first_invoice(schedule)

        nxt = CoverageCalculator(schedule).calculate_next_coverage_period(member)

        self.assertTrue(nxt.success, nxt.error_message)
        self.assertEqual(nxt.data.calculation_method, "sequential")
        self.assertEqual(getdate(nxt.data.start_date), add_days(getdate(first.custom_coverage_end_date), 1))

    def test_a_member_who_joined_in_the_current_period_is_unchanged(self):
        member, _membership, schedule = self._approved_member("Monthly", self.today)

        invoice = self._generate_first_invoice(schedule)

        self.assertEqual(getdate(invoice.custom_coverage_start_date), self.today)
        self.assertEqual(getdate(invoice.custom_coverage_end_date), _end("Monthly", self.today))

    def test_with_sequential_coverage_off_the_date_based_period_is_kept(self):
        pin_setting(self, "enable_sequential_coverage", 0)
        start = add_days(self.today, -DAYS_BACK["Monthly"])
        member, _membership, schedule = self._approved_member("Monthly", start)

        result = CoverageCalculator(schedule).calculate_next_coverage_period(member)

        self.assertEqual(result.data.calculation_method, "date_based")
        self.assertEqual(getdate(result.data.start_date), self.today.replace(day=1))


class TestImportedMemberFirstInvoice(FirstInvoiceCase):
    def test_a_start_date_five_years_back_bills_only_the_current_running_period(self):
        for frequency, days in IMPORT_DAYS_BACK.items():
            with self.subTest(frequency=frequency):
                start = add_days(self.today, -days)
                member, _membership, schedule = self._import_member(frequency, start)

                invoice = self._generate_first_invoice(schedule)

                first_start = getdate(invoice.custom_coverage_start_date)
                first_end = getdate(invoice.custom_coverage_end_date)
                self.assertTrue(first_start <= self.today <= first_end, "the period must contain today")
                # on the grid of the member's own start date, not of the calendar
                self.assertEqual(_grid_period_containing(frequency, start, self.today), first_start)
                self.assertGreater(first_start, start)
                self.assertEqual(first_end, _end(frequency, first_start))
                invoices = frappe.get_all(
                    "Sales Invoice", {"customer": member.customer, "docstatus": ["<", 2]}, pluck="name"
                )
                self.assertEqual(len(invoices), 1)

    def test_an_approved_member_with_a_late_first_invoice_gets_no_anchor(self):
        """Only an import is held back from past periods; an approved member bills from the start.

        An approval whose membership is still valid (Annual type) but whose Weekly schedule is
        more than a period behind: an import would be anchored later than the start here.
        """
        member = self.create_test_member(auto_create_customer=True)
        membership_type = self.create_test_membership_type(minimum_amount=5.0, billing_period="Annual")
        member.selected_membership_type = membership_type.name
        member.save()
        frappe.db.set_value(
            "Membership Dues Schedule", membership_type.dues_schedule_template, "billing_frequency", "Weekly"
        )
        start = add_days(self.today, -DAYS_BACK["Weekly"])
        MembershipCreationService().create_membership_on_approval(
            member, start_date=start, create_invoice=False
        )
        schedule = self._schedule_on(member, "Weekly")

        self.assertEqual(schedule.billing_frequency, "Weekly")
        self.assertIsNone(
            frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")
        )

    def test_an_existing_anchor_is_kept(self):
        member = self.create_test_member(auto_create_customer=True)
        membership_type = self.create_test_membership_type(minimum_amount=5.0)
        member.selected_membership_type = membership_type.name
        member.save()
        service = MembershipCreationService()
        service.create_membership_on_approval(
            member, start_date=add_days(self.today, -FIVE_YEARS // 2), create_invoice=False, is_csv_import=True
        )
        schedule = self._schedule_on(member, "Monthly")
        keep = add_days(self.today, -90)
        frappe.db.set_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date", keep)

        service._anchor_import_at_current_period(member, frappe.get_doc("Membership", {"member": member.name}))

        self.assertEqual(
            getdate(frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")),
            keep,
        )


class TestMembersImportedBeforeTheChange(FirstInvoiceCase):
    """Guarantee: a member with a historic start and no invoice is never billed for past years."""

    def _legacy_import(self, frequency="Monthly", years_back_days=FIVE_YEARS):
        start = add_days(self.today, -years_back_days)
        return start, *self._approved_member(frequency, start)

    def test_the_patch_anchors_them_at_the_current_period(self):
        start, member, _membership, schedule = self._legacy_import()

        patch.execute()

        anchor = getdate(
            frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")
        )
        self.assertEqual(anchor, _grid_period_containing("Monthly", start, self.today))
        schedule.reload()
        invoice = self._generate_first_invoice(schedule)
        self.assertTrue(
            getdate(invoice.custom_coverage_start_date) <= self.today <= getdate(invoice.custom_coverage_end_date)
        )

    def test_the_patch_leaves_a_member_who_already_has_an_invoice(self):
        _start, member, _membership, schedule = self._legacy_import()
        invoice = self._generate_first_invoice(schedule)
        self.assertTrue(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus") == 1)
        frappe.db.set_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date", None)

        patch.execute()

        self.assertIsNone(
            frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")
        )

    def test_the_patch_leaves_a_member_who_started_in_the_current_period(self):
        _m, _ms, schedule = self._approved_member("Monthly", self.today)[0:3]

        patch.execute()

        self.assertIsNone(
            frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")
        )


class TestPatchIsolatesAFailingRow(FirstInvoiceCase):
    """A row whose grid cannot be worked out is anchored at today, never billed for the past, and logged."""

    def _logged(self, schedule):
        return frappe.get_all(
            "Error Log",
            filters={
                "method": ["like", "Dues schedules left unanchored%"],
                "error": ["like", f"%{schedule.name}%"],
            },
            pluck="name",
        )

    def _anchor(self, schedule):
        value = frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")
        return getdate(value) if value else None

    def test_a_start_too_far_back_is_anchored_at_today_and_logged(self):
        self.expectErrorLog("Dues schedules left unanchored by the 4023 patch")
        _s, _gm, _ms, good = self._legacy(frequency="Monthly", days=FIVE_YEARS)
        # A Daily start more than MAX_ANCHOR_ROLL_STEPS days back cannot be rolled to today.
        _s, _bad_member, _ms, bad = self._legacy(frequency="Daily", days=10050)

        with self.assertErrorLog("Dues schedules left unanchored by the 4023 patch"):
            patch.execute()  # must not raise

        self.assertIsNotNone(self._anchor(good), "the other row is still anchored")
        self.assertEqual(self._anchor(bad), self.today)
        self.assertTrue(self._logged(bad), "the schedule must be written to the Error Log")

    def test_it_is_not_billable_for_the_past_afterwards(self):
        self.expectErrorLog("Dues schedules left unanchored by the 4023 patch")
        _s, _m, _ms, bad = self._legacy(frequency="Daily", days=10050)

        patch.execute()
        bad.reload()
        invoice = self._generate_first_invoice(bad)

        self.assertEqual(getdate(invoice.custom_coverage_start_date), self.today)

    def test_any_other_error_on_a_row_is_handled_the_same_way(self):
        """An unknown frequency fails inside the real period calculation; the migrate goes on."""
        self.expectErrorLog("Dues schedules left unanchored by the 4023 patch")
        _s, _m, _ms, odd = self._legacy(frequency="Monthly", days=FIVE_YEARS)
        frappe.db.set_value("Membership Dues Schedule", odd.name, "billing_frequency", "Fortnightly")
        _s, _gm, _ms, good = self._legacy(frequency="Quarterly", days=FIVE_YEARS)

        with self.assertErrorLog("Dues schedules left unanchored by the 4023 patch"):
            patch.execute()

        self.assertEqual(self._anchor(odd), self.today)
        self.assertIsNotNone(self._anchor(good))
        self.assertTrue(self._logged(odd))

    def test_a_second_run_changes_nothing(self):
        self.expectErrorLog("Dues schedules left unanchored by the 4023 patch")
        _s, _m, _ms, ok = self._legacy(frequency="Monthly", days=FIVE_YEARS)
        _s, _m, _ms, bad = self._legacy(frequency="Daily", days=10050)
        patch.execute()
        first = (self._anchor(ok), self._anchor(bad))

        patch.execute()

        self.assertEqual((self._anchor(ok), self._anchor(bad)), first)

    def _legacy(self, frequency, days):
        start = add_days(self.today, -days)
        member, membership, schedule = self._approved_member(frequency, start)
        return start, member, membership, schedule


class TestPatchOnASharedCustomer(FirstInvoiceCase):
    """The patch gives the same answer as the report and the import: an invoice counts only if it is the member's own."""

    def _household(self):
        member_a, _ms, schedule_a = self._approved_member("Monthly", add_days(self.today, -70))
        invoice = self._generate_first_invoice(schedule_a)
        start = add_days(self.today, -FIVE_YEARS)
        member_b, _msb, schedule_b = self._approved_member("Monthly", start)
        frappe.db.set_value("Member", member_b.name, "customer", member_a.customer, update_modified=False)
        return invoice, start, member_a, member_b, schedule_a, schedule_b

    def _anchor(self, schedule):
        value = frappe.db.get_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date")
        return getdate(value) if value else None

    def test_b_is_anchored_although_a_invoice_is_on_the_shared_customer(self):
        invoice, start, member_a, _b, schedule_a, schedule_b = self._household()
        frappe.db.set_value("Sales Invoice", invoice.name, "member", member_a.name)

        patch.execute()

        self.assertEqual(self._anchor(schedule_b), _grid_period_containing("Monthly", start, self.today))
        self.assertIsNone(self._anchor(schedule_a), "A has an invoice of its own: nothing to anchor")

    def test_an_invoice_with_no_member_on_a_shared_customer_proves_nobody(self):
        """Both members share the customer and the row names neither: neither is proven to have been billed."""
        invoice, start, _a, _b, schedule_a, schedule_b = self._household()
        frappe.db.set_value("Sales Invoice", invoice.name, "member", None)

        patch.execute()

        self.assertEqual(self._anchor(schedule_b), _grid_period_containing("Monthly", start, self.today))
        self.assertIsNotNone(self._anchor(schedule_a))

    def test_an_invoice_naming_b_keeps_b_out_of_the_patch(self):
        """Control: B's own invoice means B's chain is not new."""
        invoice, _start, _a, member_b, _sa, schedule_b = self._household()
        frappe.db.set_value("Sales Invoice", invoice.name, "member", member_b.name)

        patch.execute()

        self.assertIsNone(self._anchor(schedule_b))

    def test_a_member_alone_on_the_customer_is_judged_by_the_customer(self):
        """Control: a blank-member invoice on a one-member customer is that member's own (as before)."""
        _s, _m, _ms, schedule = self._legacy_alone()

        patch.execute()

        self.assertIsNone(self._anchor(schedule))

    def _legacy_alone(self):
        member, membership, schedule = self._approved_member("Monthly", add_days(self.today, -FIVE_YEARS))
        invoice = self._generate_first_invoice(schedule)
        frappe.db.set_value("Sales Invoice", invoice.name, "member", None)
        frappe.db.set_value("Membership Dues Schedule", schedule.name, "coverage_anchor_date", None)
        return None, member, membership, schedule


class TestRunningPeriodStartContaining(VereningingenTestCase):
    def test_month_end_grid_matches_the_invoice_chain(self):
        # Monthly from 31 January: 31 Jan-27 Feb ... each period begins the day after the previous ends
        start = getdate("2025-01-31")
        period_start = start
        for _ in range(7):
            period_end = _end("Monthly", period_start)
            self.assertEqual(
                running_period_start_containing(start, period_end, "Monthly"), period_start
            )
            self.assertEqual(
                running_period_start_containing(start, add_days(period_end, 1), "Monthly"),
                add_days(period_end, 1),
            )
            period_start = add_days(period_end, 1)

    def test_a_start_too_far_back_is_refused_not_guessed(self):
        with self.assertRaises(ValueError):
            running_period_start_containing(add_days(getdate(today()), -10050), today(), "Daily")

    def test_a_start_still_ahead_is_returned_unchanged(self):
        ahead = add_days(getdate(today()), 10)
        self.assertEqual(running_period_start_containing(ahead, today(), "Monthly"), ahead)
