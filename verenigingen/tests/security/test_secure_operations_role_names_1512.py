"""
#1512: every role named in ESCALATION_ALLOWED_ROLES / BYPASS_VALIDATION_ALLOWED_ROLES must be a
real Role. "Verenigingen System Administrator" is a Role PROFILE, never a Role, so listing it
implied a grant no user can hold (the lists are matched against frappe.get_roles()).
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.secure_operations import BYPASS_VALIDATION_ALLOWED_ROLES, ESCALATION_ALLOWED_ROLES

PROFILE_ONLY_NAME_1512 = "Verenigingen System Administrator"


class TestSecureOperationsRoleNames1512(EnhancedTestCase):
    def test_every_listed_name_is_a_real_role(self):
        for label, names in (
            ("ESCALATION_ALLOWED_ROLES", ESCALATION_ALLOWED_ROLES),
            ("BYPASS_VALIDATION_ALLOWED_ROLES", BYPASS_VALIDATION_ALLOWED_ROLES),
        ):
            missing = sorted(n for n in names if not frappe.db.exists("Role", n))
            self.assertEqual(missing, [], f"{label} names roles that do not exist: {missing}")

    def test_control_the_dead_name_is_a_profile_not_a_role(self):
        """Control: the removed name really is a Role Profile and really is not a Role, so the
        check above can tell the two apart (a name-only lookup in Role Profile would pass it)."""
        self.assertTrue(frappe.db.exists("Role Profile", PROFILE_ONLY_NAME_1512))
        self.assertFalse(frappe.db.exists("Role", PROFILE_ONLY_NAME_1512))

    def test_lists_keep_their_real_members(self):
        self.assertIn("System Manager", BYPASS_VALIDATION_ALLOWED_ROLES)
        for name in ("System Manager", "Verenigingen Administrator", "Verenigingen Staff", "Verenigingen Treasurer"):
            self.assertIn(name, ESCALATION_ALLOWED_ROLES)
