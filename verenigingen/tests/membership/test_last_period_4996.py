"""#4996: a membership ends on the day that was entered, and its last period costs only the days up to that day.

Real flow, as in test_eop_cancellation_stops_invoicing_3598: an application is approved under freeze_time (which
makes the Membership, its dues schedule and the first invoice), and the rest runs on the real today.
Stated shortcut: where a test needs a fixed end date, it is written on the Membership directly.
"""

from datetime import date
from types import SimpleNamespace
from unittest import mock

import frappe
from frappe.utils import add_days, add_months, flt, getdate, today
from freezegun import freeze_time

from verenigingen.api import payment_dashboard
from verenigingen.api.manual_invoice_generation import generate_manual_invoice
from verenigingen.services.billing import last_period
from verenigingen.services.billing.billing_period_calculator import calculate_coverage_end
from verenigingen.services.billing.bulk_invoice_generation_service import (
    BulkGenerationResult,
    BulkInvoiceGenerationService,
)
from verenigingen.services.billing.dues_schedule_lifecycle_service import DuesScheduleLifecycleService
from verenigingen.services.billing.invoice_generator import InvoiceGenerator
from verenigingen.services.billing.sales_invoice_hooks import extend_membership_renewal_on_submit
from verenigingen.services.mollie_debug_service import MollieDebugService
from verenigingen.tests.integration.test_application_record_approval import ApprovalCase
from verenigingen.templates.pages import member_portal
from verenigingen.templates.pages import payment_dashboard as payment_page
from verenigingen.utils.constants import Roles
from verenigingen.verenigingen.doctype.membership import membership as membership_module
from verenigingen.verenigingen.doctype.membership.scheduler import process_expired_memberships
from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
    membership_dues_coverage_analysis as coverage_report,
)
from verenigingen.verenigingen_payments.services.sepa_batch_processor import SEPABatchProcessor

FIELDS = [
    "name",
    "docstatus",
    "grand_total",
    "outstanding_amount",
    "custom_coverage_start_date",
    "custom_coverage_end_date",
    "custom_full_period_start",
    "custom_full_period_end",
]


class LastPeriodCase4996(ApprovalCase):
    def member_4996(self, billing_period="Monthly", start=None, amount=10.00, create_invoice=True):
        """A member since `start` (default: a month and 10 days ago) as a namespace of names."""
        self.membership_type = self.factory.ensure_membership_type(
            f"Last Period {frappe.generate_hash(length=6)}",
            # The template takes its frequency from this; "Biannual" is no frequency of a dues schedule
            {"amount": amount, "billing_period": billing_period, "create_template": billing_period != "Biannual"},
        )
        if billing_period == "Biannual":
            # What staff do by hand: the template that the app makes for a new type is always Annual
            template = {"membership_type": self.membership_type.name, "is_template": 1}
            frappe.db.set_value("Membership Dues Schedule", template, "billing_frequency", "Semi-Annual")
        self.membership_type.get_or_create_membership_item()
        self.email = self._fresh_applicant_email()
        application = self._stage_and_confirm(selected_membership_type=self.membership_type.name)
        start = start or add_days(add_months(today(), -1), -10)
        with freeze_time(start):
            member = self._approve_as(application, create_invoice=create_invoice)["member"]
        return SimpleNamespace(
            member=member,
            membership=frappe.db.get_value("Membership", {"member": member, "docstatus": 1}),
            schedule=frappe.db.get_value(
                "Membership Dues Schedule", {"member": member, "is_template": 0, "status": "Active"}
            ),
        )

    def schedule_4996(self, who):
        return frappe.get_doc("Membership Dues Schedule", who.schedule)

    def invoices_4996(self, who, docstatus=1):
        return frappe.get_all(
            "Sales Invoice",
            {"member": who.member, "docstatus": docstatus},
            FIELDS,
            order_by="custom_coverage_start_date asc, creation asc",
        )

    def next_start_4996(self, who):
        return getdate(self.schedule_4996(who).calculate_next_coverage_period()[0])

    def end_on_4996(self, who, last_day):
        """Stated shortcut: a pending cancellation at the end of the period, with this last day."""
        frappe.db.set_value(
            "Membership",
            who.membership,
            {
                "cancellation_type": "End of Period",
                "cancellation_date": today(),
                "renewal_date": add_days(last_day, 1),
            },
        )


