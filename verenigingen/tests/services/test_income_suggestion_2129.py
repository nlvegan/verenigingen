"""#2129: ONE server rule for the income-based contribution suggestion.

The progressive band (min% .. max% of monthly income) lives on the Membership Dues Schedule TEMPLATE;
``ProgressiveDuesService.calculate_income_suggestion`` computes the amount from those fields, and an
unsupported billing frequency (Weekly/Daily/Custom) gets no suggestion instead of being priced as
quarterly. Every case runs against a REAL Membership Type + its auto-created template (no stand-in doc).
"""

import frappe

from verenigingen.services.billing.progressive_dues_service import (
    MAX_MONTHLY_INCOME,
    InvalidProgressiveConfiguration,
    UnsupportedBillingFrequency,
    get_progressive_dues_service,
)
from verenigingen.tests.utils.base import VereningingenTestCase

REFERENCE_2129 = 3500
LOWER_2129 = 2200


class TestIncomeSuggestion2129(VereningingenTestCase):
    def _template_2129(self, **fields):
        role_profile = frappe.db.get_value("Role Profile", "Verenigingen Member", "name")
        if not role_profile:
            self.skipTest("Role Profile 'Verenigingen Member' (shipped fixture) is missing")
        mt = frappe.new_doc("Membership Type")
        mt.membership_type_name = f"Sugg2129-{frappe.generate_hash(length=6)}"
        mt.is_active = 1
        mt.minimum_amount = 5
        mt.role_profile = role_profile
        mt.insert()
        self.track_doc("Membership Type", mt.name)
        mt.reload()
        template = frappe.get_doc("Membership Dues Schedule", mt.dues_schedule_template)
        self.track_doc("Membership Dues Schedule", template.name)
        template.contribution_mode = "Income-Based"
        template.income_calculation_type = "Progressive"
        template.billing_frequency = "Annual"
        template.progressive_reference_income = REFERENCE_2129
        template.progressive_lower_threshold = LOWER_2129
        template.suggested_amount = 30
        for key, value in fields.items():
            setattr(template, key, value)
        template._skip_template_validation = True
        template.save()
        template.reload()
        return template

    def _suggest_2129(self, template, income, frequency=None):
        return get_progressive_dues_service().calculate_income_suggestion(template, income, frequency)

    def test_a_new_template_carries_the_default_band(self):
        template = self._template_2129()
        self.assertEqual(template.progressive_min_percentage, 0.5)
        self.assertEqual(template.progressive_max_percentage, 1.0)
        # Annual = 12 months: 2000 is below the lower threshold, so the minimum percentage applies.
        self.assertAlmostEqual(self._suggest_2129(template, 2000).amount, 2000 * 0.5 / 100 * 12, places=2)
        self.assertAlmostEqual(self._suggest_2129(template, 5000).amount, 5000 * 1.0 / 100 * 12, places=2)

    def test_the_template_percentages_change_the_suggestion(self):
        template = self._template_2129(progressive_min_percentage=0.8, progressive_max_percentage=2.5)
        low = self._suggest_2129(template, 2000)
        high = self._suggest_2129(template, 5000)
        self.assertEqual(low.percentage, 0.8)
        self.assertEqual(high.percentage, 2.5)
        self.assertAlmostEqual(low.amount, 2000 * 0.8 / 100 * 12, places=2)
        self.assertAlmostEqual(high.amount, 5000 * 2.5 / 100 * 12, places=2)

    def test_the_band_is_linear_between_the_threshold_and_the_reference(self):
        template = self._template_2129(progressive_min_percentage=0.8, progressive_max_percentage=2.4)
        midpoint = (LOWER_2129 + REFERENCE_2129) / 2
        result = self._suggest_2129(template, midpoint)
        self.assertAlmostEqual(result.percentage, 1.6, places=6)
        self.assertEqual(result.position, 50.0)

    def test_a_null_band_reads_as_the_default_but_zero_is_honoured(self):
        template = self._template_2129()
        template.progressive_min_percentage = None
        template.progressive_max_percentage = None
        self.assertEqual(self._suggest_2129(template, 2000).percentage, 0.5)
        template.progressive_min_percentage = 0
        self.assertEqual(self._suggest_2129(template, 2000).percentage, 0)

    def test_the_period_scales_the_monthly_amount(self):
        template = self._template_2129()
        months = {"Monthly": 1, "Quarterly": 3, "Semi-Annual": 6, "Annual": 12}
        monthly = self._suggest_2129(template, 3000, "Monthly").amount
        for frequency, count in months.items():
            self.assertAlmostEqual(self._suggest_2129(template, 3000, frequency).amount, monthly * count, places=1)

    def test_an_unsupported_frequency_is_refused_not_priced_as_quarterly(self):
        template = self._template_2129()
        quarterly = self._suggest_2129(template, 3000, "Quarterly")
        self.assertGreater(quarterly.amount, 0)  # control: the quarterly price exists to be mistaken for
        for frequency in ("Weekly", "Daily", "Custom", "Fortnightly"):
            with self.assertRaises(UnsupportedBillingFrequency, msg=frequency):
                self._suggest_2129(template, 3000, frequency)

    def test_the_templates_own_unsupported_frequency_is_refused_too(self):
        template = self._template_2129(billing_frequency="Weekly")
        with self.assertRaises(UnsupportedBillingFrequency):
            self._suggest_2129(template, 3000)

    def test_the_service_validator_refuses_a_minimum_above_the_maximum(self):
        """Calls the SERVICE validator directly: MembershipDuesSchedule.validate_progressive_configuration
        returns early for templates (`if self.is_template: return`), so a template save never reaches it
        (reported separately; that controller is out of this change)."""
        template = self._template_2129()
        service = get_progressive_dues_service()
        service.validate_progressive_configuration(template)  # control: the default band passes
        template.progressive_min_percentage = 2.0
        template.progressive_max_percentage = 1.0
        with self.assertRaises(frappe.ValidationError):
            service.validate_progressive_configuration(template)

    def test_income_that_is_not_a_sane_finite_number_is_refused(self):
        template = self._template_2129()
        ok = self._suggest_2129(template, MAX_MONTHLY_INCOME)  # control: the cap itself still prices
        self.assertTrue(ok.amount > 0 and ok.amount < float("inf"))
        for bad in (float("inf"), float("nan"), float("-inf"), float("1e999"), MAX_MONTHLY_INCOME + 1, 0, -5):
            with self.subTest(income=bad):
                with self.assertRaises(ValueError):
                    self._suggest_2129(template, bad)

    def test_the_service_validator_refuses_a_negative_minimum(self):
        """Service level, for the same reason as the min > max test above."""
        template = self._template_2129()
        template.progressive_min_percentage = -0.1
        with self.assertRaises(frappe.ValidationError):
            get_progressive_dues_service().validate_progressive_configuration(template)

    def test_a_misconfigured_template_is_a_configuration_error_not_bad_input(self):
        # #3715: a template can no longer be SAVED with lower > reference, so build it valid and
        # break it in memory; the service must still refuse a doc that reaches it in this state.
        template = self._template_2129()
        template.progressive_reference_income = 1000
        template.progressive_lower_threshold = 2000
        with self.assertRaises(InvalidProgressiveConfiguration):
            self._suggest_2129(template, 1500)

    def test_percentage_mode_uses_the_flat_percentage(self):
        template = self._template_2129(income_calculation_type="Percentage", income_percentage=0.75)
        self.assertAlmostEqual(self._suggest_2129(template, 3000, "Quarterly").amount, 3000 * 0.75 / 100 * 3, places=2)
