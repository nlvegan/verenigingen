"""The five Mollie/Ponto admin pages gate on ``Roles.PAYMENT_ADMIN_ROLES``, not on private lists (#3905).
The Mollie debug page has the same list without Staff.

Each page carried its own copy of ``[System Manager, Administrator, Verenigingen Administrator,
Verenigingen Staff, "Treasurer"]``. "Treasurer" is not a Role on a real site (the role is
"Verenigingen Treasurer"; "Treasurer" is only a Team Role name), so the entry never matched --
until someone creates a Role of that name, at which point it silently opened Mollie payment
creation, mandate and subscription tools to its holders. The gate must follow the shared constant.

Callers are scratch users holding ONE role each, so no blanket doctype access hides a refusal.
"""

import frappe

from verenigingen.templates.pages import (
    mollie_bulk_payment_creation,
    mollie_payment_processing,
    mollie_payments_debug,
    mollie_subscription_recreation,
    ponto_api_debug,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.constants import Roles

STRAY_ROLE = "Treasurer"

# (module, gate function name)
GATES = (
    (mollie_bulk_payment_creation, "has_admin_access"),
    (mollie_subscription_recreation, "has_admin_access"),
    (mollie_payments_debug, "has_mollie_debug_access"),
    (mollie_payment_processing, "has_payment_processing_access"),
    (ponto_api_debug, "has_ponto_debug_access"),
)


class TestAdminPageRoleGate3905(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        if not frappe.db.exists("Role", STRAY_ROLE):
            frappe.get_doc({"doctype": "Role", "role_name": STRAY_ROLE, "desk_access": 0}).insert(
                ignore_permissions=True
            )
        self.track_doc("Role", STRAY_ROLE)

    def test_every_admin_role_opens_every_page_but_staff_not_the_debug_page(self):
        """The Mollie debug page is for administrators and the Treasurer (maintainer, 2026-12-30)."""
        # Literal set, not derived from PAYMENT_ADMIN_ROLES: a test that iterates the constant it
        # checks follows the constant, so dropping Staff from it stayed green (review of cce9b35e3).
        expected_admins = {Roles.SYSTEM_MANAGER, Roles.VERENIGINGEN_ADMIN, Roles.VERENIGINGEN_STAFF}
        self.assertEqual(Roles.PAYMENT_ADMIN_ROLES, frozenset(expected_admins | {Roles.TREASURER}))
        for role in sorted(expected_admins):
            with self.as_role(role):
                for module, gate in GATES:
                    with self.subTest(role=role, page=module.__name__):
                        opens = role != Roles.VERENIGINGEN_STAFF or module is not mollie_payments_debug
                        self.assertEqual(getattr(module, gate)(), opens)

    def test_treasurer_only_user_opens_every_page(self):
        """Maintainer ruling on #3905 (2026-12-06): Verenigingen Treasurer may open these pages.

        The user holds the bare Role only (``as_role`` would hand over the Treasurer PROFILE,
        which also carries Staff and would pass for the wrong reason).
        """
        email = f"treasurer.only.{frappe.generate_hash(length=6)}@test.invalid"
        self.create_test_user(email, roles=[Roles.TREASURER])
        with self.as_user(email):
            roles = set(frappe.get_roles())
            self.assertIn(Roles.TREASURER, roles)
            self.assertFalse(roles & Roles.ADMIN_ROLES, "control: no admin-set role")
            for module, gate in GATES:
                with self.subTest(page=module.__name__):
                    self.assertTrue(getattr(module, gate)())

    def test_stray_treasurer_role_is_refused_everywhere(self):
        """The phantom "Treasurer" entry must not match a role someone happens to create."""
        with self.as_role(STRAY_ROLE):
            self.assertIn(STRAY_ROLE, frappe.get_roles())
            for module, gate in GATES:
                with self.subTest(page=module.__name__):
                    self.assertFalse(getattr(module, gate)())
                    with self.assertRaises(frappe.PermissionError):
                        module.get_context(frappe._dict())

    def test_plain_member_is_refused_everywhere(self):
        """Control: the gates still refuse an unrelated role, so the tests above can fail."""
        with self.as_role(Roles.VERENIGINGEN_MEMBER):
            for module, gate in GATES:
                with self.subTest(page=module.__name__):
                    self.assertFalse(getattr(module, gate)())
