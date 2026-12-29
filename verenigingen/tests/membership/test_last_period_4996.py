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

from verenigingen.api.manual_invoice_generation import generate_manual_invoice
from verenigingen.services.billing import last_period
from verenigingen.services.billing.billing_period_calculator import calculate_coverage_end
from verenigingen.services.billing.bulk_invoice_generation_service import (
    BulkGenerationResult,
    BulkInvoiceGenerationService,
)
from verenigingen.services.billing.invoice_generator import InvoiceGenerator
from verenigingen.tests.integration.test_application_record_approval import ApprovalCase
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
            f"Last Period {frappe.generate_hash(length=6)}", {"amount": amount, "billing_period": billing_period}
        )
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
