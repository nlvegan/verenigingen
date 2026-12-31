"""The Mollie debug page and every endpoint that only this page calls: administrators and the Treasurer.

Per shipped Role Profile. The endpoints are collected from the code, so a new one is tested by itself.
"""

import inspect
from unittest.mock import MagicMock, patch

import frappe

from verenigingen.patches.v2_2.mollie_debug_page_rules_without_staff import execute
from verenigingen.setup.critical_operation_rules_setup import (
    restore_site_critical_operation_rules,
    snapshot_critical_operation_rules,
)
from verenigingen.templates.pages import mollie_payments_debug as page
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.api import balance_transaction_processing as balance_api

ADMITTED = ("Verenigingen Administrator", "Verenigingen System Administrator", "Verenigingen Treasurer")
STAFF, NATIONAL = "Verenigingen Staff", "Verenigingen National Board Member"
REFUSED = (STAFF, NATIONAL, "Verenigingen Chapter Board Member", "Verenigingen Auditor", "Verenigingen Volunteer")
# The Member form has buttons for these two, so they are not of this page alone
ALSO_ON_THE_MEMBER_FORM = {"admin_cancel_subscription", "admin_revoke_mandate"}
# Narrower than the page: they ask for the role Verenigingen Administrator
ADMINISTRATOR_ONLY = {"admin_delete_customer", "create_subscription", "create_scheduled_subscription"}
# The page's own check, the access tier of the endpoint, or create_mandate, which hides the reason
REFUSAL = "Access denied|not have permission|Failed to create mandate|Insufficient|Access Denied"


def _endpoints_dpp(module):
    return {
        name: function
        for name, function in vars(module).items()
        if inspect.isroutine(function) and function in frappe.whitelisted and function.__module__ == module.__name__
    }


class _Reached(Exception):
    """The work behind the check was started."""


