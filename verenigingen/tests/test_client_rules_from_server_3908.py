"""#3908: business rules the client used to carry its own copy of.

1. Annual -> instalment amount. The controller rounded (flt(x, 2)); the form JS and a
   web-form endpoint (no caller) did a raw division, so 100/12 previewed as 8.3333 and
   saved as 8.33. One server function now owns the rule and the JS asks it.
2. Minimum age. The application form JS warned at <16 / <18 regardless of
   Verenigingen Settings; the server (validate_birth_date) reads the setting. The JS now
   renders the server's answer.
"""

import os
import re

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_years, getdate, today

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PDA_DIR = os.path.join(APP_ROOT, "verenigingen", "doctype", "periodic_donation_agreement")
PDA_MODULE = "verenigingen.verenigingen.doctype.periodic_donation_agreement.periodic_donation_agreement"
WEB_FORM_PY = os.path.join(
    APP_ROOT, "verenigingen", "web_form", "periodic_donation_agreement_form",
    "periodic_donation_agreement_form.py",
)
APPLICATION_JS = os.path.join(APP_ROOT, "public", "js", "membership_application.js")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _js_block(source, start_marker, end_marker):
    start = source.index(start_marker)
    return source[start : source.index(end_marker, start)]


class TestInstalmentAmountOwnedByServer(FrappeTestCase):
    def _server_amount(self, annual, frequency):
        return frappe.call(f"{PDA_MODULE}.calculate_payment_amount", annual_amount=annual,
                           payment_frequency=frequency)

    def test_endpoint_rounds_like_the_controller_saves(self):
        # 100/12 = 8.3333..: the controller saved 8.33 while the JS previewed 8.3333
        self.assertEqual(self._server_amount(100, "Monthly"), 8.33)
        self.assertEqual(self._server_amount(100, "Quarterly"), 25)
        self.assertEqual(self._server_amount(100, "Annually"), 100)

    def test_endpoint_and_controller_agree_for_every_frequency(self):
        for frequency in ("Monthly", "Quarterly", "Annually"):
            doc = frappe.new_doc("Periodic Donation Agreement")
            doc.annual_amount = 1000
            doc.payment_frequency = frequency
            doc.calculate_payment_amount()
            self.assertEqual(self._server_amount(1000, frequency), doc.payment_amount, frequency)

    def test_unknown_frequency_yields_nothing_and_controller_leaves_field_alone(self):
        self.assertIsNone(self._server_amount(100, "Fortnightly"))
        doc = frappe.new_doc("Periodic Donation Agreement")
        doc.annual_amount = 100
        doc.payment_frequency = "Fortnightly"
        doc.payment_amount = 7
        doc.calculate_payment_amount()
        self.assertEqual(doc.payment_amount, 7)

    def test_dead_web_form_copy_is_gone(self):
        self.assertNotIn("def calculate_payment_amount", _read(WEB_FORM_PY))
        # its own caller (the web form's controller call at insert) uses the doctype method
        self.assertIn("agreement.calculate_payment_amount()", _read(WEB_FORM_PY))

    def test_form_js_carries_no_division(self):
        body = _js_block(_read(os.path.join(PDA_DIR, "periodic_donation_agreement.js")),
                         "function calculate_payment_amount", "function link_donation_dialog")
        self.assertIsNone(re.search(r"/\s*(12|4)\b", body))
        self.assertIn(f"{PDA_MODULE}.calculate_payment_amount", body)


class TestMinimumAgeComesFromSettings(FrappeTestCase):
    def _set_min_age(self, value):
        original = frappe.db.get_single_value("Verenigingen Settings", "minimum_membership_age")
        frappe.db.set_single_value("Verenigingen Settings", "minimum_membership_age", value)
        self.addCleanup(frappe.db.set_single_value, "Verenigingen Settings",
                        "minimum_membership_age", original)

    def _check(self, age_years):
        birth = add_years(getdate(today()), -age_years)
        return frappe.call("verenigingen.api.membership_application.validate_birth_date",
                           birth_date=str(birth))

    def test_endpoint_follows_the_configured_minimum(self):
        self._set_min_age(14)
        self.assertTrue(self._check(15)["success"])  # JS hard-coded: "must be at least 16"
        self._set_min_age(21)
        refused = self._check(10)
        self.assertFalse(refused["success"])
        self.assertIn("21", str(refused["error"]["message"]))

    def test_application_js_carries_no_age_constants(self):
        body = _js_block(_read(APPLICATION_JS), "calculateAndShowAge() {", "bindCustomValidationEvents() {")
        for literal in ("16", "18", "120", "years old"):
            self.assertNotIn(literal, body)
        self.assertIn("membership_application.validate_birth_date", body)
