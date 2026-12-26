"""#4975: an amount comes from the membership type or its plan; never from the code.

The repair button of the report "Members Without Dues Schedule" gave a free member a schedule of 15.
An amount that was agreed with the member is the subject of #4903. Everything runs through the real whitelisted action.
"""

import re

import frappe
from frappe.utils import flt

from verenigingen.templates.pages import membership_adjustment
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen.report.members_without_dues_schedule import (
    members_without_dues_schedule as report,
)

PLAN = "Membership Dues Schedule"
TYPE = "Membership Type"


class NoMadeUpAmountsCase(VereningingenTestCase):
    def _type(self, rate=0, suggested=0, minimum=0, mode="Fixed", **fields):
        """A type with exactly these amounts, also where a save would refuse them today."""
        doc = self.create_test_membership_type(is_active=1, billing_period="Monthly", **fields)
        doc.reload()
        frappe.db.set_value(TYPE, doc.name, "minimum_amount", minimum)
        frappe.db.set_value(
            PLAN,
            doc.dues_schedule_template,
            {
                "contribution_mode": mode,
                "dues_rate": rate,
                "suggested_amount": suggested,
                "minimum_amount": minimum,
            },
        )
        return doc.reload()

    def _member_4975(self):
        member = self.create_test_member(
            first_name="Amount",
            last_name=f"Own{frappe.generate_hash(length=4)}",
            email=f"amount4975.{frappe.generate_hash(length=6)}@test.invalid",
            status="Active",
            auto_create_customer=True,
        )
        return member.reload()

    def _membership(self, member, membership_type, schedule=False):
        """An active membership; ``schedule=False``: its schedule was never made."""
        membership = self.create_test_membership(member=member.name, membership_type=membership_type.name)
        membership.flags.skip_dues_schedule_creation = not schedule
        membership.submit()
        self.track_doc("Membership", membership.name)
        return membership

    def _press(self, member):
        """The repair button, for one member."""
        result = report.fix_member_schedule_issues([member.name])
        self.assertTrue(result["success"], result)
        return result["results"][0]

    def _active(self, member):
        return frappe.get_all(
            PLAN, {"member": member.name, "is_template": 0, "status": "Active"}, ["name", "dues_rate"]
        )

    def _assert_rate(self, member, entry, rate):
        self.assertTrue(entry["success"], entry)
        self.assertEqual([flt(row.dues_rate) for row in self._active(member)], [rate], entry)

    def _assert_refused(self, member, entry, *texts):
        self.assertFalse(entry["success"], entry)
        self.assertFalse(entry.get("skipped"), entry)
        self.assertEqual(entry["member"], member.name)
        for text in texts:
            self.assertIn(text, entry["message"])
        self.assertEqual(self._active(member), [])


