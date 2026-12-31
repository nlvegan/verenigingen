# -*- coding: utf-8 -*-
"""The currency of a dues schedule or template is the company's and cannot be chosen (#5009).

The dues invoice is always made in the default currency of the company in Verenigingen Settings, with
the schedule's number as it stands. Measured before this change: a schedule of 25 in USD on a company
in INR was saved as USD, and its submitted invoice was 25 INR. The schedule now takes the invoice's
currency on every save, and a patch does the same for the rows already stored.
"""

import importlib

import frappe
from frappe.utils import flt, getdate, today

from verenigingen.services.billing.dues_currency import dues_invoice_currency
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.tests.support.verenigingen_settings import own_settings_company
from verenigingen.tests.utils.base import VereningingenTestCase

RATE = 25.0
PATCH = "verenigingen.patches.v2_2.set_dues_schedule_currency_to_the_companys_5009"


class TestScheduleCurrencyIsTheCompanys5009(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.company_currency = frappe.db.get_value("Company", self.settings_company, "default_currency")
        # The harness company is in INR. On an EUR company a rule writing a fixed "EUR" would pass.
        self.assertTrue(self.company_currency)
        self.assertNotEqual(self.company_currency, "EUR", "these tests need a company that is not in EUR")
        self.other_currency = "USD" if self.company_currency != "USD" else "GBP"

        self.member = self.create_test_member(auto_create_customer=True)
        self.membership_type = self.create_test_membership_type(minimum_amount=5.0)
        membership = self.create_test_membership(
            member=self.member.name, membership_type=self.membership_type.name, start_date=getdate(today())
        )
        membership.submit()
        name = frappe.db.get_value(
            "Membership Dues Schedule",
            {"member": self.member.name, "is_template": 0, "status": "Active"},
            "name",
        )
        self.assertTrue(name, "submitting the membership should create the member's schedule")
        self.schedule = frappe.get_doc("Membership Dues Schedule", name)

    def _stored_5009(self, name, field="currency"):
        return frappe.db.get_value("Membership Dues Schedule", name, field)

    def _store_other_currency_5009(self, name):
        """SHORTCUT: a row from before the rule is made with db.set_value; no route writes one any more."""
        frappe.db.set_value(
            "Membership Dues Schedule", name, "currency", self.other_currency, update_modified=False
        )

    # ------------------------------------------------------------------ on save

    def test_a_schedule_saved_with_another_currency_ends_with_the_companys(self):
        self.schedule.currency = self.other_currency
        self.schedule.dues_rate = RATE
        self.schedule.save()

        self.assertEqual(self._stored_5009(self.schedule.name), self.company_currency)

        invoice = self.schedule.generate_invoice()
        self.assertIsNotNone(invoice)
        self.track_doc("Sales Invoice", invoice.name)
        self.assertEqual(invoice.currency, self._stored_5009(self.schedule.name))
        self.assertEqual(flt(invoice.grand_total, 2), RATE)

    def test_a_new_template_sent_with_another_currency_ends_with_the_companys(self):
        template = frappe.copy_doc(
            frappe.get_doc("Membership Dues Schedule", self.membership_type.dues_schedule_template)
        )
        template.schedule_name = f"Other currency 5009 {frappe.generate_hash(length=6)}"
        template.currency = self.other_currency
        template.insert()
        self.track_doc("Membership Dues Schedule", template.name)

        self.assertEqual(self._stored_5009(template.name), self.company_currency)

    def test_a_row_stored_in_another_currency_is_put_right_by_its_next_save(self):
        self._store_other_currency_5009(self.schedule.name)
        schedule = frappe.get_doc("Membership Dues Schedule", self.schedule.name)
        schedule.notes = "saved for another reason"
        schedule.save()

        self.assertEqual(self._stored_5009(schedule.name), self.company_currency)

    def test_the_form_does_not_offer_the_choice(self):
        field = frappe.get_meta("Membership Dues Schedule").get_field("currency")
        self.assertEqual(field.read_only, 1)

    # -------------------------------------------------------------------- patch

    def test_the_patch_sets_stored_rows_to_the_companys_currency_and_nothing_else(self):
        template = self.membership_type.dues_schedule_template
        for name in (self.schedule.name, template):
            self._store_other_currency_5009(name)
        modified = self._stored_5009(self.schedule.name, "modified")
        self.assertEqual(dues_invoice_currency(), self.company_currency)

        execute = importlib.import_module(PATCH).execute
        execute()

        self.assertEqual(self._stored_5009(self.schedule.name), self.company_currency)
        self.assertEqual(self._stored_5009(template), self.company_currency)
        self.assertEqual(self._stored_5009(self.schedule.name, "modified"), modified)

        # A second run finds nothing to change.
        execute()
        self.assertEqual(
            frappe.db.count("Membership Dues Schedule", {"currency": ["!=", self.company_currency]}), 0
        )
        self.assertEqual(self._stored_5009(self.schedule.name, "modified"), modified)

    def test_the_patch_also_fills_a_row_without_a_currency(self):
        """NULL and an empty string are both "no currency"; a plain `!=` would skip the NULL row."""
        template = self.membership_type.dues_schedule_template
        frappe.db.sql(
            "UPDATE `tabMembership Dues Schedule` SET currency = NULL WHERE name = %s", self.schedule.name
        )
        frappe.db.sql("UPDATE `tabMembership Dues Schedule` SET currency = '' WHERE name = %s", template)
        self.assertIsNone(self._stored_5009(self.schedule.name))
        self.assertEqual(self._stored_5009(template), "")

        importlib.import_module(PATCH).execute()

        self.assertEqual(self._stored_5009(self.schedule.name), self.company_currency)
        self.assertEqual(self._stored_5009(template), self.company_currency)

    def test_the_patch_is_registered(self):
        from pathlib import Path

        folder = Path(frappe.get_app_path("verenigingen")) / "patches.d" / "post_model_sync"
        registered = [path.read_text().strip() for path in folder.glob("*.txt")]
        self.assertIn(PATCH, registered)


class TestInvoiceCurrencyFollowsTheSettingsCompany5009(VereningingenTestCase):
    """The invoice is made for the company in Verenigingen Settings, not for the site's default company."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Restored by the helper's own class cleanup.
        cls.settings_company = own_settings_company(cls, get_eur_test_company())

    def test_the_currency_is_the_settings_companys_when_the_default_company_has_another(self):
        settings_currency = frappe.db.get_value("Company", self.settings_company, "default_currency")
        default_company = frappe.defaults.get_global_default("company")
        default_currency = default_company and frappe.db.get_value("Company", default_company, "default_currency")
        # Without this difference a helper reading the default company would pass.
        self.assertNotEqual(default_company, self.settings_company)
        self.assertNotEqual(default_currency, settings_currency)
        self.assertEqual(frappe.db.get_single_value("Verenigingen Settings", "company"), self.settings_company)

        self.assertEqual(dues_invoice_currency(), settings_currency)
