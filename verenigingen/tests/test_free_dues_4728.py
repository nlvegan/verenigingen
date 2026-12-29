"""#4728: dues of 0 are allowed when the Membership Type or the dues schedule template says so.

Set-up shortcuts, stated plainly: the two "Allow dues of €0" ticks are written with
``frappe.db.set_value`` (the field is what a treasurer ticks on the form; the checks read the stored
value). The Item Price rows are made here and the "auto insert Item Price" setting is set here, so the
tests mean the same on a site that carries leftover Item Prices and in CI that has none.
"""

from datetime import date

import frappe
from frappe.utils import flt

from verenigingen.services.billing.invoice_generator import InvoiceGenerator
from verenigingen.services.billing import template_configuration_service as tcs
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.invoice_price_list import get_selling_price_list_for_currency

MINIMUM = 10.0


class FreeDuesCase(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.membership_type = self.create_test_membership_type("FreeDues4728", minimum_amount=MINIMUM)
        self.template = frappe.db.get_value(
            "Membership Dues Schedule",
            {"is_template": 1, "membership_type": self.membership_type.name},
            "name",
        )
        self.member = self.create_test_member(first_name="Free", last_name="Dues", birth_date="1985-05-15")
        self.link_member_to_customer(self.member)
        self.create_test_membership(
            member_name=self.member.name, membership_type_name=self.membership_type.name
        )
        self.schedule_name = frappe.get_all(
            "Membership Dues Schedule",
            filters={"member": self.member.name, "status": "Active", "is_template": 0},
            pluck="name",
            limit=1,
        )[0]
        self.member.reload()

    def _ticks(self, type_tick=0, template_tick=0):
        frappe.db.set_value("Membership Type", self.membership_type.name, "allow_zero_dues", type_tick)
        frappe.db.set_value("Membership Dues Schedule", self.template, "allow_zero_dues", template_tick)

    def _save_rate(self, rate):
        schedule = frappe.get_doc("Membership Dues Schedule", self.schedule_name)
        schedule.dues_rate = rate
        schedule.save()
        return schedule


class TestZeroDuesOnSchedule(FreeDuesCase):
    def test_zero_refused_when_neither_type_nor_template_allows_it(self):
        self._ticks(0, 0)
        with self.assertRaises(frappe.ValidationError) as caught:
            self._save_rate(0)
        self.assertIn("minimum", str(caught.exception).lower())

    def test_zero_accepted_when_only_the_type_allows_it(self):
        self._ticks(1, 0)
        self.assertEqual(flt(self._save_rate(0).dues_rate), 0)

    def test_zero_accepted_when_only_the_template_allows_it(self):
        self._ticks(0, 1)
        self.assertEqual(flt(self._save_rate(0).dues_rate), 0)

    def test_zero_accepted_when_both_allow_it(self):
        self._ticks(1, 1)
        self.assertEqual(flt(self._save_rate(0).dues_rate), 0)

    def test_amount_between_zero_and_minimum_stays_refused_with_both_ticks(self):
        self._ticks(1, 1)
        for rate in (0.01, MINIMUM - 0.01):
            with self.assertRaises(frappe.ValidationError, msg=f"rate {rate}"):
                self._save_rate(rate)

    def test_paying_rates_are_unaffected_by_the_ticks(self):
        self._ticks(1, 1)
        self.assertEqual(flt(self._save_rate(MINIMUM).dues_rate), MINIMUM)
        self.assertEqual(flt(self._save_rate(25).dues_rate), 25)

    def test_a_missing_rate_is_not_a_free_rate(self):
        self._ticks(1, 1)
        with self.assertRaises(frappe.ValidationError):
            self._save_rate(None)

    def test_the_tick_on_the_members_own_schedule_allows_nothing(self):
        self._ticks(0, 0)
        schedule = frappe.get_doc("Membership Dues Schedule", self.schedule_name)
        schedule.allow_zero_dues = 1
        schedule.dues_rate = 0
        with self.assertRaises(frappe.ValidationError):
            schedule.save()
        # the helper itself, handed a row that carries the tick
        own_row = frappe._dict(
            dues_rate=0, membership_type=self.membership_type.name, template_reference=None, allow_zero_dues=1
        )
        self.assertTrue(tcs.rate_is_below_minimum(own_row, MINIMUM))

    def test_template_the_schedule_was_made_from_counts_not_only_the_default(self):
        other_type = self.create_test_membership_type("FreeDues4728b", minimum_amount=MINIMUM)
        other_template = frappe.db.get_value(
            "Membership Dues Schedule", {"is_template": 1, "membership_type": other_type.name}, "name"
        )
        frappe.db.set_value("Membership Dues Schedule", other_template, "allow_zero_dues", 1)
        self._ticks(0, 0)
        row = frappe._dict(dues_rate=0, membership_type=self.membership_type.name)
        self.assertTrue(tcs.rate_is_below_minimum(row, MINIMUM))
        row.template_reference = other_template
        self.assertFalse(tcs.rate_is_below_minimum(row, MINIMUM))
        # a tick on a row that is not a template is not read
        frappe.db.set_value("Membership Dues Schedule", other_template, "is_template", 0)
        self.assertFalse(tcs.zero_dues_allowed(self.membership_type.name, other_template))

    def test_type_with_minimum_zero_keeps_accepting_zero(self):
        frappe.db.set_value("Membership Type", self.membership_type.name, "minimum_amount", 0)
        frappe.db.set_value("Membership Dues Schedule", self.template, "minimum_amount", 0)
        self._ticks(0, 0)
        self.assertEqual(flt(self._save_rate(0).dues_rate), 0)

    def test_maintenance_report_flags_zero_only_where_not_allowed(self):
        from verenigingen.api.schedule_maintenance import _categorize_active_schedules

        frappe.db.set_value("Membership Dues Schedule", self.schedule_name, "dues_rate", 0)
        self._ticks(0, 0)
        flagged = [row["name"] for row in _categorize_active_schedules()["inappropriate_zero_rates"]]
        self.assertIn(self.schedule_name, flagged)
        self._ticks(0, 1)
        flagged = [row["name"] for row in _categorize_active_schedules()["inappropriate_zero_rates"]]
        self.assertNotIn(self.schedule_name, flagged)


class TestInvoiceOfZeroSchedule(FreeDuesCase):
    """An Item Price exists for the dues item and ERPNext inserts one for the first paying invoice."""

    def setUp(self):
        super().setUp()
        self._ticks(1, 0)
        self.schedule = frappe.get_doc("Membership Dues Schedule", self.schedule_name)
        self.generator = InvoiceGenerator(self.schedule)
        income, expense, _cost_center = self.generator._get_invoice_accounts(self.member)
        self.item_code = self.generator._create_membership_dues_item(income, expense)
        currency = frappe.get_cached_value(
            "Company", frappe.get_single("Verenigingen Settings").company, "default_currency"
        )
        self.price_list = get_selling_price_list_for_currency(currency, self.member.customer)
        # own state: no leftover price for this item, then one of 30 (another member's payment)
        frappe.db.delete("Item Price", {"item_code": self.item_code, "price_list": self.price_list})
        frappe.get_doc(
            {
                "doctype": "Item Price",
                "item_code": self.item_code,
                "price_list": self.price_list,
                "price_list_rate": 30,
                "selling": 1,
            }
        ).insert(ignore_permissions=True)
        frappe.db.set_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing", 1)

    def _generate(self, rate, year):
        self.generator.dues_rate = rate
        return self.generator.generate_invoice(
            coverage_start=date(year, 1, 1), coverage_end=date(year, 12, 31), member_doc=self.member
        )

    def test_zero_schedule_is_invoiced_zero_although_an_item_price_exists(self):
        result = self._generate(0, 2025)
        self.assertTrue(result.success, result.error_message)
        invoice = result.data
        self.assertEqual(flt(invoice.items[0].rate), 0)
        self.assertEqual(flt(invoice.grand_total), 0)

    def test_zero_invoice_is_settled_and_stays_out_of_unpaid_lists(self):
        invoice = self._generate(0, 2025).data
        fresh = frappe.db.get_value(
            "Sales Invoice", invoice.name, ["docstatus", "outstanding_amount", "status"], as_dict=True
        )
        self.assertEqual((fresh.docstatus, flt(fresh.outstanding_amount), fresh.status), (1, 0, "Paid"))
        unpaid = frappe.get_all(
            "Sales Invoice",
            filters={"name": invoice.name, "outstanding_amount": [">", 0]},
            pluck="name",
        )
        self.assertEqual(unpaid, [])

    def test_paying_member_on_the_same_item_still_pays_the_own_rate(self):
        result = self._generate(25, 2024)
        self.assertTrue(result.success, result.error_message)
        self.assertEqual(flt(result.data.items[0].rate), 25)
        self.assertEqual(flt(result.data.grand_total), 25)

    def test_free_member_after_a_paying_invoice_is_still_free(self):
        self.assertEqual(flt(self._generate(25, 2024).data.grand_total), 25)
        self.assertEqual(flt(self._generate(0, 2025).data.grand_total), 0)

    def test_an_invoice_of_a_zero_schedule_that_comes_to_more_is_refused_and_not_kept(self):
        self.generator.dues_rate = 30
        income, expense, cost_center = self.generator._get_invoice_accounts(self.member)
        draft = self.generator._build_invoice_document(
            member_doc=self.member,
            coverage_start=date(2023, 1, 1),
            coverage_end=date(2023, 12, 31),
            income_account=income,
            expense_account=expense,
            cost_center=cost_center,
            item_code=self.item_code,
            payment_config=self.generator._get_payment_configuration(self.member),
        )
        self.assertEqual(flt(draft.grand_total), 30)
        name = draft.name
        self.generator.dues_rate = 0
        refusal = self.generator._refuse_if_not_free(draft)
        self.assertIn("dues of 0", refusal)
        self.assertFalse(frappe.db.exists("Sales Invoice", name))
        # control: a paying schedule is never refused
        self.generator.dues_rate = 30
        self.assertIsNone(self.generator._refuse_if_not_free(draft))
