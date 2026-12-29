# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""A member who comes back is not invoiced twice for one period, and no period is left out (#4966).

Real flows: application, approval with its invoice, termination, coming back, and the daily invoice job.
"""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return
from freezegun import freeze_time
from frappe.utils import add_days, add_months, flt, getdate, today

from verenigingen.api.membership_application_review import retry_application_invoice
from verenigingen.mijnrood_sync.services.event_application.application_sync_service import MijnRoodApplicationSyncService
from verenigingen.services.billing.bulk_invoice_generation_service import (
    BulkGenerationResult,
    BulkInvoiceGenerationService,
)
from verenigingen.services.csv_import.membership_import_service import get_membership_import_service
from verenigingen.services.member.approval.membership_creation_service import MembershipCreationService
from verenigingen.tests.integration.test_rejoin_keeps_price_per_period_4908 import SCHEDULE, SUBMISSION, Rejoin4908
from verenigingen.tests.support.termination_request import execute_real_termination
from verenigingen.tests.utils.reminder_mail_state import ensure_outgoing_email_account
from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import DuesPaymentProcessor


class Rejoin4966(Rejoin4908):
    def _left_4966(self, days_ago=0, amount=None, paid=False, cancel_open=0):
        """Joined ``days_ago`` for 15 a month, got the first invoice, and left today. Returns (member, invoice).

        A termination cancels an open invoice by default (#4648). Staff can switch that off; these tests do,
        unless ``cancel_open`` is None (the default).
        """
        self.email = self._fresh_applicant_email()
        # Not frozen for today: that is 0:00 UTC, which can be later than now in the time zone of the site
        with freeze_time(add_days(today(), -days_ago)) if days_ago else nullcontext():
            member = self._approve_as(self._apply_4908(self.monthly, amount), create_invoice=True)["member"]
        membership = frappe.db.get_value("Membership", {"member": member, "docstatus": 1})
        frappe.db.set_value("Membership", membership, "commitment_end_date", add_days(today(), -days_ago - 1))
        (invoice,) = self._invoices_4966(member)
        if paid:
            self._pay_4966(invoice.name)
        execute_real_termination(self, member, today(), cancel_outstanding_invoices=cancel_open)
        return member, invoice.name

    def _invoices_4966(self, member):
        return frappe.get_all(
            "Sales Invoice",
            filters={"member": member, "docstatus": 1, "is_return": 0},
            fields=["name", "grand_total", "custom_coverage_start_date as start", "custom_coverage_end_date as end"],
            order_by="custom_coverage_start_date, creation",
        )

    def _pay_4966(self, invoice, amount=15, written_off=0):
        """A Payment Entry; ``written_off`` is a part of ``amount`` that did not come in."""
        payment = get_payment_entry("Sales Invoice", invoice, party_amount=amount)
        payment.update({"reference_no": "4966", "reference_date": today()})
        if written_off:
            payment.paid_amount = payment.received_amount = amount - written_off
            payment.append(
                "deductions",
                {
                    "account": self._expense_account_4966(payment.company),
                    "cost_center": frappe.db.get_value("Company", payment.company, "cost_center"),
                    "amount": written_off,
                },
            )
        payment.insert()
        payment.submit()
        return payment

    def _expense_account_4966(self, company):
        return frappe.db.get_value(
            "Account", {"company": company, "root_type": "Expense", "is_group": 0, "account_type": ["is", "not set"]}
        )

    def _journal_entry_4966(self, invoice, amount=15):
        """A write-off as a treasurer books it."""
        doc = frappe.get_doc("Sales Invoice", invoice)
        cost_center = frappe.db.get_value("Company", doc.company, "cost_center")
        entry = frappe.get_doc(
            {
                "doctype": "Journal Entry",
                "company": doc.company,
                "posting_date": today(),
                "voucher_type": "Write Off Entry",
                "accounts": [
                    {
                        "account": doc.debit_to,
                        "party_type": "Customer",
                        "party": doc.customer,
                        "credit_in_account_currency": amount,
                        "reference_type": "Sales Invoice",
                        "reference_name": invoice,
                        "cost_center": cost_center,
                    },
                    {
                        "account": self._expense_account_4966(doc.company),
                        "debit_in_account_currency": amount,
                        "cost_center": cost_center,
                    },
                ],
            }
        ).insert()
        entry.submit()
        return entry

    def _mollie_invoice_4966(self, member, old, membership_type):
        """As the Mollie dues route makes it, without a link to the membership, in place of ``old``."""
        doc = frappe.get_doc("Sales Invoice", old)
        doc.cancel()
        name = DuesPaymentProcessor()._create_simple_invoice(
            frappe.get_doc("Member", member),
            membership_type.name,
            getdate(doc.custom_coverage_start_date),
            getdate(doc.custom_coverage_end_date),
            15,
            getdate(today()),
        )
        self.assertFalse(frappe.db.get_value("Sales Invoice", name, "membership"), "fixture")
        return name

    def _daily_job_4966(self, member):
        """The job for this member's schedules only."""
        names = frappe.get_all(SCHEDULE, {"member": member, "is_template": 0, "status": "Active"}, pluck="name")
        job = BulkInvoiceGenerationService()
        # Mock justified: Infrastructure - the job commits per schedule, which would keep the test's data
        with patch("frappe.db.commit"):
            job._process_sequential(names, job.calculate_cutoff_date(), False, BulkGenerationResult())

    def assert_each_day_once_4966(self, member, first_day, months=3):
        """Run the job on each day of a new period: every day from ``first_day`` is invoiced exactly once."""
        for month in range(months):
            for day in (0, 1, 15):
                with freeze_time(add_days(add_months(today(), month), day)):
                    self._daily_job_4966(member)
        rows = self._invoices_4966(member)
        self.assertGreaterEqual(getdate(rows[-1].end), getdate(add_months(today(), months - 1)), rows)
        self.assertEqual(getdate(rows[0].start), getdate(first_day), rows)
        for before, after in zip(rows, rows[1:]):
            self.assertEqual(getdate(after.start), getdate(add_days(before.end, 1)), rows)
        return rows

    # ---------------------------------------------------------------- the ways to come back
    # Not the Procurios membership import: it refuses a member on Quit (#4934)

    def application(self, member):
        return self._approve_as(self._apply_4908(self.monthly), create_invoice=True)

    def mijnrood(self, member):
        name = self._apply_4908(self.monthly)
        frappe.db.set_value(SUBMISSION, name, "source", "MijnRood")
        service = "verenigingen.mijnrood_sync.services.event_application.application_sync_service"
        # Mock justified: External Service - the row of MijnRood, and SMTP
        with patch(f"{service}.update_pending_application"), patch("frappe.sendmail"), patch(
            "verenigingen.utils.csv.data_transformers.determine_membership_type_for_csv_import",
            return_value=self.monthly.name,
        ):
            result = MijnRoodApplicationSyncService()._approve_pending_application(
                name, {"id": 1}, {"id": 2}, {}, SimpleNamespace(name="event 4966")
            )
        self.assertEqual(result, {"member": member})

    def staff_form(self, member):
        self._staff_form_4908(member, self.monthly)
        self._active_again_4966(member)

    def csv(self, member):
        row = {"membership_type": self.monthly.name, "member_since": today(), "dues_rate": 15}
        get_membership_import_service().create_membership_from_csv(frappe.get_doc("Member", member), row)
        self._active_again_4966(member)

    def _active_again_4966(self, member):
        """Shortcut: the form and the CSV leave the member on Quit, and then the job makes no invoices at all."""
        for membership in frappe.get_all("Membership", {"member": member}, pluck="name"):
            self._track_membership_4908(membership)
        frappe.db.set_value("Member", member, "status", "Active")


class TestEachPeriodOnce4966(Rejoin4966):
    def test_every_way_to_come_back(self):
        for route in (self.application, self.mijnrood, self.staff_form, self.csv):
            for days_ago in (0, 10):
                with self.subTest(route=route.__name__, days_ago=days_ago):
                    member, invoice = self._left_4966(days_ago)
                    route(member)
                    self.assertEqual([row.name for row in self._invoices_4966(member)], [invoice])
                    self.assert_each_day_once_4966(member, add_days(today(), -days_ago))

    def test_a_termination_with_the_default_settings(self):
        """A paid invoice stays and is used. An open one is cancelled (#4648), so there is a new one from today."""
        for route in (self.application, self.mijnrood, self.staff_form, self.csv):
            for paid in (True, False):
                with self.subTest(route=route.__name__, paid=paid):
                    member, old = self._left_4966(10, paid=paid, cancel_open=None)
                    self.assertEqual(frappe.db.get_value("Sales Invoice", old, "docstatus"), 1 if paid else 2)
                    route(member)
                    rows = self.assert_each_day_once_4966(member, add_days(today(), -10 if paid else 0))
                    self.assertEqual(rows[0].name == old, paid)

    def test_after_the_period_the_new_one_starts_today(self):
        for route in (self.application, self.staff_form):
            with self.subTest(route=route.__name__):
                member, old = self._left_4966(40)
                route(member)
                self._daily_job_4966(member)
                rows = self._invoices_4966(member)
                self.assertEqual((len(rows), rows[0].name, getdate(rows[1].start)), (2, old, getdate(today())))

    def test_the_last_day_of_the_period_and_the_day_after(self):
        joined = add_days(add_months(today(), -1), 1)
        while getdate(add_days(add_months(joined, 1), -1)) != getdate(today()):
            joined = add_days(joined, 1)  # after a short month
        days_ago = (getdate(today()) - getdate(joined)).days
        for more, invoices in ((0, 1), (1, 2)):
            with self.subTest(days_after=more):
                member, old = self._left_4966(days_ago + more)
                self.application(member)
                rows = self._invoices_4966(member)
                self.assertEqual(getdate(rows[0].end), getdate(add_days(today(), -more)), "fixture")
                self.assertEqual((rows[0].name, len(rows)), (old, invoices))
                self.assert_each_day_once_4966(member, rows[0].start)

    def test_a_paid_period_is_not_invoiced_again(self):
        member, invoice = self._left_4966()
        self._pay_4966(invoice)
        self.application(member)
        self.assertEqual([row.name for row in self._invoices_4966(member)], [invoice])
        self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount"), 0)
        self.assert_each_day_once_4966(member, today())

    def test_staff_read_why_there_is_no_new_invoice(self):
        member, invoice = self._left_4966()
        result = self.application(member)
        self.assertEqual((result["invoice"], bool(result.get("invoice_failed"))), (invoice, False))
        self.assertIn(f"No new invoice was made: {invoice}", result["message"])
        self.assertFalse(
            frappe.db.get_value(SUBMISSION, {"member": member, "invoice_failed_on": ["is", "set"]}), "nothing to retry"
        )

    def test_a_first_application_says_that_the_invoice_was_sent(self):
        result = self._approve_as(self._apply_4908(self.monthly), create_invoice=True)
        self.assertIn("Invoice sent to applicant", result["message"])
        self.assertNotIn("Note: invoice", result["message"])

    def test_an_invoice_that_is_open_for_a_part(self):
        def partly_paid(name):
            self._pay_4966(name, 5)

        def payment_returned(name):
            self._pay_4966(name).cancel()

        def write_off_undone(name):
            self._journal_entry_4966(name).cancel()

        for change, still_open in ((partly_paid, 10), (payment_returned, 15), (write_off_undone, 15)):
            with self.subTest(change=change.__name__):
                member, invoice = self._left_4966()
                change(invoice)
                self.application(member)
                self.assertEqual([row.name for row in self._invoices_4966(member)], [invoice])
                self.assertEqual(frappe.db.get_value("Sales Invoice", invoice, "outstanding_amount"), still_open)

    def test_an_invoice_that_mollie_made_without_a_link_to_the_membership(self):
        member, old = self._left_4966(10)
        invoice = self._mollie_invoice_4966(member, old, self.monthly)
        self._pay_4966(invoice)
        self.application(member)
        self.assertEqual([row.name for row in self._invoices_4966(member)], [invoice])
        self.assert_each_day_once_4966(member, add_days(today(), -10))

    def test_the_retry_says_that_the_invoice_already_existed(self):
        """The approval could not make an invoice, for example because the company was not set."""
        ensure_outgoing_email_account(self)
        for undo, message in (
            (None, "The invoice already existed"),
            (self._journal_entry_4966, "Invoice created and the approval email sent to the applicant. Note: invoice"),
        ):
            with self.subTest(message=message):
                member, old = self._left_4966()
                if undo:
                    undo(old)
                application = self._apply_4908(self.monthly)
                # Mock justified: Infrastructure - a failure while the approval looks at the invoices
                with patch.object(MembershipCreationService, "_invoice_that_covers", side_effect=ValueError("4966")):
                    self.expectErrorLog("Membership Invoice Creation Failed")
                    self.assertTrue(self._approve_as(application, create_invoice=True)["invoice_failed"])
                with self.as_user(self.admin_user.email):
                    result = retry_application_invoice(application)
                self.assertIn(message, result["message"])
                self.assertEqual(result["invoice"] == old, not undo)

    def test_the_retry_does_not_guess_the_period_of_the_schedule(self):
        """Shortcut: written directly. Without a certain period, the earlier invoice is not known to be the same."""
        ensure_outgoing_email_account(self)
        for terms in (
            {"billing_frequency": ""},
            {"billing_frequency": "Custom", "custom_frequency_number": 0, "custom_frequency_unit": "Months"},
            {"billing_frequency": "Custom", "custom_frequency_number": 1, "custom_frequency_unit": ""},
            {"status": "Cancelled"},
        ):
            with self.subTest(terms=terms):
                member, old = self._left_4966()
                application = self._apply_4908(self.monthly)
                # Mock justified: Infrastructure - a failure while the approval looks at the invoices
                with patch.object(MembershipCreationService, "_invoice_that_covers", side_effect=ValueError("4966")):
                    self.expectErrorLog("Membership Invoice Creation Failed")
                    self.assertTrue(self._approve_as(application, create_invoice=True)["invoice_failed"])
                frappe.db.set_value(SCHEDULE, {"member": member, "is_template": 0}, terms)
                with self.as_user(self.admin_user.email):
                    result = retry_application_invoice(application)
                self.assertNotEqual(result["invoice"], old)
                self.assertIn(f"Note: invoice {old} from before", result["message"])


class TestNothingIsMissed4966(Rejoin4966):
    """The approval invoices as before if the earlier invoice is not the same, or does not count any more."""

    def _new_invoice_4966(self, member, old, membership_type=None, amount=None):
        result = self._approve_as(self._apply_4908(membership_type or self.monthly, amount), create_invoice=True)
        self.assertNotEqual(result["invoice"], old)
        new = frappe.get_doc("Sales Invoice", result["invoice"])
        self.assertEqual((new.docstatus, getdate(new.custom_coverage_start_date)), (1, getdate(today())))
        return flt(new.grand_total)

    def test_an_invoice_that_was_cancelled_or_credited(self):
        def cancelled(name):
            frappe.get_doc("Sales Invoice", name).cancel()

        def credited(name):
            make_sales_return(name).insert().submit()

        def credit_note_in_draft(name):
            make_sales_return(name).insert()

        for undo, told in ((cancelled, False), (credited, True), (credit_note_in_draft, True)):
            with self.subTest(undo=undo.__name__):
                member, old = self._left_4966()
                undo(old)
                result = self.application(member)
                self.assertNotEqual(result["invoice"], old)
                self.assertEqual(f"Note: invoice {old} from before" in result["message"], told, result["message"])
                self.assertEqual("Note: invoice" in result["message"], told, result["message"])
                new = frappe.get_doc("Sales Invoice", result["invoice"])
                self.assertEqual((new.grand_total, getdate(new.custom_coverage_start_date)), (15, getdate(today())))

    def test_an_invoice_that_was_written_off_does_not_count_as_paid(self):
        def written_off(name):
            self._journal_entry_4966(name)

        def partly_paid_partly_written_off(name):
            self._pay_4966(name, 10)
            self._journal_entry_4966(name, 5)

        def written_off_for_a_part(name):
            self._journal_entry_4966(name, 5)

        def written_off_in_the_payment(name):
            self._pay_4966(name, 15, written_off=5)

        for change, still_open in (
            (written_off, 0),
            (partly_paid_partly_written_off, 0),
            (written_off_for_a_part, 10),
            (written_off_in_the_payment, 0),
        ):
            with self.subTest(change=change.__name__):
                member, old = self._left_4966()
                change(old)
                self.assertEqual(frappe.db.get_value("Sales Invoice", old, "outstanding_amount"), still_open)
                result = self.application(member)
                self.assertNotEqual(result["invoice"], old)
                self.assertIn(f"Invoice sent to applicant. Note: invoice {old} from before", result["message"])
                self.assertEqual(len(self._invoices_4966(member)), 2)

    def test_an_invoice_of_mollie_for_another_type(self):
        other = self._type_4908("Other 4966", "Monthly", 15, minimum=5)
        member, old = self._left_4966()
        self._new_invoice_4966(member, self._mollie_invoice_4966(member, old, other))

    def test_an_invoice_for_a_later_period_does_not_cover_today(self):
        """Shortcut: written directly, as for a period that was invoiced in advance."""
        member, old = self._left_4966()
        start = add_days(today(), 1)
        end = add_days(add_months(start, 1), -1)
        frappe.db.set_value(
            "Sales Invoice", old, {"custom_coverage_start_date": start, "custom_coverage_end_date": end}
        )
        self._new_invoice_4966(member, old)

    def test_an_earlier_invoice_that_staff_cancel_after_the_return(self):
        member, old = self._left_4966()
        self.application(member)
        frappe.get_doc("Sales Invoice", old).cancel()
        self.assert_each_day_once_4966(member, today())

    def test_another_amount_type_or_frequency(self):
        same_price = self._type_4908("Other 4966", "Monthly", 15, minimum=5)
        for name, membership_type, amount, billed in (
            ("amount", None, 22, 22),
            ("type", same_price, None, 15),
            ("type and frequency", self.yearly, None, 120),
        ):
            with self.subTest(name):
                member, old = self._left_4966()
                self.assertEqual(self._new_invoice_4966(member, old, membership_type, amount), billed)

    def test_another_frequency_of_the_same_type(self):
        member, old = self._left_4966()
        weekly = self._template_4908(self.monthly, "Weekly", 15)
        result = self._approve_as(self._apply_4908(self.monthly, template=weekly), create_invoice=True)
        self.assertNotEqual(result["invoice"], old)

    def test_an_invoice_that_is_a_draft_or_of_another_customer_or_member(self):
        """Shortcut: written directly; the daily job reads the invoices of the customer."""
        other = self._left_4966()[0]
        for values in ({"docstatus": 0}, {"customer": frappe.db.get_value("Member", other, "customer")}, {"member": other}):
            with self.subTest(values=values):
                member, old = self._left_4966()
                frappe.db.set_value("Sales Invoice", old, values)
                self._new_invoice_4966(member, old)