class TestOnlyTheLastPeriodIsAPart4996(LastPeriodCase4996):
    """#882: one invoice is one full period. Nothing but the end of a membership may change that."""

    def routes_4996(self):
        def bulk(who):
            # Mock justified, here and below: the route commits, which would leave test rows behind
            with mock.patch.object(frappe.db, "commit"):
                result = BulkInvoiceGenerationService()._process_sequential(
                    [who.schedule], add_days(today(), 60), False, BulkGenerationResult()
                )
            self.assertEqual(result.generated, 1, result)

        def sepa(who):
            schedule = self.schedule_4996(who)
            schedule.next_invoice_date = today()  # the due date on this route, and it may not be past
            with mock.patch.object(frappe.db, "commit"):
                SEPABatchProcessor().create_dues_invoice(schedule, today())

        return {
            "schedule": lambda who: self.schedule_4996(who).generate_invoice(),
            "forced": lambda who: self.schedule_4996(who).generate_invoice(force=True),
            "by hand": lambda who: generate_manual_invoice(who.member),
            "bulk": bulk,
            "catch-up": lambda who: coverage_report.generate_catchup_invoices([{"member": who.member}]),
            "direct debit": sepa,
        }

    def test_every_route_bills_the_full_dues_when_no_end_is_known(self):
        for name, route in self.routes_4996().items():
            with self.subTest(route=name):
                who = self.member_4996()
                start = self.next_start_4996(who)
                route(who)
                invoices = self.invoices_4996(who) + self.invoices_4996(who, docstatus=0)
                self.assertEqual(len(invoices), 2, "the first invoice, and the one of this route")
                for invoice in invoices:
                    self.assertEqual(flt(invoice.grand_total, 2), 10.00)
                    self.assertIsNone(invoice.custom_full_period_end)
                self.assertEqual(getdate(invoices[1].custom_coverage_start_date), start)
                self.assertEqual(
                    getdate(invoices[1].custom_coverage_end_date), calculate_coverage_end("Monthly", start)
                )

    def test_a_member_who_stays_pays_the_full_dues_for_every_kind_of_period(self):
        frequencies = {"Monthly": 1, "Quarterly": 3, "Biannual": 6, "Annual": 12}
        for kind, months in frequencies.items():
            with self.subTest(billing_period=kind):
                who = self.member_4996(kind, amount=60.00)
                frequency = self.schedule_4996(who).billing_frequency
                self.assertEqual(frequency, "Semi-Annual" if kind == "Biannual" else kind)
                for _number in range(2):
                    start = self.next_start_4996(who)
                    invoice = self.schedule_4996(who).generate_invoice(force=True)
                    self.assertEqual(getdate(invoice.custom_coverage_start_date), start)
                    end = getdate(invoice.custom_coverage_end_date)
                    self.assertEqual(end, calculate_coverage_end(frequency, start))
                    self.assertAlmostEqual(last_period.days_in(start, end), months * 30.4, delta=3)
                    self.assertEqual(flt(invoice.grand_total, 2), 60.00)
                    self.assertIsNone(invoice.custom_full_period_end)

    def test_a_short_period_that_is_not_the_last_one_costs_the_full_dues(self):
        who = self.member_4996()
        start = self.next_start_4996(who)
        schedule = self.schedule_4996(who)
        ends = {"no end": None, "another last day": add_days(start, 15)}
        for name, last_day in ends.items():
            with self.subTest(name=name):
                if last_day:
                    self.end_on_4996(who, last_day)
                self.assertEqual(last_period.amount_for_period(schedule, start, add_days(start, 14)), 10.00)
                self.assertIsNone(last_period.part_of_period(schedule, start, add_days(start, 14)))

        result = InvoiceGenerator(schedule).generate_invoice(
            start, add_days(start, 14), frappe.get_doc("Member", who.member)
        )
        self.assertEqual(flt(result.data.grand_total, 2), 10.00)

    def test_a_lump_of_more_than_one_period_is_never_a_part(self):
        """The catch-up bills Daily and Custom as one lump per book year."""
        who = self.member_4996()
        start = self.next_start_4996(who)
        last_day = add_days(start, 50)
        self.end_on_4996(who, last_day)
        self.assertEqual(last_period.amount_for_period(self.schedule_4996(who), start, last_day), 10.00)
        self.assertIsNone(last_period.part_of_period(self.schedule_4996(who), start, last_day))

    def test_the_direct_debit_route_bills_the_part_too(self):
        who = self.member_4996()
        start = self.next_start_4996(who)
        self.end_on_4996(who, add_days(start, 14))
        self.routes_4996()["direct debit"](who)
        (new,) = [i for i in self.invoices_4996(who) + self.invoices_4996(who, 0) if i.custom_full_period_end]
        whole = last_period.days_in(start, calculate_coverage_end("Monthly", start))
        self.assertEqual(flt(new.grand_total, 2), flt(10 * 15 / whole + 1e-9, 2))
        self.assertEqual(getdate(new.custom_coverage_end_date), add_days(start, 14))


