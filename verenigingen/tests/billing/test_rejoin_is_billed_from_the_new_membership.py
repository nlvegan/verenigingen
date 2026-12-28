"""A member who leaves and applies again is billed from the new membership.

Real flow: submit_application -> confirm -> approve_application, a real voluntary termination
(Quit, which writes member_end_date), then the same email applies again and is approved. After
that the old end date must not stop the new membership's first period being billed. Two cases:
the termination was 30 days before the re-join, and the termination date IS the re-join day
(a same-day re-join: the end date equals the start of the new membership).

Plausible wrong fixes these tests are written to catch: an end-date bound that treats an end
date equal to the membership start as live; billing the months away.
"""

import frappe
from frappe.utils import add_days, getdate, today

from verenigingen.tests.integration.test_application_record_approval import SUBMISSION, ApprovalCase
from verenigingen.tests.support.termination_request import execute_real_termination
from verenigingen.verenigingen.report.membership_dues_coverage_analysis import (
    membership_dues_coverage_analysis as report,
)


class TestRejoinIsBilledFromTheNewMembership(ApprovalCase):
    def _approved_member(self, email):
        application = self._stage_and_confirm(email=email)
        result = self._approve_as(
            application, membership_type=self.membership_type.name, chapter=self.chapter.name
        )
        self.assertTrue(result.get("success"), result)
        return frappe.db.get_value(SUBMISSION, application, "member")

    def _quit(self, member, days_before_today):
        old_membership = frappe.db.get_value("Member", member, "current_membership_plan")
        termination_date = add_days(today(), -days_before_today)
        frappe.db.set_value(
            "Membership", old_membership, "commitment_end_date", add_days(termination_date, -30)
        )
        request = execute_real_termination(self, member, termination_date)
        self.assertEqual(request.status, "Executed")
        self.assertEqual(
            getdate(frappe.db.get_value("Member", member, "member_end_date")),
            getdate(termination_date),
            "precondition: the termination wrote the end date",
        )

    def _rejoin(self, member, email):
        application = self._stage_and_confirm(email=email)
        result = self._approve_as(
            application, membership_type=self.membership_type.name, chapter=self.chapter.name
        )
        self.assertTrue(result.get("success"), result)
        self.assertEqual(frappe.db.get_value(SUBMISSION, application, "member"), member)

    def _coverage_starts(self, member):
        customer = frappe.db.get_value("Member", member, "customer")
        return [
            getdate(d)
            for d in frappe.get_all(
                "Sales Invoice",
                filters={"customer": customer, "docstatus": ["!=", 2]},
                pluck="custom_coverage_start_date",
                order_by="custom_coverage_start_date asc",
            )
        ]

    def test_the_first_period_of_the_new_membership_is_billed_after_a_rejoin(self):
        for days_before_today in (30, 0):
            with self.subTest(termination_days_before_rejoin=days_before_today):
                email = f"rejoin-{frappe.generate_hash(length=8)}@example.com"
                member = self._approved_member(email)
                self._quit(member, days_before_today)
                self._rejoin(member, email)
                rejoin_start = getdate(frappe.db.get_value("Member", member, "member_since"))

                result = report.generate_catchup_invoices([{"member": member}])

                self.assertEqual(result["errors"], [], result)
                self.assertIsNone(
                    frappe.db.get_value("Member", member, "member_end_date"),
                    "the old end date is cleared by the approval",
                )
                self.assertEqual(self._coverage_starts(member)[:1], [rejoin_start], result)
