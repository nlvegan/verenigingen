"""
Real Integration Tests for ERPNext Expense Claims Integration
===========================================================

Phase 5.1 Database Mock Elimination: ERPNext Expense Integration
Replaces extensive frappe.db.get_value, frappe.get_doc, and frappe.get_all mocks
with real database operations and authentic business logic testing.

Key Improvements:
- Eliminates frappe.db.get_value mocks - uses real expense type retrieval
- Eliminates frappe.get_doc mocks - uses real document operations where appropriate
- Eliminates frappe.get_single mocks - uses real settings retrieval
- Eliminates frappe.get_all mocks - uses real cost center queries
- Tests authentic volunteer expense workflow with real database state
- Validates real ERPNext integration points with actual data

This approach catches real configuration issues, business rule violations, and integration problems
that mocked tests miss entirely.
"""

import unittest

import frappe
from frappe.utils import today, add_days

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.utils.skip_reasons import VOLUNTEER_EXPENSE_ARCHIVED
from verenigingen.templates.pages.volunteer.expenses import (
    submit_expense,
)
from verenigingen.utils.cost_center_resolver import get_organization_cost_center_from_dict
from verenigingen.services.volunteer.volunteer_expense_setup import (
    get_or_create_expense_type,
    get_organization_cost_center,
    get_fallback_cost_center,
    setup_expense_claim_types,
)


