"""#3798 -- AgeValidator with a missing or datetime birth date.

Maintainer ruling (2026-12-05): a member with NO birth date skips age validation and is
treated as valid -- no 500, no refusal. A datetime is normalised to its date and
validated like any other.
"""

from datetime import datetime, timedelta

import frappe
from frappe.exceptions import ValidationError
from frappe.tests import UnitTestCase
from frappe.utils import add_years, getdate, today

from verenigingen.services.member.utils.member_age_service import validate_member_age_requirements
from verenigingen.utils.validation_utilities import AgeValidator, validate_minimum_age


class TestAgeValidatorNoBirthDate3798(UnitTestCase):
    def test_none_birth_date_is_skipped_as_valid(self):
        for throw in (True, False):
            result = AgeValidator.validate_age(None, context="membership", throw_on_error=throw)
            self.assertTrue(result.is_valid)
            self.assertIsNone(result.age_years)

    def test_empty_string_birth_date_is_skipped_as_valid(self):
        # getdate("") is today -> age 0 -> used to be REFUSED as under-age
        result = AgeValidator.validate_age("", context="membership", throw_on_error=False)
        self.assertTrue(result.is_valid)

    def test_every_context_and_wrapper_skips(self):
        for context in AgeValidator.CONTEXTS:
            self.assertTrue(AgeValidator.validate_age(None, context=context).is_valid, context)
        self.assertTrue(AgeValidator.validate_membership_age_for_type(None, "Student").is_valid)
        self.assertEqual(validate_minimum_age(None), (True, None))

    def test_datetime_birth_date_is_normalised_and_validated(self):
        adult = datetime.combine(getdate(add_years(today(), -40)), datetime.min.time())
        result = AgeValidator.validate_age(adult, context="membership", throw_on_error=False)
        self.assertTrue(result.is_valid)
        self.assertEqual(result.age_years, 40)

    def test_datetime_birth_date_still_refused_when_under_age(self):
        # control: a datetime is validated, not waved through
        child = datetime.combine(getdate(add_years(today(), -2)), datetime.min.time())
        result = AgeValidator.validate_age(child, context="membership", throw_on_error=False)
        self.assertFalse(result.is_valid)
        self.assertEqual(result.age_years, 2)

    def test_future_datetime_is_a_validation_error_not_a_type_error(self):
        future = datetime.now() + timedelta(days=400)
        with self.assertRaises(ValidationError):
            AgeValidator.validate_age(future, context="membership")

    def test_control_real_date_string_still_refused_when_under_age(self):
        result = AgeValidator.validate_age(add_years(today(), -2), context="membership", throw_on_error=False)
        self.assertFalse(result.is_valid)

    def test_calculate_age_none_is_a_validation_error_not_a_type_error(self):
        with self.assertRaises(ValidationError):
            AgeValidator.calculate_age(None)

    def test_member_age_requirements_with_no_birth_date_does_not_raise(self):
        member = frappe._dict(birth_date=None, name="x", interested_in_volunteering=1)
        validate_member_age_requirements(member)
        member.birth_date = ""
        validate_member_age_requirements(member)