class TestRepairButtonAmount4975(NoMadeUpAmountsCase):
    def test_a_free_type_gives_a_schedule_and_an_invoice_of_0(self):
        member = self._member_4975()
        self._membership(member, self._type())
        self._assert_rate(member, self._press(member), 0)
        # no Item Price in this list, which ERPNext would put in place of the 0 (#4728)
        prices = frappe.get_doc(
            {
                "doctype": "Price List",
                "price_list_name": f"T4975 {frappe.generate_hash(length=6)}",
                "currency": "EUR",
                "selling": 1,
                "enabled": 1,
            }
        ).insert()
        self.track_doc("Price List", prices.name)
        frappe.db.set_value("Customer", member.customer, "default_price_list", prices.name)
        invoice = frappe.get_doc(PLAN, self._active(member)[0].name).generate_invoice(force=True)
        self.track_doc("Sales Invoice", invoice.name)
        self.assertEqual(invoice.grand_total, 0)

    def test_the_amounts_of_the_plan_and_the_type_are_used_as_before(self):
        for amounts, rate in (
            ({"rate": 12, "suggested": 20}, 20),
            ({"rate": 12}, 12),
            ({"suggested": 15}, 15),
            ({"minimum": 4}, 4),
            ({"minimum": 4, "mode": "Flexible"}, 4),
        ):
            with self.subTest(**amounts):
                member = self._member_4975()
                self._membership(member, self._type(**amounts))
                self._assert_rate(member, self._press(member), rate)

    def test_a_type_without_a_plan_uses_its_minimum(self):
        membership_type = self._type(minimum=4)
        frappe.db.set_value(TYPE, membership_type.name, "dues_schedule_template", None)
        member = self._member_4975()
        self._membership(member, membership_type)
        self._assert_rate(member, self._press(member), 4)

    def test_no_price_no_schedule_and_staff_read_what_to_fill_in(self):
        without_plan = self._type()
        frappe.db.set_value(TYPE, without_plan.name, "dues_schedule_template", None)
        for label, membership_type in (
            ("no plan", without_plan),
            ("Flexible", self._type(mode="Flexible")),
            ("Income-Based", self._type(mode="Income-Based")),
        ):
            with self.subTest(label):
                member = self._member_4975()
                self._membership(member, membership_type)
                self._assert_refused(member, self._press(member), membership_type.name, "Dues Rate")

    def test_a_draft_stays_a_draft_when_there_is_no_price(self):
        member = self._member_4975()
        draft = self.create_test_membership(
            member=member.name, membership_type=self._type(mode="Flexible").name
        )
        self._assert_refused(member, self._press(member), draft.membership_type)
        self.assertEqual(frappe.db.get_value("Membership", draft.name, "docstatus"), 0)

    def test_a_lifetime_type_needs_no_price(self):
        """It has no dues schedule, so the reason stays "Lifetime" (#4022)."""
        lifetime = self._type(mode="Flexible")
        frappe.db.set_value(TYPE, lifetime.name, "billing_period", "Lifetime")
        member = self._member_4975()
        self._membership(member, lifetime)
        entry = self._press(member)
        self.assertTrue(entry.get("skipped"), entry)
        self.assertIn("Lifetime", entry["message"])

    def _no_default_type(self):
        frappe.db.set_value(TYPE, {"default_for_new_members": 1}, "default_for_new_members", 0)
        if not frappe.db.exists(TYPE, "Maandlid"):
            self.create_test_membership_type(membership_type_name="Maandlid", is_active=1)

    def _assert_no_membership_made(self):
        member = self._member_4975()
        self._assert_refused(member, self._press(member), "Default for New Members")
        self.assertFalse(frappe.db.exists("Membership", {"member": member.name}))

    def test_a_default_type_that_cannot_be_read_gives_no_membership_of_another_type(self):
        self._no_default_type()
        broken = self._type(default_for_new_members=1)
        frappe.db.set_value(TYPE, broken.name, "dues_schedule_template", "does-not-exist-4975")
        self.expectErrorLog("Membership Type Error")
        self._assert_no_membership_made()

    def test_without_an_active_type_there_is_no_membership(self):
        self._no_default_type()
        frappe.db.set_value(TYPE, {"is_active": 1}, "is_active", 0)
        self._assert_no_membership_made()

    def test_an_active_schedule_of_0_is_not_touched(self):
        member = self._member_4975()
        self._membership(member, self._type(rate=15, suggested=15), schedule=True)
        frappe.db.set_value(PLAN, self._active(member)[0].name, "dues_rate", 0)
        before = self._active(member)
        self.assertTrue(self._press(member)["success"])
        self.assertEqual(self._active(member), before)


class TestShownAmounts4975(NoMadeUpAmountsCase):
    def test_the_standard_fee_on_the_contribution_page(self):
        for amounts, fee in (
            ({}, 0),
            ({"minimum": 4}, 4),
            ({"minimum": 4, "suggested": 20}, 20),
            ({"rate": 12, "suggested": 20}, 12),
        ):
            with self.subTest(**amounts):
                member = self._member_4975()
                self._membership(member, self._type(**amounts))
                user = self.create_test_user(member.email, roles=["Verenigingen Member"])
                frappe.db.set_value("Member", member.name, "user", user.name)
                with self.as_user(user.name):
                    context = frappe._dict()
                    membership_adjustment.get_context(context)
                    info = membership_adjustment.get_fee_calculation_info()
                self.assertEqual((context.standard_fee, info["standard_fee"]), (fee, fee))

    def test_the_page_counts_the_maximum_from_the_minimum_when_the_type_is_free(self):
        """As the server does; 0 times the multiplier would call every amount too high."""
        path = frappe.get_app_path("verenigingen", "templates", "pages", "membership_adjustment.html")
        with open(path) as page:
            base = re.search(r"const baseFee = (.*);", page.read()).group(1)
        for standard, expected in ((0.0, "5.0"), (12.0, "12.0")):
            self.assertEqual(frappe.render_template(base, {"standard_fee": standard, "minimum_fee": 5.0}), expected)

    def test_a_type_without_a_plan_offers_its_minimum(self):
        for minimum in (0, 4):
            for plan in (None, "does-not-exist-4975"):
                with self.subTest(minimum=minimum, plan=plan):
                    membership_type = self._type(minimum=minimum)
                    membership_type.dues_schedule_template = plan
                    options = membership_type.get_contribution_options()
                    self.assertEqual(
                        (options["minimum"], options["suggested"], options["maximum"]),
                        (minimum, minimum, minimum * 10),
                    )
