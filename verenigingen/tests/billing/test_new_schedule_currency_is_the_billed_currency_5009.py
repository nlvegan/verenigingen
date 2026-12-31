# -*- coding: utf-8 -*-
"""A schedule made without a template gets the currency its invoices are made in (#5009).

The dues invoice is always made in the default currency of the company in Verenigingen Settings, with
the schedule's number as it stands. Two routes wrote a fixed "EUR" on the schedule instead, so on a
company in another currency the schedule said EUR and the invoice said the company's.

These tests cover those two routes. That a currency copied from a template or sent with a save is
replaced by the company's as well (the decision on #5009) is in
test_schedule_currency_is_the_companys_5009.
"""

import frappe

from verenigingen.services.billing import dues_schedule_auto_creator
from verenigingen.services.billing.dues_currency import dues_invoice_currency
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.report.members_without_dues_schedule import (
    members_without_dues_schedule as report,
)


class TestNewScheduleCurrencyIsTheBilledCurrency5009(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.company_currency = frappe.db.get_value("Company", self.settings_company, "default_currency")
        # The harness company is in INR. On an EUR company the old fixed "EUR" would pass every test here.
        self.assertTrue(self.company_currency)
        self.assertNotEqual(self.company_currency, "EUR", "these tests need a company that is not in EUR")

    def test_the_billed_currency_is_that_of_the_settings_company(self):
        self.assertEqual(dues_invoice_currency(), self.company_currency)

    def test_a_type_without_a_template_gives_the_billed_currency(self):
        """SHORTCUT: the template is taken off the type in memory only; a saved type always has one."""
        membership_type = self.create_test_membership_type(minimum_amount=5.0, billing_period="Monthly")
        membership_type.dues_schedule_template = None

        terms = dues_schedule_auto_creator._standard_terms(membership_type)

        self.assertEqual(terms.currency, self.company_currency)

    def test_the_schedule_the_report_action_makes_is_in_the_billed_currency(self):
        membership_type = self.create_test_membership_type(is_active=1, billing_period="Monthly")
        member = self.create_test_member(
            first_name="Cur",
            last_name=f"Rency{frappe.generate_hash(length=4)}",
            email=f"currency5009.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
            auto_create_customer=True,
        )
        member.reload()
        self.assertTrue(member.customer, "the action refuses a member without a customer")
        membership = self.create_test_membership(member=member.name, membership_type=membership_type.name)
        # So that the action's own block builds the schedule, not the membership's submit.
        membership.flags.skip_dues_schedule_creation = True
        membership.submit()
        self.track_doc("Membership", membership.name)

        info = report._membership_type_dues_info(membership_type.name)
        entry = report._create_membership_and_schedule(member.name, frappe.get_doc("Member", member.name), info)

        self.assertTrue(entry["success"], entry)
        self.assertEqual(
            frappe.db.get_value("Membership Dues Schedule", entry["schedule"], "currency"),
            self.company_currency,
        )