class TestTheAmountOfAPart4996(LastPeriodCase4996):
    def part_4996(self, start, last_day, rate=10.00, frequency="Monthly", number=None, unit=None):
        """The amount from `start` to `last_day`, for a schedule that is not saved."""
        schedule = frappe._dict(
            name="none-4996",
            member="none-4996",
            membership_type=None,
            dues_rate=rate,
            billing_frequency=frequency,
            custom_frequency_number=number,
            custom_frequency_unit=unit,
        )
        # Mock justified: the calculation for a date; that the date is found is tested with real memberships
        with mock.patch.object(last_period, "last_day_of_membership", return_value=last_day):
            return last_period.amount_for_period(schedule, start, last_period.end_of_period(schedule, start))

    def test_amounts(self):
        cases = {
            "the example of the issue": ((date(2027, 1, 10), date(2027, 1, 24)), 4.84),
            "one day": ((date(2027, 1, 10), date(2027, 1, 10)), 0.32),
            "the last day but one": ((date(2027, 1, 10), date(2027, 2, 8)), 9.68),
            "the last day of the period": ((date(2027, 1, 10), date(2027, 2, 9)), 10.00),
            "after the period": ((date(2027, 1, 10), date(2027, 2, 10)), 10.00),
            "before the period": ((date(2027, 1, 10), date(2027, 1, 9)), 10.00),
            "quarter": ((date(2027, 1, 10), date(2027, 2, 24), 25.00, "Quarterly"), 12.78),
            "half a year": ((date(2027, 1, 1), date(2027, 1, 31), 60.00, "Semi-Annual"), 10.28),
            "year": ((date(2027, 1, 1), date(2027, 2, 28), 100.00, "Annual"), 16.16),
            "leap year": ((date(2028, 1, 1), date(2028, 2, 29), 100.00, "Annual"), 16.39),
            "February in a leap year": ((date(2028, 2, 1), date(2028, 2, 28)), 9.66),
            "week": ((date(2027, 1, 4), date(2027, 1, 6), 7.00, "Weekly"), 3.00),
            "10 days": ((date(2027, 1, 4), date(2027, 1, 6), 5.00, "Custom", 10, "Days"), 1.50),
            "2 weeks": ((date(2027, 1, 4), date(2027, 1, 10), 5.00, "Custom", 2, "Weeks"), 2.50),
            "2 months": ((date(2027, 1, 1), date(2027, 1, 31), 59.00, "Custom", 2, "Months"), 31.00),
            "2 years": ((date(2027, 1, 1), date(2027, 12, 31), 73.10, "Custom", 2, "Years"), 36.50),
            "nothing to pay": ((date(2027, 1, 10), date(2027, 1, 24), 0), 0),
            "half a cent of a rate without an exact decimal": (
                (date(2027, 1, 4), date(2027, 1, 8), 12.25, "Custom", 2, "Weeks"),
                4.38,
            ),
            "half a cent goes up": ((date(2027, 4, 1), date(2027, 4, 7), 10.05), 2.35),
        }
        for name, (arguments, expected) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(self.part_4996(*arguments), expected)

    def test_a_lifetime_membership_is_never_billed_in_part(self):
        kind = self.factory.ensure_membership_type(
            f"Lifetime {frappe.generate_hash(length=6)}", {"amount": 500.00, "billing_period": "Annual"}
        )
        frappe.db.set_value("Membership Type", kind.name, "billing_period", "Lifetime")  # stated shortcut
        schedule = frappe._dict(
            name="none-4996", member="none-4996", membership_type=kind.name, dues_rate=500.00, billing_frequency="Annual"
        )
        # Mock justified: as in part_4996
        with mock.patch.object(last_period, "last_day_of_membership", return_value=date(2027, 6, 30)):
            end = last_period.end_of_period(schedule, date(2027, 1, 1))
            self.assertEqual(end, date(2027, 12, 31))
            self.assertEqual(
                last_period.amount_for_period(schedule, date(2027, 1, 1), date(2027, 6, 30)), 500.00
            )


