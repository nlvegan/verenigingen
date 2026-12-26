"""#4972: saving a Membership Type keeps the price of its dues plan (the dues schedule template).

Every save put 15 in an empty suggested amount, so a type that staff had made free was billed 15 again.
"""

import json
from unittest.mock import patch

import frappe
from frappe.core.doctype.data_import.importer import Importer
from frappe.desk.form.save import savedocs
from frappe.tests import change_settings
from frappe.utils import flt

from verenigingen.tests.integration.test_application_record_approval import ApprovalCase

PLAN = "Membership Dues Schedule"
TYPE = "Membership Type"
PRICE = ["dues_rate", "suggested_amount", "minimum_amount"]


class TestTypeSaveKeepsPrice4972(ApprovalCase):
    def _new_type(self, minimum=0):
        """A type as staff make it, with the plan that comes with it."""
        name = f"T4972 {frappe.generate_hash(length=6)}"
        doc = frappe.get_doc(
            {
                "doctype": TYPE,
                "membership_type_name": name,
                "minimum_amount": minimum,
                "role_profile": "Verenigingen Member",
                "is_active": 1,
            }
        ).insert()
        self.track_doc(TYPE, name)
        self.track_doc(PLAN, doc.dues_schedule_template)
        return doc.reload()

    def _price(self, membership_type):
        plan = frappe.db.get_value(TYPE, membership_type, "dues_schedule_template")
        return tuple(flt(value) for value in frappe.db.get_value(PLAN, plan, PRICE))

    def _save_form(self, doctype, name, **values):
        """The Save button of the form, as staff."""
        doc = json.loads(frappe.get_doc(doctype, name).as_json())
        doc.update(values)
        with self.as_user(self.admin_user.email):
            savedocs(json.dumps(doc), "Save")

    def _save_api(self, name, description):
        with self.as_user(self.admin_user.email):
            frappe.call("frappe.client.set_value", doctype=TYPE, name=name, fieldname="description", value=description)

    def _save_import(self, name, description):
        """Data Import, "Update Existing Records", for a site that has allowed it for this doctype."""
        # Mock justified: only the setting "Allow Import" of the doctype, which is off as shipped.
        with patch.object(frappe.get_meta(TYPE), "allow_import", 1):
            self._import(name, description)

    def _import(self, name, description):
        job = frappe.get_doc(
            {"doctype": "Data Import", "reference_doctype": TYPE, "import_type": "Update Existing Records"}
        ).insert()
        self.track_doc("Data Import", job.name)
        file = frappe.get_doc(
            {
                "doctype": "File",
                "file_name": f"{frappe.generate_hash(length=8)}.csv",
                "content": f"ID,Description\n{name},{description}\n",
                "is_private": 1,
            }
        ).insert()
        self.track_doc("File", file.name)
        Importer(TYPE, data_import=job, file_path=file.file_url).import_data()

    def _save_migrate(self, name, description):
        """As a patch does during `bench migrate`."""
        doc = frappe.get_doc(TYPE, name)
        doc.description = description
        frappe.flags.in_migrate = True
        try:
            doc.save()
        finally:
            frappe.flags.in_migrate = False

    def test_a_save_that_changes_no_price_leaves_the_plan_alone(self):
        routes = {
            "form": lambda name, text: self._save_form(TYPE, name, description=text),
            "api": self._save_api,
            "import": self._save_import,
            "migrate": self._save_migrate,
        }
        # the last two: a minimum that is not the one of the type
        for price in ((0, 0, 0), (20, 0, 0), (0, 12, 0), (20, 30, 0), (0, 0, 7), (20, 30, 7)):
            name = self._new_type().name
            plan = frappe.db.get_value(TYPE, name, "dues_schedule_template")
            frappe.db.set_value(PLAN, plan, dict(zip(PRICE, price)))
            for route, save in routes.items():
                with self.subTest(price=price, route=route):
                    save(name, f"changed by {route}")
                    self.assertEqual(frappe.db.get_value(TYPE, name, "description"), f"changed by {route}")
                    self.assertEqual(self._price(name), price)

    def test_another_minimum_of_the_type_goes_to_the_plan_and_nothing_else_does(self):
        """The minimum on the plan is a read-only copy of the one on the type."""
        name = self._new_type(minimum=5).name
        plan = frappe.db.get_value(TYPE, name, "dues_schedule_template")
        frappe.db.set_value(PLAN, plan, {"dues_rate": 0, "suggested_amount": 0})
        for minimum in (6, 0):
            with self.subTest(minimum=minimum):
                self._save_form(TYPE, name, minimum_amount=minimum)
                self.assertEqual(self._price(name), (0, 0, minimum))

    def test_a_plan_that_cannot_be_right_still_stops_the_save(self):
        """#4314, also when the minimum stays the same."""
        name = self._new_type().name
        plan = frappe.db.get_value(TYPE, name, "dues_schedule_template")
        frappe.db.set_value(
            PLAN,
            plan,
            {
                "contribution_mode": "Income-Based",
                "income_calculation_type": "Progressive",
                "progressive_reference_income": 2000,
                "progressive_lower_threshold": 2500,
            },
        )
        with self.assertRaisesRegex(frappe.ValidationError, plan):
            self._save_form(TYPE, name, description="changed")

    def test_a_plan_that_an_application_door_offers_does_not_stop_the_save(self):
        """The period of such a plan cannot change; a save of the type does not change it."""
        plan = self.membership_type.dues_schedule_template
        self._door(plans=[{"dues_template": plan, "is_default": 1}])
        self._save_form(TYPE, self.membership_type.name, description="changed")
        self.assertEqual(frappe.db.get_value(TYPE, self.membership_type.name, "description"), "changed")

    def test_a_new_type_starts_with_an_amount_that_it_accepts_and_asks_staff_to_check(self):
        for minimum, start in ((0, 15), (5, 15), (25, 25)):
            with self.subTest(minimum=minimum):
                frappe.clear_messages()
                doc = self._new_type(minimum)
                self.assertEqual(self._price(doc.name), (start, start, minimum))
                messages = [
                    message
                    for message in frappe.get_message_log()
                    if doc.dues_schedule_template in message.get("message", "")
                ]
                self.assertEqual(len(messages), 1, messages)
                self.assertIn(f"{start}.00", messages[0]["message"])
                self.assertIn("Check", messages[0]["message"])
                frappe.clear_messages()
                self._save_form(TYPE, doc.name, description="changed")
                self.assertNotIn(doc.dues_schedule_template, str(frappe.get_message_log()))

    def _later_invoice(self, schedule):
        invoice = frappe.get_doc(PLAN, schedule).generate_invoice(force=True)
        self.track_doc("Sales Invoice", invoice.name)
        return flt(invoice.grand_total)

    def test_a_free_type_stays_free_up_to_the_third_invoice(self):
        """Without an Item Price for the dues item: ERPNext puts that in place of a rate of 0 (#4728)."""
        prices = frappe.get_doc(
            {
                "doctype": "Price List",
                "price_list_name": f"T4972 {frappe.generate_hash(length=6)}",
                "currency": "EUR",
                "selling": 1,
                "enabled": 1,
            }
        ).insert()
        self.track_doc("Price List", prices.name)
        name = self._new_type().name
        plan = frappe.db.get_value(TYPE, name, "dues_schedule_template")
        self._save_form(
            PLAN, plan, contribution_mode="Fixed", dues_rate=0, suggested_amount=0, billing_frequency="Monthly"
        )
        frappe.get_doc(TYPE, name).get_or_create_membership_item()
        for description in ("Free for everybody", "Free for housemates"):
            with self.subTest(description=description), change_settings(
                "Stock Settings", {"auto_insert_price_list_rate_if_missing": 0}
            ):
                self._save_form(TYPE, name, description=description)
                self._save_api(name, f"{description}.")
                self.email = self._fresh_applicant_email()
                application = self._stage_and_confirm(selected_membership_type=name, selected_dues_schedule=plan)
                result = self._approve_as(application, membership_type=name, create_invoice=True)
                self.assertFalse(result["invoice_failed"], result)
                self.assertEqual(frappe.db.get_value("Sales Invoice", result["invoice"], "grand_total"), 0)
                customer = frappe.db.get_value("Member", result["member"], "customer")
                frappe.db.set_value("Customer", customer, "default_price_list", prices.name)
                schedule = frappe.db.get_value(PLAN, {"member": result["member"], "is_template": 0})
                for number in ("second", "third"):
                    self._save_form(TYPE, name, description=f"{description}, {number}")
                    self.assertEqual(self._later_invoice(schedule), 0, number)
                self.assertEqual(frappe.db.get_value(PLAN, schedule, "dues_rate"), 0)
