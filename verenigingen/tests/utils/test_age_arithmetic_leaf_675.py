"""#675 -- utils/validation_utilities must not depend on the services layer.

AgeValidator.calculate_age used to import member_age_service (services) while
member_age_service imported AgeValidator back; only function-local imports kept
that from failing at boot. The arithmetic now lives in a leaf module under utils/.
"""

import ast
import os
import unittest
from datetime import date

import verenigingen.utils.age_arithmetic as leaf_module
import verenigingen.utils.validation_utilities as validation_utilities_module
from verenigingen.utils.age_arithmetic import completed_years


def _imported_modules(module, module_scope_only=False):
    tree = ast.parse(open(module.__file__).read())
    nodes = tree.body if module_scope_only else list(ast.walk(tree))
    found = []
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module:
            found.append(node.module)
        elif isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
    return found


class TestAgeArithmeticLeaf675(unittest.TestCase):
    def test_validation_utilities_has_no_services_import_at_any_scope(self):
        services = [
            m for m in _imported_modules(validation_utilities_module) if m.startswith("verenigingen.services")
        ]
        self.assertEqual(services, [])

    def test_validation_utilities_takes_the_leaf_at_module_scope(self):
        self.assertIn(
            "verenigingen.utils.age_arithmetic",
            _imported_modules(validation_utilities_module, module_scope_only=True),
        )

    def test_member_age_service_takes_both_imports_at_module_scope(self):
        from verenigingen.services.member.utils import member_age_service

        top = _imported_modules(member_age_service, module_scope_only=True)
        self.assertIn("verenigingen.utils.age_arithmetic", top)
        self.assertIn("verenigingen.utils.validation_utilities", top)

    def test_leaf_imports_nothing_from_this_app(self):
        self.assertEqual([m for m in _imported_modules(leaf_module) if m.startswith("verenigingen")], [])

    def test_birthday_today_counts_the_full_year(self):
        self.assertEqual(completed_years(date(2000, 6, 15), date(2026, 6, 15)), 26)

    def test_day_before_birthday_is_one_year_younger(self):
        self.assertEqual(completed_years(date(2000, 6, 15), date(2026, 6, 14)), 25)

    def test_leap_day_birthday_passes_on_march_first_not_on_feb_28_in_a_non_leap_year(self):
        born = date(2000, 2, 29)
        self.assertEqual(completed_years(born, date(2027, 2, 28)), 26)
        self.assertEqual(completed_years(born, date(2027, 3, 1)), 27)
        self.assertEqual(completed_years(born, date(2028, 2, 29)), 28)

    def test_future_birth_date_is_negative_not_clamped(self):
        self.assertEqual(completed_years(date(2027, 1, 1), date(2026, 1, 1)), -1)