class TestTheMembershipEndsOnTheEnteredDay4996(LastPeriodCase4996):
    def cancel_4996(self, who, last_day, cancellation_type):
        membership_module.cancel_membership(who.membership, str(last_day), "4996", cancellation_type)
        return frappe.get_doc("Membership", who.membership)

    def test_both_types_stay_active_until_the_entered_day_and_bill_up_to_it(self):
        for kind in ("End of Period", "Immediate"):
            with self.subTest(kind=kind):
                who = self.member_4996(start=add_days(add_months(today(), -13), -10), create_invoice=False)
                self.set_paid_until_4996(who)
                start = self.next_start_4996(who)
                last_day = getdate(add_days(start, 14))
                membership = self.cancel_4996(who, last_day, kind)
                self.assertEqual(membership.status, "Active")
                self.assertEqual(getdate(membership.renewal_date), add_days(last_day, 1))
                self.assertEqual(last_period.last_day_of_membership(who.member), last_day)

                invoice = self.schedule_4996(who).generate_invoice()
                whole = last_period.days_in(start, calculate_coverage_end("Monthly", start))
                self.assertEqual(getdate(invoice.custom_coverage_end_date), last_day)
                self.assertEqual(
                    frappe.get_all("Comment", {"reference_name": invoice.name, "comment_type": "Comment"}),
                    [],
                    "a part is no violation of the full period (#882)",
                )
                self.assertEqual(flt(invoice.grand_total, 2), flt(10 * 15 / whole + 1e-9, 2))
                self.assertIsNone(self.schedule_4996(who).generate_invoice(), "nothing after the last day")
                self.assertEqual(
                    getdate(frappe.db.get_value("Membership", who.membership, "renewal_date")),
                    add_days(last_day, 1),
                    "the invoice does not move the end",
                )

                with freeze_time(add_days(last_day, 2)):
                    process_expired_memberships()
                self.assertNotEqual(frappe.db.get_value("Membership", who.membership, "status"), "Active")
                self.assertEqual(
                    frappe.db.get_value("Membership Dues Schedule", who.schedule, "status"), "Cancelled"
                )

    def set_paid_until_4996(self, who):
        """The paid period ends in 5 days. Stated shortcut: the anchor of the schedule and the renewal date."""
        anchor = add_days(today(), 5)
        frappe.db.set_value("Membership Dues Schedule", who.schedule, "coverage_anchor_date", anchor)
        frappe.db.set_value("Membership", who.membership, "renewal_date", anchor)

    def test_end_of_period_with_a_day_in_the_paid_period_ends_with_that_period(self):
        who = self.member_4996(start=add_days(add_months(today(), -13), -10), create_invoice=False)
        self.set_paid_until_4996(who)
        membership = self.cancel_4996(who, today(), "End of Period")
        self.assertEqual(getdate(membership.renewal_date), add_days(getdate(today()), 5))
        self.assertEqual(last_period.last_day_of_membership(who.member), add_days(getdate(today()), 4))

    def test_immediate_today_is_cancelled_at_once(self):
        who = self.member_4996()
        membership = self.cancel_4996(who, today(), "Immediate")
        self.assertEqual(membership.status, "Cancelled")
        self.assertEqual(last_period.last_day_of_membership(who.member), getdate(today()))

    def test_the_cancellation_replaces_the_open_invoice(self):
        for kind in ("End of Period", "Immediate"):
            with self.subTest(kind=kind):
                who = self.member_4996()
                invoice = self.schedule_4996(who).generate_invoice()
                start, end = getdate(invoice.custom_coverage_start_date), getdate(invoice.custom_coverage_end_date)
                last_day = getdate(add_days(end, -5))
                frappe.db.set_value("Membership", who.membership, "renewal_date", start)  # stated shortcut
                self.cancel_4996(who, last_day, kind)
                self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 2)
                new = self.invoices_4996(who)[-1]
                whole = last_period.days_in(start, end)
                self.assertEqual(getdate(new.custom_coverage_end_date), last_day)
                self.assertEqual(flt(new.grand_total, 2), flt(10 * (whole - 5) / whole + 1e-9, 2))

    def test_the_old_first_invoice_without_a_schedule_is_replaced_too(self):
        who = self.member_4996(start=add_days(today(), -10))
        (first,) = self.invoices_4996(who)
        self.assertFalse(frappe.db.get_value("Sales Invoice", first.name, "membership_dues_schedule_display"))
        self.cancel_4996(who, add_days(today(), 4), "Immediate")
        self.assertEqual(frappe.db.get_value("Sales Invoice", first.name, "docstatus"), 2)
        (new,) = self.invoices_4996(who)
        self.assertEqual(last_period.days_in(new.custom_coverage_start_date, new.custom_coverage_end_date), 15)
        self.assertLess(new.grand_total, 10)

    def test_a_new_membership_has_its_own_end(self):
        who = self.member_4996()
        self.cancel_4996(who, today(), "Immediate")
        frappe.flags.allow_multiple_memberships = True
        try:
            new = self.create_test_membership(member=who.member, membership_type=self.membership_type.name)
            new.submit()
        finally:
            frappe.flags.allow_multiple_memberships = False
        self.assertIsNone(last_period.last_day_of_membership(who.member))

    def test_an_old_request_says_nothing_about_a_new_membership(self):
        who = self.member_4996(start=add_days(today(), -10))
        frappe.db.set_value("Membership", who.membership, "commitment_end_date", None)  # stated shortcut
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": who.member,
                "termination_type": "Voluntary",
                "termination_reason": "4996",
                "termination_date": today(),
            }
        ).insert()
        for days, expected in ((-11, None), (-10, add_days(getdate(today()), -10))):
            request.db_set({"status": "Approved", "termination_date": add_days(today(), days)})
            self.assertEqual(last_period.last_day_of_membership(who.member), expected)

    def test_a_full_invoice_does_not_move_the_end(self):
        """A draft for the full period can still be submitted by hand after the cancellation."""
        for kind in ("End of Period", "Immediate"):
            with self.subTest(kind=kind):
                who = self.member_4996()
                invoice = self.schedule_4996(who).generate_invoice()
                last_day = getdate(add_days(invoice.custom_coverage_start_date, 14))
                self.end_on_4996(who, last_day)
                frappe.db.set_value(
                    "Membership", who.membership, {"cancellation_type": kind, "cancellation_date": last_day}
                )
                extend_membership_renewal_on_submit(invoice)
                self.assertEqual(
                    getdate(frappe.db.get_value("Membership", who.membership, "renewal_date")), add_days(last_day, 1)
                )


