"""#3598: a pending End-of-Period cancellation stops the schedule invoicing a period that starts at or after the end.

cancel_membership(..., "End of Period") leaves the Membership and its dues schedule Active and stores the
REQUEST date in cancellation_date; the end of the period is the Membership's renewal_date (the expiry job
finishes the cancellation there). The schedule used to bill the next period anyway, for a member who had
asked to leave at period end.

Real flow: submit_application as Guest -> confirm link -> approve_application as staff (creates the
Membership, its schedule and the first invoice) -> cancel_membership as an administrator -> the schedule's own
generate_invoice. Stated shortcut: the approval runs under freeze_time so that the first period began in the
past and the renewal date is near (the clock is not frozen afterwards, so the cancellation and the generation
run on the site's real today). generate_invoice itself is not gated on the advance window (the bulk service
does that), so calling it stands in for the scheduler's step inside the window.
"""

import frappe
from frappe.utils import add_days, add_months, getdate, today
from freezegun import freeze_time

from verenigingen.tests.integration.test_application_record_approval import ApprovalCase
from verenigingen.verenigingen.doctype.membership import membership as membership_module


class TestPendingEndOfPeriodCancellationStopsInvoicing3598(ApprovalCase):
    def _eop_member_3598(self, billing_period, months_ago, create_invoice=True):
        """Approve a member as if `months_ago` months back; returns (member, membership name, schedule name)."""
        self.membership_type = self.factory.ensure_membership_type(
            f"EoP Type {frappe.generate_hash(length=6)}", {"amount": 25.00, "billing_period": billing_period}
        )
        self.membership_type.get_or_create_membership_item()
        application = self._stage_and_confirm(selected_membership_type=self.membership_type.name)
        with freeze_time(add_months(today(), -months_ago)):
            result = self._approve_as(application, create_invoice=create_invoice)
        member = result["member"]
        membership = frappe.get_all("Membership", {"member": member, "docstatus": 1}, pluck="name")[0]
        schedule = frappe.get_all(
            "Membership Dues Schedule", {"member": member, "is_template": 0, "status": "Active"}, pluck="name"
        )[0]
        return member, membership, schedule

    def _cancel_3598(self, membership, cancellation_type):
        with self.as_user(self.admin_user.email):
            membership_module.cancel_membership(membership, today(), "3598", cancellation_type)

    def _invoices_3598(self, member):
        return frappe.get_all(
            "Sales Invoice",
            {"member": member, "docstatus": 1},
            ["name", "custom_coverage_start_date", "custom_coverage_end_date"],
            order_by="custom_coverage_start_date asc",
        )

    def _generate_3598(self, schedule_name):
        return frappe.get_doc("Membership Dues Schedule", schedule_name).generate_invoice()

    # ------------------------------------------------------------------ the defect

    def test_the_period_starting_at_the_end_of_a_pending_cancellation_is_not_invoiced(self):
        member, membership, schedule = self._eop_member_3598("Annual", months_ago=11)
        renewal_date = getdate(frappe.db.get_value("Membership", membership, "renewal_date"))
        self.assertEqual(len(self._invoices_3598(member)), 1, "precondition: the first period is invoiced")
        self._cancel_3598(membership, "End of Period")
        doc = frappe.get_doc("Membership", membership)
        self.assertEqual(
            (doc.status, doc.cancellation_type, getdate(doc.cancellation_date), getdate(doc.renewal_date)),
            ("Active", "End of Period", getdate(today()), renewal_date),
            "precondition: the request date is stored apart from the end",
        )
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule, "status"), "Active")

        refused = self._generate_3598(schedule)

        self.assertIsNone(refused)
        invoices = self._invoices_3598(member)
        self.assertEqual(len(invoices), 1, f"no invoice for the period after the end, got {invoices}")
        allowed, reason = frappe.get_doc("Membership Dues Schedule", schedule).can_generate_invoice()
        self.assertFalse(allowed)
        self.assertIn("End of Period", reason)

    # ------------------------------------------------------------------ controls

    def test_a_member_without_a_cancellation_is_still_invoiced_for_the_next_period(self):
        member, membership, schedule = self._eop_member_3598("Annual", months_ago=11)
        renewal_date = getdate(frappe.db.get_value("Membership", membership, "renewal_date"))

        invoice = self._generate_3598(schedule)

        self.assertIsNotNone(invoice)
        self.assertEqual(getdate(invoice.custom_coverage_start_date), renewal_date)
        self.assertEqual(len(self._invoices_3598(member)), 2)

    def test_an_end_of_period_member_is_still_invoiced_for_the_current_period_not_yet_invoiced(self):
        member, membership, schedule = self._eop_member_3598("Annual", months_ago=11, create_invoice=False)
        start = getdate(frappe.db.get_value("Membership", membership, "start_date"))
        renewal_date = getdate(frappe.db.get_value("Membership", membership, "renewal_date"))
        self.assertEqual(self._invoices_3598(member), [], "precondition: nothing invoiced yet")
        self._cancel_3598(membership, "End of Period")

        invoice = self._generate_3598(schedule)

        self.assertIsNotNone(invoice, "the current period still has to be billed")
        self.assertEqual(getdate(invoice.custom_coverage_start_date), start)
        self.assertLess(getdate(invoice.custom_coverage_start_date), renewal_date)

    def test_an_end_of_period_member_is_still_invoiced_for_a_later_period_that_starts_before_the_end(self):
        """Monthly: the next month starts well before the renewal date, so cancelling at period end does not
        stop the dues of the months in between (this is what a cancellation_date-as-the-end fix would break)."""
        member, membership, schedule = self._eop_member_3598("Monthly", months_ago=1)
        renewal_date = getdate(frappe.db.get_value("Membership", membership, "renewal_date"))
        self._cancel_3598(membership, "End of Period")

        invoice = self._generate_3598(schedule)

        self.assertIsNotNone(invoice)
        self.assertLess(getdate(invoice.custom_coverage_start_date), renewal_date)
        self.assertEqual(len(self._invoices_3598(member)), 2)

    def test_an_immediate_cancellation_still_stops_invoicing_through_the_cancelled_schedule(self):
        member, membership, schedule = self._eop_member_3598("Annual", months_ago=11)
        self._cancel_3598(membership, "Immediate")
        self.assertEqual(frappe.db.get_value("Membership Dues Schedule", schedule, "status"), "Cancelled")

        allowed, reason = frappe.get_doc("Membership Dues Schedule", schedule).can_generate_invoice()

        self.assertFalse(allowed)
        self.assertEqual(reason, "Schedule is not active", "unchanged: the schedule itself is refused")
        self.assertEqual(len(self._invoices_3598(member)), 1)
