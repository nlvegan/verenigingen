"""#4032: AgeValidator's parental-consent (16) and warning (18) thresholds are Verenigingen
Settings, and the configured minimum always refuses -- a band never overrides it."""

import os

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_years, getdate, today

SETTINGS = "Verenigingen Settings"
APPLICATION_JS = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "public", "js", "membership_application.js"
)


def _birth(age_years):
    return add_years(getdate(today()), -age_years)


class TestAgeBandsAsSettings(FrappeTestCase):
    def setUp(self):
        super().setUp()
        for field in ("minimum_membership_age", "parental_consent_below_age", "warn_below_age"):
            self.addCleanup(
                frappe.db.set_single_value, SETTINGS, field, frappe.db.get_single_value(SETTINGS, field)
            )

    def _configure(self, minimum, consent, warn):
        frappe.db.set_single_value(SETTINGS, "minimum_membership_age", minimum)
        frappe.db.set_single_value(SETTINGS, "parental_consent_below_age", consent)
        frappe.db.set_single_value(SETTINGS, "warn_below_age", warn)

    def _validate(self, age_years, **kwargs):
        from verenigingen.utils.validation_utilities import AgeValidator

        return AgeValidator.validate_age(
            _birth(age_years), context="membership", throw_on_error=False, **kwargs
        )

    def test_minimum_18_refuses_a_17_year_old_even_with_parental_consent_allowed(self):
        self._configure(18, 16, 18)
        for allow in (False, True):
            result = self._validate(17, allow_parental_consent=allow)
            self.assertFalse(result.is_valid, f"allow_parental_consent={allow}")
            self.assertIn("18", result.message)

    def test_application_endpoint_refuses_a_17_year_old_at_minimum_18(self):
        self._configure(18, 16, 18)
        answer = frappe.call(
            "verenigingen.api.membership_application.validate_birth_date", birth_date=str(_birth(17))
        )
        self.assertFalse(answer["success"])

    def test_consent_band_follows_the_setting(self):
        self._configure(14, 16, 16)
        inside = self._validate(15, allow_parental_consent=True)
        self.assertTrue(inside.is_valid)
        self.assertIn("parental consent", inside.warning.lower())
        # control: the same age past a lowered band carries no consent warning
        self._configure(14, 15, 15)
        self.assertIsNone(self._validate(15, allow_parental_consent=True).warning)

    def test_warning_band_follows_the_setting(self):
        self._configure(16, 16, 21)
        self.assertIn("21", self._validate(20).warning)
        self._configure(16, 16, 18)
        self.assertIsNone(self._validate(20).warning)  # control: outside the default band
        self.assertIsNotNone(self._validate(17).warning)  # control: inside it

    def test_defaults_are_seeded_on_this_site(self):
        self.assertEqual(frappe.db.get_single_value(SETTINGS, "parental_consent_below_age"), 16)
        self.assertEqual(frappe.db.get_single_value(SETTINGS, "warn_below_age"), 18)

    def test_unconfigured_band_is_an_error_not_a_silent_default(self):
        from verenigingen.utils.validation_utilities import AgeValidator

        self._configure(16, 16, 0)
        with self.assertRaises(frappe.ValidationError):
            AgeValidator._get_age_band("warn_below_age")


class TestSeedPatch(FrappeTestCase):
    def _stored(self, field):
        return frappe.db.get_value("Singles", {"doctype": SETTINGS, "field": field}, "value", order_by=None)

    def test_patch_seeds_unset_bands_and_keeps_admin_values(self):
        from verenigingen.patches.v2_2.seed_age_bands_4032 import execute

        frappe.db.delete("Singles", {"doctype": SETTINGS, "field": "parental_consent_below_age"})
        frappe.db.set_single_value(SETTINGS, "warn_below_age", 21)
        execute()
        self.assertEqual(int(self._stored("parental_consent_below_age")), 16)
        self.assertEqual(int(self._stored("warn_below_age")), 21)  # control: not overwritten
        # unset, like an install that predates the field
        frappe.db.delete("Singles", {"doctype": SETTINGS, "field": "warn_below_age"})
        execute()
        self.assertEqual(int(self._stored("warn_below_age")), 18)


class TestApplicationJsCarriesNoAgeHints(FrappeTestCase):
    def test_validate_age_has_no_own_hints(self):
        with open(APPLICATION_JS, encoding="utf-8") as f:
            source = f.read()
        start = source.index("	validateAge() {")
        body = source[start : source.index("	calculateAge(birthDate) {", start)]
        for literal in ("age < 12", "age > 100", "under 12", "alert-info", "alert-warning"):
            self.assertNotIn(literal, body)