class TestMollieDebugPageProfiles(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.users = {}
        # Mock justified: external service - everything behind the check talks to Mollie
        started = MagicMock(side_effect=_Reached("reached"))
        for target, name in (
            (page, "MollieDebugService"),
            (balance_api, "BalanceTransactionProcessor"),
            (balance_api, "get_bank_transaction_creator"),
        ):
            stub = patch.object(target, name, started)
            stub.start()
            self.addCleanup(stub.stop)
        self.started = started
        for name in (
            "retrieve_customer_payments_for_processing",
            "batch_process_dues_payments",
            "bulk_retrieve_all_member_payments",
            "bulk_process_member_payments",
        ):
            stub = patch.object(page.bulk_payment_admin_service, name, self._shared_service_dpp)
            stub.start()
            self.addCleanup(stub.stop)

    def _shared_service_dpp(self, *args, access_check, **kwargs):
        """The shared service refuses when the check of the page says no."""
        if not access_check():
            return {"error": "Access denied"}
        self.started()

    def _user_dpp(self, profile):
        if profile not in self.users:
            email = f"dpp-{frappe.generate_hash(length=8)}0@example.com"
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": "Dpp",
                    "send_welcome_email": 0,
                    "role_profiles": [{"role_profile": profile}],
                }
            ).insert()
            self.users[profile] = email
        return self.users[profile]

    def _call_dpp(self, function):
        """(the work was started, the answer)"""
        values = {"months_back": 1, "days": 1, "limit": 1, "amount": 1, "interval_unit": "months"}
        values |= {"from_date": "2026-01-01", "until_date": "2026-01-02", "payment_ids": "[]"}
        arguments = {
            name: values.get(name, "x")
            for name, parameter in inspect.signature(function).parameters.items()
            if parameter.default is inspect.Parameter.empty
        }
        self.started.reset_mock()
        try:
            answer = str(function(**arguments))
        except _Reached:
            answer = "reached"
        except (frappe.PermissionError, frappe.ValidationError) as refusal:
            answer = str(refusal)
        return self.started.called, answer

    def test_there_are_endpoints_to_test(self):
        self.assertGreater(len(_endpoints_dpp(page)), 25)
        self.assertEqual(len(_endpoints_dpp(balance_api)), 7)
        self.assertLessEqual(ALSO_ON_THE_MEMBER_FORM | ADMINISTRATOR_ONLY, set(_endpoints_dpp(page)))

    def test_the_page_opens_for_administrators_and_the_treasurer_only(self):
        for profile in ADMITTED:
            with self.subTest(profile=profile), self.as_user(self._user_dpp(profile)):
                context = frappe._dict()
                page.get_context(context)
                self.assertEqual(context.title, "Mollie Payments Debug")
        for profile in REFUSED:
            with self.subTest(profile=profile), self.as_user(self._user_dpp(profile)):
                with self.assertRaises(frappe.PermissionError):
                    page.get_context(frappe._dict())

    def test_every_endpoint_refuses_the_other_profiles(self):
        endpoints = {**_endpoints_dpp(page), **_endpoints_dpp(balance_api)}
        for profile in REFUSED:
            with self.as_user(self._user_dpp(profile)):
                for name in sorted(set(endpoints) - ALSO_ON_THE_MEMBER_FORM):
                    with self.subTest(profile=profile, endpoint=name):
                        started, answer = self._call_dpp(endpoints[name])
                        self.assertFalse(started, answer)
                        self.assertRegex(answer, REFUSAL)

    def test_every_endpoint_works_for_administrators_and_the_treasurer(self):
        endpoints = {**_endpoints_dpp(page), **_endpoints_dpp(balance_api)}
        for profile in ADMITTED:
            with self.as_user(self._user_dpp(profile)):
                for name in sorted(endpoints):
                    if name in ADMINISTRATOR_ONLY and profile == "Verenigingen Treasurer":
                        continue
                    with self.subTest(profile=profile, endpoint=name):
                        started, answer = self._call_dpp(endpoints[name])
                        if name != "create_mandate":  # says the same whatever went wrong
                            self.assertNotRegex(answer, REFUSAL)
                        # a few only look in our own bank transactions
                        self.assertTrue(started or "'status': 'success'" in answer, answer)

    def test_the_rules_no_longer_name_staff_and_keep_the_rest(self):
        """An existing site: the rows still name Staff, and one was tuned by an operator."""
        roles = "System Manager\nVerenigingen Administrator\nVerenigingen Staff\nVerenigingen Treasurer"
        for name in ("list_customers", "bulk_retrieve_all_member_payments"):
            frappe.db.set_value(
                "Critical Operation Rule", name, {"required_roles": roles, "rate_limit_calls": 7}
            )
        execute()
        execute()
        fields = ["required_roles", "rate_limit_calls"]
        self.assertEqual(
            frappe.db.get_value("Critical Operation Rule", "list_customers", fields),
            (roles.replace("\nVerenigingen Staff", ""), 7),
        )
        shared = frappe.db.get_value("Critical Operation Rule", "bulk_retrieve_all_member_payments", fields)
        self.assertEqual(shared, (roles, 7), "the Mollie payments page has an endpoint of this name")

    def test_the_migrate_that_runs_the_patch_does_not_undo_it(self):
        """after_migrate puts back every rule as it was before the migrate."""
        roles = "System Manager\nVerenigingen Staff"
        frappe.db.set_value("Critical Operation Rule", "list_customers", "required_roles", roles)
        snapshot_critical_operation_rules()
        execute()
        restore_site_critical_operation_rules()
        kept = frappe.db.get_value("Critical Operation Rule", "list_customers", "required_roles")
        self.assertEqual(kept, "System Manager")

    def test_the_two_buttons_of_the_member_form_stay_as_they_were(self):
        for profile in (STAFF, NATIONAL, *ADMITTED):
            with self.as_user(self._user_dpp(profile)):
                for name in sorted(ALSO_ON_THE_MEMBER_FORM):
                    with self.subTest(profile=profile, endpoint=name):
                        self.assertTrue(self._call_dpp(getattr(page, name))[0])