class TestReportAndPages4996(LastPeriodCase4996):
    def leaving_4996(self):
        """The period that began a few days ago is not billed yet; the member leaves on its 15th day."""
        who = self.member_4996()
        start = self.next_start_4996(who)
        self.assertLessEqual(start, getdate(today()), "precondition: it has begun")
        last_day = getdate(add_days(start, 14))
        self.end_on_4996(who, last_day)
        whole = last_period.days_in(start, calculate_coverage_end("Monthly", start))
        return who, start, last_day, flt(10 * 15 / whole + 1e-9, 2)

    def test_the_catch_up_bills_the_part_and_nothing_after(self):
        who, start, last_day, amount = self.leaving_4996()
        # The day of the request is before the period that is still owed
        frappe.db.set_value("Membership", who.membership, "cancellation_date", add_days(start, -5))
        (period,) = coverage_report.calculate_coverage_timeline(who.member)["catchup"]["periods"]
        self.assertEqual((getdate(period["end"]), period["amount"]), (last_day, amount))
        result = coverage_report.generate_catchup_invoices([{"member": who.member}])
        self.assertEqual(result["errors"], [])
        new = self.invoices_4996(who)[-1]
        self.assertEqual((getdate(new.custom_coverage_end_date), flt(new.grand_total, 2)), (last_day, amount))

        with freeze_time(add_days(last_day, 20)):
            self.assertEqual(coverage_report.calculate_coverage_timeline(who.member)["catchup"]["periods"], [])

    def test_the_catch_up_bills_the_rest_when_the_end_is_withdrawn(self):
        who, start, last_day, amount = self.leaving_4996()
        self.schedule_4996(who).generate_invoice()
        frappe.db.set_value("Membership", who.membership, {"cancellation_date": None, "cancellation_type": None})
        with freeze_time(add_days(last_day, 2)):
            (period,) = coverage_report.calculate_coverage_timeline(who.member)["catchup"]["periods"]
        self.assertEqual(getdate(period["start"]), add_days(last_day, 1))
        self.assertEqual(getdate(period["end"]), calculate_coverage_end("Monthly", start))
        self.assertEqual(flt(period["amount"] + amount, 2), 10.00)

    def test_a_rest_of_one_day_is_billed(self):
        who = self.member_4996()
        start = self.next_start_4996(who)
        end = calculate_coverage_end("Monthly", start)
        self.end_on_4996(who, add_days(end, -1))
        part = self.schedule_4996(who).generate_invoice()
        frappe.db.set_value("Membership", who.membership, {"cancellation_date": None, "cancellation_type": None})
        frappe.db.set_value("Membership Dues Schedule", who.schedule, "next_invoice_date", today())
        shown = payment_dashboard._payment_schedule(who.member).data
        rest = self.schedule_4996(who).generate_invoice()
        self.assertEqual((getdate(rest.custom_coverage_start_date), getdate(rest.custom_coverage_end_date)), (end, end))
        self.assertEqual([row["amount"] for row in shown[:2]], [flt(rest.grand_total, 2), 10.00])
        self.assertEqual(flt(part.grand_total + rest.grand_total, 2), 10.00)

    def test_the_pages_show_no_payment_after_the_last_one(self):
        who, start, last_day, amount = self.leaving_4996()
        # Billing looks at the days that no invoice covers, so a later date on the schedule does not stop it
        frappe.db.set_value("Membership Dues Schedule", who.schedule, "next_invoice_date", add_days(last_day, 1))
        self.assertEqual([max(start, getdate(today()))], self.dates_4996(who))
        frappe.db.set_value("Membership Dues Schedule", who.schedule, "next_invoice_date", start)
        self.assertEqual(self.dates_4996(who), [start])
        last = add_days(calculate_coverage_end("Monthly", start), 10)
        self.end_on_4996(who, last)
        self.assertEqual(len(self.dates_4996(who)), 2)
        (row,) = payment_dashboard._payment_schedule(who.member).data  # it leaves out the date that is past
        self.assertLess(row["amount"], 4.00)
        self.end_on_4996(who, calculate_coverage_end("Monthly", start))
        frappe.db.set_value("Membership Dues Schedule", who.schedule, "next_invoice_date", today())
        (row,) = payment_dashboard._payment_schedule(who.member).data

    def test_the_pages_show_the_rest_when_the_end_moves_later(self):
        """The date on the schedule was set after the shorter invoice, and is past the new last day as well."""
        who = self.member_4996()
        start = self.next_start_4996(who)
        self.request_4996(who, add_days(start, 11))
        part = self.schedule_4996(who).generate_invoice()
        self.assertEqual(getdate(part.custom_coverage_end_date), add_days(start, 11))
        self.assertEqual(self.dates_4996(who), [], "nothing left to bill")
        last_day = add_days(start, 26)
        frappe.db.set_value(
            "Membership Termination Request", {"member": who.member}, "termination_date", last_day
        )
        self.assertGreater(self.schedule_4996(who).next_invoice_date, last_day)
        rest_from = getdate(add_days(start, 12))
        self.assertEqual(self.dates_4996(who), [max(rest_from, getdate(today()))])
        (row,) = payment_dashboard._payment_schedule(who.member).data
        _columns, (reported,) = coverage_report.execute({"member": who.member})
        self.assertEqual(reported["next_invoice_due"], getdate(row["date"]))
        rest = self.schedule_4996(who).generate_invoice()
        self.assertEqual(getdate(rest.custom_coverage_start_date), rest_from)
        self.assertEqual(flt(rest.grand_total, 2), row["amount"])

    def test_the_pages_and_the_report_say_what_is_billed(self):
        """The invoice is made on another day than its period starts: only the billing knows that period."""
        who = self.member_4996()
        start = self.next_start_4996(who)
        # Stated shortcut: billed long after the period began, so that one more would fit before the end
        frappe.db.set_value("Membership Dues Schedule", who.schedule, "next_invoice_date", today())
        last_day = getdate(add_days(max(start, getdate(today())), 14))
        self.request_4996(who, last_day)
        for expected in (1, 0):
            rows = payment_dashboard._payment_schedule(who.member).data
            _columns, (row,) = coverage_report.execute({"member": who.member})
            self.assertEqual(len(rows), expected, rows)
            self.assertEqual(self.dates_4996(who), [getdate(today())] * expected)
            self.assertEqual(row["next_invoice_due"], getdate(today()) if expected else None)
            if expected:
                invoice = self.schedule_4996(who).generate_invoice()
                self.assertEqual(rows[0]["amount"], flt(invoice.grand_total, 2))
                self.assertEqual(getdate(invoice.custom_coverage_end_date), last_day)
                frappe.db.set_value("Membership Dues Schedule", who.schedule, "next_invoice_date", today())

    def test_a_suspended_member_with_a_date_from_mollie_who_returns_is_billed(self):
        who = self.member_4996()
        ended = getdate(add_days(today(), -15))
        frappe.db.set_value("Member", who.member, "status", "Suspended")
        # The day after the day of Mollie, which is also what a cancellation by a person writes
        frappe.db.set_value("Membership", who.membership, "renewal_date", add_days(ended, 1))
        note = self.sync_from_mollie_4996(who, ended)["membership_note"]
        self.assertIn("not changed", note)
        self.assertIsNone(frappe.db.get_value("Membership", who.membership, "cancellation_date"))
        self.assertEqual(frappe.db.get_value("Member", who.member, "member_end_date"), ended)
        self.assertIsNone(last_period.last_day_of_membership(who.member))
        frappe.db.set_value("Membership", who.membership, "renewal_date", add_days(today(), 1))
        frappe.db.set_value("Member", who.member, "status", "Active")
        self.assertEqual(coverage_report.get_membership_periods(who.member)[-1][1], getdate(today()))
        invoice = self.schedule_4996(who).generate_invoice()
        self.assertEqual(flt(invoice.grand_total, 2), 10.00)
        self.assertEqual(
            frappe.db.get_value("Membership", who.membership, "renewal_date"),
            getdate(add_days(invoice.custom_coverage_end_date, 1)),
        )
        membership_module._process_membership_status(who.membership, today())
        self.assertEqual(frappe.db.get_value("Membership", who.membership, "status"), "Active")
        # Paid too late: the membership expires, but that is no cancellation, so the dues schedule goes on
        frappe.db.set_value("Membership", who.membership, "renewal_date", add_days(today(), -1))
        membership_module._process_membership_status(who.membership, today())
        self.assertEqual(self.schedule_4996(who).status, "Active")
        frappe.db.set_value("Membership", who.membership, "status", "Expired")
        self.assertFalse(DuesScheduleLifecycleService._membership_was_cancelled(who.membership))

    def test_mollie_does_not_overwrite_a_cancellation_that_still_has_to_come(self):
        for status in ("Suspended", "Quit"):
            for kind in ("Immediate", "End of Period"):
                with self.subTest(status=status, kind=kind):
                    who = self.member_4996()
                    asked = add_days(today(), 5)
                    membership_module.cancel_membership(who.membership, asked, "moves abroad", kind)
                    last_day = last_period.last_day_of_membership(who.member)
                    self.assertGreaterEqual(last_day, getdate(asked))
                    frappe.db.set_value("Member", who.member, "status", status)
                    for dry_run in (True, False):
                        self.sync_from_mollie_4996(who, getdate(add_days(today(), -15)), dry_run)
                    frappe.db.set_value("Member", who.member, "status", "Active")
                    self.assertEqual(last_period.last_day_of_membership(who.member), last_day)
                    self.assertEqual(
                        frappe.db.get_value("Membership", who.membership, "cancellation_date"), getdate(asked)
                    )

    def sync_from_mollie_4996(self, who, ended, dry_run=False):
        """The repair tool for one member. Mollie is not contacted: only its answer is a stub."""
        service = MollieDebugService.__new__(MollieDebugService)
        service.logger = frappe.logger()
        member = frappe.db.get_value(
            "Member", who.member, ["name", "status", "mollie_customer_id"], as_dict=True
        )
        noted = {}
        # Mock justified: `commit` would leave the rows of this test behind
        with (
            mock.patch.object(service, "_fetch_mollie_cancellation_date", return_value=ended),
            mock.patch.object(frappe.db, "commit"),
        ):
            service._sync_single_member_end_date(
                member, noted, {"updates_needed": 0, "updates_applied": 0}, dry_run
            )
        return noted

    def request_4996(self, who, last_day):
        """Stated shortcut: an approved request, without what the approval does with open invoices."""
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": who.member,
                "termination_type": "Voluntary",
                "termination_reason": "Test reason 4996",
                "termination_date": last_day,
            }
        )
        request.name, request.status = f"TERM-{who.member}", "Approved"
        request.db_insert()

    def dates_4996(self, who):
        schedule = payment_page.get_current_dues_schedule(who.member)
        dates = [getdate(day) for day in payment_page.get_upcoming_dates(schedule, count=20)]
        api = payment_dashboard._payment_schedule(who.member)
        api_dates = [getdate(row["date"]) for row in api.data]
        portal = member_portal.get_payment_status(
            frappe.get_doc("Member", who.member), frappe.get_doc("Membership", who.membership)
        )
        if portal["next_invoice_date"]:
            self.assertEqual(getdate(portal["next_invoice_date"]), dates[0])
        else:
            self.assertEqual(dates, [])
        self.assertTrue(set(api_dates) <= set(dates), (api_dates, dates))
        return dates