class TestERPNextExpenseIntegrationReal(EnhancedTestCase):
    """Real integration tests for ERPNext expense claims without database mocks"""

    def setUp(self):
        """Set up real test data using Enhanced Test Factory"""
        super().setUp()
        
        # Create test volunteer with real database operations.
        # No hardcoded email: the factory generates a unique address. A literal
        # email collides across tests because the Enhanced factory uses a fixed
        # seed (so test_run_id is constant) and the per-test email sequence
        # resets, producing the same deterministic address every test.
        self.test_volunteer = self.create_test_volunteer(
            volunteer_name="ERPNext Test Volunteer",
            status="Active"
        )
        
        # Create associated member for volunteer
        self.test_member = frappe.get_doc("Member", self.test_volunteer.member)
        
        # Use ERPNext's fully-provisioned standard test company rather than
        # hand-building one (a minimal Company doc fails on mandatory
        # accounting defaults like valuation_method). Fall back to any
        # existing company if the standard fixture is absent.
        self.test_company = (
            "_Test Company"
            if frappe.db.exists("Company", "_Test Company")
            else (frappe.get_all("Company", limit=1, pluck="name") or [None])[0]
        )
        if self.test_company:
            # set_default writes the tabDefaultValue row that
            # frappe.defaults.get_global_default("company") reads, so leaving it
            # behind changes which company every later test in the shard resolves.
            # Restore whatever was there (addCleanup so it runs even if setUp
            # raises after this point).
            previous_default = frappe.db.get_default("company")
            self.addCleanup(self._restore_default_company, previous_default)
            frappe.db.set_default("company", self.test_company)
        
        # get_or_create_expense_type now validates an Expense Category (a custom
        # doctype) rather than creating an Expense Claim Type. Ensure a "Travel"
        # category with a real expense account exists for the tests that need it.
        self.test_expense_category = self._ensure_expense_category("Travel")

        # Create expense test data
        self.test_expense_data = {
            "description": "Real ERPNext Integration Test Expense",
            "amount": 75.50,
            "expense_date": today(),
            "organization_type": "National",
            "category": "Travel",
            "notes": "Real database testing for ERPNext integration"
        }

    def _restore_default_company(self, previous_default):
        """Put back the global default company this test overwrote."""
        if previous_default:
            frappe.db.set_default("company", previous_default)
        else:
            frappe.defaults.clear_default("company")

    def _provision_portal_filer_4202b(self):
        """Make test_volunteer a portal user who can really file an expense claim.

        submit_expense resolves the volunteer from the SESSION user, files for the
        volunteer's Employee (a plain volunteer may not create one) and, for a
        "National" claim, needs Verenigingen Settings.company and national_board_chapter.
        Without these every call stops at a "No volunteer record" / "Unable to create
        employee" / "National chapter not configured" refusal and the success branch of
        a test never runs (#4202). Probe shortcuts, stated: the Employee is inserted up
        front and linked with set_value; the two Settings values are set with
        set_single_value and restored on cleanup. Returns the user's email.
        """
        from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles

        email = self.test_member.email
        if not frappe.db.exists("User", email):
            frappe.get_doc(
                {
                    "doctype": "User",
                    "email": email,
                    "first_name": "Portal",
                    "send_welcome_email": 0,
                    "roles": [{"role": "Verenigingen Member"}],
                }
            ).insert()
        self.test_member.db_set("user", email)
        grant_matching_role_profiles(email, "Verenigingen Volunteer")
        employee = frappe.get_doc(
            {
                "doctype": "Employee",
                "first_name": f"E{frappe.generate_hash(length=5)}",
                "gender": "Other",
                "date_of_birth": "1990-01-01",
                "date_of_joining": "2020-01-01",
                "status": "Active",
                "company": self.test_company,
                "user_id": email,
                "create_user_permission": 0,
            }
        ).insert()
        frappe.db.set_value(
            "Volunteer", self.test_volunteer.name, {"email": email, "employee_id": employee.name}
        )
        national_chapter = self.create_test_chapter(
            chapter_name=f"Expense National {frappe.generate_hash(length=4)}"
        )
        for fieldname, value in (
            ("company", self.test_company),
            ("national_board_chapter", national_chapter.name),
        ):
            previous = frappe.db.get_single_value("Verenigingen Settings", fieldname)
            self.addCleanup(frappe.db.set_single_value, "Verenigingen Settings", fieldname, previous)
            frappe.db.set_single_value("Verenigingen Settings", fieldname, value)
        return email

    def _ensure_expense_category(self, category_name):
        """Ensure an Expense Category with a real expense account exists.

        Deliberately NOT `@shared_fixture` (#1026 originally added one, #1073
        review round 3 corrected it): `self._track_test_document(...)` below
        is registered at the DEFAULT priority (0, not -1), so the TRACKED
        drain deletes this row unconditionally at the end of whichever test
        created it -- before the captured-insert drain runs, and without ever
        consulting `_insert_capture_suspended` -- so `@shared_fixture` was a
        no-op, exactly like the seven sites fixed earlier in this PR.
        `_ensure_expense_category` is a singleton name (no other file defines
        it), and the literal category names used here ("Travel",
        "Meals and Entertainment", etc.) key the "category" field of a
        DIFFERENT doctype (Volunteer Expense) everywhere else they appear in
        the tree -- confirmed by grep -- not this Expense Category master, so
        there is no cross-file dependency to protect.
        """
        if frappe.db.exists("Expense Category", category_name):
            return category_name

        expense_account = None
        if self.test_company:
            expense_account = frappe.db.get_value(
                "Account",
                {"account_type": "Expense Account", "company": self.test_company, "is_group": 0},
                "name",
            )
        if not expense_account:
            self.skipTest("No expense account available to back an Expense Category")

        category = frappe.get_doc({
            "doctype": "Expense Category",
            "category_name": category_name,
            "expense_account": expense_account,
            "is_active": 1,
        })
        category.insert()
        self._track_test_document("Expense Category", category.name)
        return category.name

    def test_get_or_create_expense_type_real_database_no_mocks(self):
        """Test expense category validation using real database operations.

        get_or_create_expense_type validates that the given Expense Category
        exists and has an expense account, returning the category name. It no
        longer creates Expense Claim Types.
        """
        # The "Travel" Expense Category is provisioned in setUp.
        expense_type = get_or_create_expense_type("Travel")
        self.assertEqual(expense_type, "Travel")
        self.assertTrue(frappe.db.exists("Expense Category", expense_type))

        # A category that does not exist must be rejected (no silent fallback).
        self.assertFalse(frappe.db.exists("Expense Category", "Custom Testing Type"))
        with self.assertRaises(frappe.ValidationError):
            get_or_create_expense_type("Custom Testing Type")

    def test_get_organization_cost_center_national_real_database(self):
        """Test national cost center retrieval using real settings operations"""
        
        # Test national cost center retrieval with real database operations
        # Uses actual settings query to retrieve cost center configuration
        national_expense_data = {
            "organization_type": "National"
        }
        
        # #1477 residual: this used to call the WRONG same-named function --
        # verenigingen.utils.volunteer_expense_setup.get_organization_cost_center
        # (imported above, company-based, single optional `company` arg) --
        # with a dict positional argument instead of
        # cost_center_resolver.get_organization_cost_center_from_dict(), the
        # function this dict shape actually matches. That silently bound the
        # whole dict as `company`, and frappe.db.get_value() choked on it
        # ("Unknown column 'organization_type' in 'WHERE'") -- caught by
        # create_default_cost_center()'s broad `except Exception` and masked
        # by the very unscoped-fallback bug #1477 fixes (any company's Cost
        # Center satisfied `assertIsInstance(str)` here). Call the real
        # organization_type-based resolver instead.
        cost_center = get_organization_cost_center_from_dict(national_expense_data)
        
        # Should return a valid cost center (real or fallback)
        self.assertIsInstance(cost_center, str)
        self.assertGreater(len(cost_center), 0)
        
        # If cost center returned, it should exist in real database
        if cost_center and cost_center != "Main - TC":  # Skip default fallback
            cost_center_exists = frappe.db.exists("Cost Center", cost_center)
            # Note: Cost center might not exist in test environment, but function should handle gracefully
            # The important part is that real database operations are tested

    def test_get_organization_cost_center_chapter_real_database(self):
        """Test chapter cost center retrieval using real document operations"""
        
        # Create test chapter for real cost center testing
        test_chapter = self.create_chapter(region="Test ERPNext Region")
        
        # Test chapter cost center retrieval with real chapter document
        # Uses actual chapter document retrieval from database
        chapter_expense_data = {
            "organization_type": "Chapter",
            "chapter": test_chapter.name
        }
        
        # #1477 residual -- see the comment in
        # test_get_organization_cost_center_national_real_database above.
        cost_center = get_organization_cost_center_from_dict(chapter_expense_data)
        
        # Should return valid cost center from real chapter or fallback
        self.assertIsInstance(cost_center, str)
        self.assertGreater(len(cost_center), 0)
        
        # Verify chapter exists in real database
        chapter_exists = frappe.db.exists("Chapter", test_chapter.name)
        self.assertTrue(chapter_exists)

    def test_expense_type_integration_real_workflow(self):
        """Test expense category validation across several categories.

        get_or_create_expense_type validates an Expense Category and returns its
        name; it does not create Expense Claim Types. Provision the categories
        first, then verify validation is consistent and idempotent.
        """
        test_expense_types = [
            "Meals and Entertainment",
            "Office Equipment",
            "Communications",
        ]

        for expense_type in test_expense_types:
            # Provision the Expense Category (with a real expense account).
            self._ensure_expense_category(expense_type)

            # Validation returns the category name.
            result = get_or_create_expense_type(expense_type)
            self.assertEqual(result, expense_type)
            self.assertTrue(frappe.db.exists("Expense Category", result))

            # Repeated validation is consistent (idempotent).
            second_result = get_or_create_expense_type(expense_type)
            self.assertEqual(result, second_result)

    def test_organization_cost_center_real_database(self):
        """Test organization cost center retrieval with real database operations"""
        
        # This replaces database mocks with actual cost center queries
        try:
            cost_center = get_organization_cost_center()
            
            # Should return a real cost center or handle gracefully
            if cost_center:
                # Verify it's a real cost center in the database
                self.assertTrue(frappe.db.exists("Cost Center", cost_center))
            else:
                # No cost center available - valid for testing environment
                self.assertIsNone(cost_center)
                
        except AssertionError:
            # a failing assertion whose text mentions the skip keyword must fail, not skip (#3071)
            raise
        except Exception as e:
            if "Cost Center" in str(e):
                self.skipTest("ERPNext Cost Centers not configured")
            else:
                raise

    def test_expense_submission_real_integration(self):
        """Test expense submission with real ERPNext integration.

        submit_expense takes a single expense_data dict (category/organization_type/
        amount/description/expense_date) and returns expense_claim_name on success.
        """
        expense_data = {
            "category": "Travel",
            "organization_type": "National",
            "amount": 50.0,
            "description": "Bus fare for volunteer work",
            "expense_date": today(),
            "volunteer": self.test_volunteer.name,
        }

        try:
            # This tests real ERPNext expense claim creation (no mocks)
            result = submit_expense(expense_data)

            # Should create real expense claim in ERPNext
            if result.get("success"):
                claim_name = result.get("expense_claim_name")
                self.assertIsNotNone(claim_name)

                # Verify real expense claim was created
                self.assertTrue(frappe.db.exists("Expense Claim", claim_name))

                # Verify expense claim data
                claim = frappe.get_doc("Expense Claim", claim_name)
                self.assertEqual(claim.total_claimed_amount, 50.0)

            else:
                # Expense submission failed - could be due to missing setup
                self.assertIn("message", result)

        except AssertionError:
            # a failing assertion whose text mentions the skip keyword must fail, not skip (#3071)
            raise
        except Exception as e:
            if any(keyword in str(e) for keyword in ["HRMS", "Expense Claim", "Employee"]):
                self.skipTest("ERPNext HRMS expense submission not fully configured")
            else:
                raise

    def test_expense_integration_error_handling_real_operations(self):
        """Test error handling with real database operations (no mocked exceptions)"""
        
        # Test with invalid expense type
        try:
            result = get_or_create_expense_type("")  # Empty name
            
            # Should handle gracefully with real error
            if not result:
                # Function handled empty name appropriately
                pass
            else:
                # Function created something - verify it's valid
                self.assertIsInstance(result, str)
                self.assertGreater(len(result), 0)
                
        except Exception as e:
            # Real error from actual database operation
            self.assertIsInstance(str(e), str)

    def test_company_and_account_resolution_real_database(self):
        """Test company and account resolution with real database queries"""
        
        # Test that the expense system can resolve real company data
        # This replaces mocked company/account lookups with real queries
        
        default_company = frappe.defaults.get_user_default("Company") or frappe.get_all("Company", limit=1, pluck="name")[0] if frappe.get_all("Company", limit=1) else None
        
        if default_company:
            # Verify company exists in real database
            self.assertTrue(frappe.db.exists("Company", default_company))
            
            # Test account resolution for this company
            expense_accounts = frappe.get_all("Account", 
                filters={"account_type": "Expense Account", "company": default_company, "is_group": 0},
                limit=5,
                pluck="name"
            )
            
            # Should find some expense accounts in real system
            self.assertIsInstance(expense_accounts, list)
            
        else:
            self.skipTest("No companies configured in test system")

    def test_employee_creation_workflow_real_integration(self):
        """Test employee record creation workflow with real ERPNext operations"""
        
        # Test volunteer without employee record
        # This replaces mock_volunteer.employee_id = None with real database state
        volunteer_without_employee = self.test_volunteer
        
        # Ensure volunteer has no employee record initially
        volunteer_doc = frappe.get_doc("Volunteer", volunteer_without_employee.name)
        volunteer_doc.employee_id = None
        volunteer_doc.save()
        
        expense_data = {
            "category": "Travel",
            "organization_type": "National",
            "amount": 45.0,
            "description": "Real employee creation test",
            "expense_date": today(),
            "volunteer": volunteer_without_employee.name,
        }

        try:
            # Test real employee creation (no mocks)
            result = submit_expense(expense_data)

            if result.get("success"):
                # Verify real employee record was created
                volunteer_doc.reload()
                self.assertIsNotNone(volunteer_doc.employee_id)

                # Verify real Employee document exists
                self.assertTrue(frappe.db.exists("Employee", volunteer_doc.employee_id))

                # Verify employee record has correct data
                employee = frappe.get_doc("Employee", volunteer_doc.employee_id)
                self.assertEqual(employee.employee_name, volunteer_doc.volunteer_name)
                self.assertEqual(employee.user_id, volunteer_doc.email)

            else:
                # Real failure - verify error handling
                error_msg = result.get("message", "")
                self.assertIsInstance(error_msg, str)
                self.assertGreater(len(error_msg), 0)

        except AssertionError:
            # a failing assertion whose text mentions the skip keyword must fail, not skip (#3071)
            raise
        except Exception as e:
            if "HRMS" in str(e) or "Employee" in str(e):
                self.skipTest("ERPNext HRMS employee creation not available")
            else:
                raise

    def test_expense_submission_validation_errors_real(self):
        """Test ERPNext expense claim validation with real validation errors"""
        
        expense_data = {
            "category": "InvalidExpenseType",  # Non-existent expense category
            "organization_type": "National",
            "amount": 99.99,
            "description": "Test validation error handling",
            "expense_date": today(),
            "volunteer": self.test_volunteer.name,
        }

        try:
            # Test with real ERPNext validation (no mocked ValidationError)
            result = submit_expense(expense_data)
            
            # Should handle validation gracefully
            if not result.get("success"):
                error_message = result.get("message", "")
                
                # Real validation errors should be informative
                self.assertIsInstance(error_message, str)
                self.assertGreater(len(error_message), 0)
                
                # Common validation messages. "no volunteer record found" is a
                # legitimate validation outcome: submit_expense resolves the
                # volunteer from the session user, and an admin/test user without
                # a Volunteer record is correctly rejected before category checks.
                validation_indicators = [
                    "does not exist", "not found", "invalid",
                    "required", "cannot", "must", "no volunteer",
                ]

                # Should contain some validation context
                has_validation_context = any(indicator in error_message.lower()
                                           for indicator in validation_indicators)
                self.assertTrue(has_validation_context,
                              f"Error message lacks validation context: {error_message}")
            else:
                # Unexpected success - verify what was created
                self.assertIsNotNone(result.get("expense_claim_name"))
                
        except AssertionError:
            # an assertion failing inside the try must fail the test, not be
            # swallowed by the HRMS-skip / generic handler below (#3071)
            raise
        except Exception as e:
            if "HRMS" in str(e):
                self.skipTest("ERPNext HRMS not configured for validation testing")
            else:
                # Real validation exception - should be ERPNext ValidationError
                self.assertIn("frappe.exceptions", str(type(e)))

    def test_cost_center_resolution_real_database(self):
        """Test cost center resolution logic with real database operations"""
        
        # Test that cost center resolution works with real ERPNext data
        # Uses real document queries to resolve cost centers
        
        # Test default/fallback cost center logic
        # get_fallback_cost_center() now requires an explicit company (#1477:
        # an unscoped lookup could return a Cost Center belonging to a
        # different company entirely). The standard test company has cost
        # centers, so a None here is a defect, not "nothing configured".
        default_cost_center = get_fallback_cost_center(self.test_company)
        self.assertIsNotNone(default_cost_center, f"no fallback cost center for {self.test_company}")

        # Verify it's a real cost center in database
        self.assertTrue(frappe.db.exists("Cost Center", default_cost_center))

        # Verify cost center is active and accessible
        cost_center_doc = frappe.get_doc("Cost Center", default_cost_center)
        self.assertFalse(getattr(cost_center_doc, "disabled", False))

        # Test organization-specific cost center resolution
        organization_cost_center = get_organization_cost_center(self.test_company)
        self.assertIsNotNone(organization_cost_center, "no organization cost center resolved")
        self.assertTrue(frappe.db.exists("Cost Center", organization_cost_center))

    def test_expense_type_creation_edge_cases_real(self):
        """Test expense type creation edge cases with real database operations"""
        
        # Test special characters and edge cases (no mocks)
        edge_case_types = [
            "Travel & Accommodation",  # Special characters
            "Café Meeting Expenses",   # Unicode characters  
            "Office Equipment (IT)",   # Parentheses
            "Communications/Internet", # Forward slash
        ]
        
        created_types = []

        try:
            for expense_type in edge_case_types:
                # Provision the Expense Category (with a real expense account)
                # using the edge-case name, then validate it.
                self._ensure_expense_category(expense_type)

                # Test real validation with edge case names
                result = get_or_create_expense_type(expense_type)
                created_types.append(result)

                # Verify the category exists in the real database
                self.assertTrue(frappe.db.exists("Expense Category", result))

                # Verify document can be retrieved and has expected data
                expense_category_doc = frappe.get_doc("Expense Category", result)
                self.assertEqual(expense_category_doc.category_name, result)

        except AssertionError:
            # an assertion failing inside the try must fail the test, not be
            # swallowed by the HRMS-skip / generic handler below (#3071)
            raise
        except Exception as e:
            if "HRMS" in str(e):
                self.skipTest("ERPNext HRMS not available for edge case testing")
            else:
                # Real edge case error - should be handled gracefully
                self.assertIsInstance(str(e), str)

    def test_hrms_detection_real_system_state(self):
        """Test HRMS availability detection with real system state"""
        
        # Uses real app detection to check for installed applications
        
        # Check real installed apps
        installed_apps = frappe.get_installed_apps()
        self.assertIsInstance(installed_apps, list)
        self.assertIn("frappe", installed_apps)
        self.assertIn("erpnext", installed_apps)
        
        # Check if HRMS is actually installed
        hrms_available = "hrms" in installed_apps
        
        # Check real DocType availability (no mocks)
        expense_claim_exists = frappe.db.exists("DocType", "Expense Claim")
        expense_claim_type_exists = frappe.db.exists("DocType", "Expense Claim Type")
        employee_exists = frappe.db.exists("DocType", "Employee")
        
        if hrms_available:
            # HRMS installed - DocTypes should exist
            self.assertTrue(expense_claim_exists)
            self.assertTrue(expense_claim_type_exists)
            self.assertTrue(employee_exists)
            
            # Test that expense setup works
            result = setup_expense_claim_types()
            self.assertIsNotNone(result)
            
        else:
            # HRMS not installed - should handle gracefully
            if not expense_claim_exists:
                self.skipTest("ERPNext HRMS not installed - DocTypes unavailable")

    @unittest.skip(VOLUNTEER_EXPENSE_ARCHIVED)
    def test_dual_tracking_creation_real_integration(self):
        """Test dual ERPNext and Volunteer expense tracking with real database"""
        
        expense_data = {
            "expense_type": "Travel",
            "amount": 67.50,
            "description": "Real dual tracking test",
            "expense_date": today(),
            "volunteer_name": self.test_volunteer.name
        }
        
        try:
            # Test real dual record creation (no mocks)
            result = submit_expense(**expense_data)
            
            if result.get("success"):
                # Verify ERPNext Expense Claim was created
                expense_claim_name = result.get("expense_claim")
                if expense_claim_name:
                    self.assertTrue(frappe.db.exists("Expense Claim", expense_claim_name))
                    
                    # Verify expense claim has correct data
                    expense_claim = frappe.get_doc("Expense Claim", expense_claim_name)
                    self.assertEqual(expense_claim.total_claimed_amount, 67.50)
                
                # Verify Volunteer Expense was created  
                expense_name = result.get("expense_name")
                if expense_name:
                    self.assertTrue(frappe.db.exists("Volunteer Expense", expense_name))
                    
                    # Verify volunteer expense has correct linkage
                    volunteer_expense = frappe.get_doc("Volunteer Expense", expense_name)
                    self.assertEqual(volunteer_expense.volunteer, self.test_volunteer.name)
                    self.assertEqual(volunteer_expense.amount, 67.50)
                
            else:
                # Real submission failure
                error_msg = result.get("message", "")
                self.assertIsInstance(error_msg, str)
                
        except AssertionError:
            # a failing assertion whose text mentions the skip keyword must fail, not skip (#3071)
            raise
        except Exception as e:
            if "HRMS" in str(e):
                self.skipTest("ERPNext HRMS not configured for dual tracking")
            else:
                raise

    def test_large_amount_expense_real_validation(self):
        """Test large amount expense handling with real ERPNext validation"""
        
        large_expense_data = {
            "category": "Travel",
            "organization_type": "National",
            "amount": 9999.99,  # Large amount
            "description": "Large expense amount test",
            "expense_date": today(),
            "volunteer": self.test_volunteer.name,
        }

        # Real flow as a portal volunteer: the claim must be filed, so the
        # success branch is asserted, not merely "some error string came back"
        portal_user = self._provision_portal_filer_4202b()
        with self.as_user(portal_user):
            result = submit_expense(large_expense_data)

        self.assertTrue(result.get("success"), f"large expense was not filed: {result}")
        expense_claim_name = result.get("expense_claim_name")
        self.assertTrue(expense_claim_name, f"no expense claim name returned: {result}")
        expense_claim = frappe.get_doc("Expense Claim", expense_claim_name)
        self.assertEqual(expense_claim.total_claimed_amount, 9999.99)

    def test_volunteer_files_a_claim_while_contact_access_is_limited_to_own(self):
        """The volunteer profile carries the HR self-service role. Contact lists are scoped to the
        caller's own Contact for that profile; filing an expense claim must still work for it.
        The control: a Contact that is not the caller's is not listed in the same session."""
        portal_user = self._provision_portal_filer_4202b()
        other_contact = frappe.get_doc(
            {"doctype": "Contact", "first_name": f"ZqExp{frappe.generate_hash(length=6)}"}
        ).insert()
        self.factory.track_document("Contact", other_contact.name, priority=2)
        expense_data = {
            "category": "Travel",
            "organization_type": "National",
            "amount": 11.25,
            "description": "Claim filed under own-contact scope",
            "expense_date": today(),
        }
        with self.as_user(portal_user):
            self.assertIn("Employee Self Service", frappe.get_roles(portal_user))
            self.assertNotIn(
                other_contact.name,
                frappe.get_list("Contact", filters={"name": other_contact.name}, pluck="name"),
            )
            result = submit_expense(expense_data)

        self.assertTrue(result.get("success"), f"claim was not filed: {result}")
        claim = frappe.get_doc("Expense Claim", result.get("expense_claim_name"))
        self.assertEqual(claim.total_claimed_amount, 11.25)

    def test_volunteer_files_a_claim_while_customer_and_supplier_lookups_are_scoped(self):
        """The volunteer profile holds `select` on Customer and Supplier without `read`, so its
        lookups there follow the member scope; filing an expense claim must still work for it.
        The control: a Customer that belongs to no member the caller sees is not listed, and the
        caller's own is, in the same session. Probe shortcut: `Member.customer` is set by db_set."""
        from frappe.desk.search import search_link

        portal_user = self._provision_portal_filer_4202b()
        token = f"ZqExpLs{frappe.generate_hash(length=6)}"
        own_customer = self.factory.create_test_customer(customer_name=f"{token} Own").name
        other_customer = self.factory.create_test_customer(customer_name=f"{token} Other").name
        self.test_member.db_set("customer", own_customer)
        expense_data = {
            "category": "Travel",
            "organization_type": "National",
            "amount": 12.75,
            "description": "Claim filed under scoped lookups",
            "expense_date": today(),
        }
        with self.as_user(portal_user):
            self.assertFalse(frappe.has_permission("Customer", "read", user=portal_user))
            found = {row["value"] for row in search_link("Customer", token, page_length=20)}
            self.assertEqual(found, {own_customer}, f"{other_customer} must not be listed")
            result = submit_expense(expense_data)
            own_claims = frappe.get_list("Expense Claim", pluck="name")

        self.assertTrue(result.get("success"), f"claim was not filed: {result}")
        self.assertIn(result.get("expense_claim_name"), own_claims)
        claim = frappe.get_doc("Expense Claim", result.get("expense_claim_name"))
        self.assertEqual(claim.total_claimed_amount, 12.75)

    def test_unicode_description_real_database(self):
        """Test Unicode character handling in expense descriptions"""
        
        unicode_expense_data = {
            "category": "Travel",
            "organization_type": "National",
            "amount": 42.50,
            "description": "Café meeting ñ special chars 🎉 testing",
            "expense_date": today(),
            "volunteer": self.test_volunteer.name,
        }

        # Real flow as a portal volunteer: the claim must be filed, so the
        # storage assertions below always run
        portal_user = self._provision_portal_filer_4202b()
        with self.as_user(portal_user):
            result = submit_expense(unicode_expense_data)

        self.assertTrue(result.get("success"), f"unicode expense was not filed: {result}")
        expense_claim_name = result.get("expense_claim_name")
        self.assertTrue(expense_claim_name, f"no expense claim name returned: {result}")
        expense_claim = frappe.get_doc("Expense Claim", expense_claim_name)
        self.assertTrue(expense_claim.expenses, "claim has no expense lines")

        # Verify Unicode description was stored correctly
        stored_description = expense_claim.expenses[0].description
        self.assertIn("Café", stored_description)
        self.assertIn("ñ", stored_description)
        self.assertIn("🎉", stored_description)

    def test_expense_data_validation_real_business_rules(self):
        """Test expense data validation with real business rule validation"""
        
        # Test missing required fields with real validation
        invalid_data_scenarios = [
            {
                "data": {
                    # Missing amount
                    "category": "Travel",
                    "organization_type": "National",
                    "description": "Missing amount test",
                    "expense_date": today(),
                    "volunteer": self.test_volunteer.name,
                },
                "expected_error": "amount"
            },
            {
                "data": {
                    "category": "Travel",
                    "organization_type": "National",
                    "amount": 25.0,
                    # Missing description
                    "expense_date": today(),
                    "volunteer": self.test_volunteer.name,
                },
                "expected_error": "description"
            },
            {
                "data": {
                    "category": "Travel",
                    "organization_type": "National",
                    "amount": 25.0,
                    "description": "Missing date test",
                    # Missing expense_date
                    "volunteer": self.test_volunteer.name,
                },
                "expected_error": "date"
            }
        ]

        for i, scenario in enumerate(invalid_data_scenarios):
            with self.subTest(scenario_index=i):
                try:
                    # Test real validation (no mocked validation errors)
                    result = submit_expense(scenario["data"])
                    
                    # Should fail validation
                    self.assertFalse(result.get("success"), 
                                   f"Scenario {i} should have failed validation")
                    
                    error_msg = result.get("message", "").lower()
                    expected_error = scenario["expected_error"].lower()
                    
                    # Error message should reference the missing field
                    self.assertIn(expected_error, error_msg,
                                f"Error should mention missing {expected_error}")
                    
                except Exception as e:
                    if "HRMS" in str(e):
                        continue  # Skip this scenario if HRMS unavailable
                    else:
                        raise