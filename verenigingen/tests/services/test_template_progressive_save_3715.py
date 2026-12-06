"""
#3715: saving a Membership Dues Schedule TEMPLATE must run the progressive checks.

The controller's validate_progressive_configuration used to return early for templates,
while the service only enforces reference income / lower threshold for templates, so
the guard could never fire. These tests save a real template (the one a Membership Type
auto-creates) through doc.save().
"""

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase


class TestTemplateProgressiveSave3715(VereningingenTestCase):
    def _progressive_template_3715(self):
        role_profile = frappe.db.get_value("Role Profile", "Verenigingen Member", "name")
        if not role_profile:
            self.skipTest("Role Profile 'Verenigingen Member' (shipped fixture) is missing")
        mt = frappe.new_doc("Membership Type")
        mt.membership_type_name = f"Prog3715-{frappe.generate_hash(length=6)}"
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
        template.suggested_amount = 30
        template._skip_template_validation = True
        return template

    def test_template_with_threshold_above_reference_is_refused(self):
        template = self._progressive_template_3715()
        template.progressive_reference_income = 2000
        template.progressive_lower_threshold = 2500
        with self.assertRaises(frappe.ValidationError) as ctx:
            template.save()
        self.assertIn("must be less than", str(ctx.exception))

    def test_template_with_zero_reference_income_is_refused(self):
        template = self._progressive_template_3715()
        template.progressive_reference_income = 0
        template.progressive_lower_threshold = 500
        with self.assertRaises(frappe.ValidationError) as ctx:
            template.save()
        self.assertIn("Reference Income", str(ctx.exception))

    def test_valid_progressive_template_saves(self):
        template = self._progressive_template_3715()
        template.progressive_reference_income = 3500
        template.progressive_lower_threshold = 2200
        template.save()
        template.reload()
        self.assertEqual(template.progressive_reference_income, 3500)

    def test_non_template_schedule_is_not_checked_by_the_controller(self):
        """Control: a non-template schedule with the same bad numbers is not refused here."""
        schedule = frappe.new_doc("Membership Dues Schedule")
        schedule.is_template = 0
        schedule.contribution_mode = "Income-Based"
        schedule.income_calculation_type = "Progressive"
        schedule.progressive_reference_income = 2000
        schedule.progressive_lower_threshold = 2500
        schedule.validate_progressive_configuration()

    def test_percentage_template_is_unaffected(self):
        """Control: a Percentage template ignores progressive fields."""
        template = self._progressive_template_3715()
        template.income_calculation_type = "Percentage"
        template.progressive_reference_income = 2000
        template.progressive_lower_threshold = 2500
        template.save()

    def test_template_with_zero_lower_threshold_saves(self):
        """Maintainer ruling 2026-12-05: a lower threshold of 0 is valid, only unset/negative is not."""
        template = self._progressive_template_3715()
        template.progressive_reference_income = 3500
        template.progressive_lower_threshold = 0
        template.save()
        template.reload()
        self.assertEqual(template.progressive_lower_threshold, 0)

    def test_template_with_negative_lower_threshold_is_refused(self):
        template = self._progressive_template_3715()
        template.progressive_reference_income = 3500
        template.progressive_lower_threshold = -1
        with self.assertRaises(frappe.ValidationError) as ctx:
            template.save()
        self.assertIn("Lower Income Threshold", str(ctx.exception))