class TestAnApproverWithoutRightsOnInvoices4996(LastPeriodCase4996):
    def test_the_invoice_stays_with_a_task(self):
        """A chapter board member may approve a termination, but not cancel an invoice."""
        who = self.member_4996(start=add_days(today(), -40), amount=100.00)
        # Stated shortcut: the first year is no obstacle here
        frappe.db.set_value("Membership", who.membership, "commitment_end_date", None)
        invoice = self.schedule_4996(who).generate_invoice()
        last_day = add_days(invoice.custom_coverage_start_date, 14)
        chapter = self.create_test_chapter()
        self.add_member_to_test_chapter(who.member, chapter.name)
        board = self.create_test_board_member(chapter.name).user
        treasurer = self.create_test_user(
            f"rights-{frappe.generate_hash(length=6)}1@example.org", roles=[Roles.TREASURER]
        ).name
        request = frappe.get_doc(
            {
                "doctype": "Membership Termination Request",
                "member": who.member,
                "termination_type": "Voluntary",
                "termination_reason": "Test reason 4996",
                "termination_date": last_day,
            }
        ).insert()
        frappe.db.set_value(request.doctype, request.name, "status", "Pending")
        with self.set_user(board):
            self.assertFalse(frappe.has_permission("Sales Invoice", "cancel"), "precondition")
            frappe.get_doc(request.doctype, request.name).approve_request("approved")
        self.assertEqual(frappe.db.get_value(request.doctype, request.name, "status"), "Approved")
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "docstatus"), 1)
        self.assertEqual(self.invoices_4996(who)[-1].name, invoice.name)
        self.assertEqual(frappe.db.count("ToDo", {"reference_name": invoice.name, "allocated_to": treasurer}), 1)
