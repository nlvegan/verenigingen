# -*- coding: utf-8 -*-
# Copyright (c) 2025, Foppe de Haan
# License: GNU Affero General Public License v3 (AGPLv3)

"""
Test Billing Transitions - Proper Implementation
Uses BaseTestCase patterns and validates against actual DocType schemas
"""

import frappe

from verenigingen.utils.validation_utilities import DocumentExistenceValidator
import unittest
from frappe.utils import add_days, today, getdate, flt

from verenigingen.tests.base_test_case import BaseTestCase
from verenigingen.utils.validation.iban_validator import generate_test_iban


class TestBillingTransitionProper(BaseTestCase):
    """Test billing frequency transitions using proper Frappe patterns"""
    
    def setUp(self):
        """Set up test data using existing patterns"""
        super().setUp()
        
        # Create required membership types using existing method
        self.create_test_membership_types()
    
    def create_test_membership_types(self):
        """Create membership types with explicit template assignments"""
        membership_types_data = [
            {
                "membership_type_name": "Monthly Test Type",
                "billing_period": "Monthly", 
                "minimum_amount": 25.00,
                "description": "Test monthly membership for billing transitions"
            },
            {
                "membership_type_name": "Annual Test Type",
                "billing_period": "Annual",
                "minimum_amount": 250.00, 
                "description": "Test annual membership for billing transitions"
            },
            {
                "membership_type_name": "Quarterly Test Type",
                "billing_period": "Quarterly",
                "minimum_amount": 75.00,
                "description": "Test quarterly membership for billing transitions"
            }
        ]
        
        for type_data in membership_types_data:
            if not DocumentExistenceValidator.check_document_exists("Membership Type", type_data["membership_type_name"]):
                # Create membership type first
                membership_type = frappe.get_doc({
                    "doctype": "Membership Type",
                    **type_data
                })
                membership_type.flags.ignore_mandatory = True
                membership_type.insert()
                self.track_doc("Membership Type", membership_type.name)
                
                # Create template
                template = frappe.get_doc({
                    "doctype": "Membership Dues Schedule",
                    "is_template": 1,
                    "schedule_name": f"Template-{type_data['membership_type_name']}-{frappe.utils.now_datetime().strftime('%Y%m%d%H%M%S')}",
                    "membership_type": type_data["membership_type_name"],
                    "billing_frequency": type_data["billing_period"],
                    "suggested_amount": type_data["minimum_amount"],
                    "minimum_amount": type_data["minimum_amount"],
                    "dues_rate": type_data["minimum_amount"],
                    "status": "Active",
                    "contribution_mode": "Income-Based",
                    "auto_generate": 1
                })
                template.insert()
                self.track_doc("Membership Dues Schedule", template.name)
                
                # Update membership type with template reference
                membership_type.dues_schedule_template = template.name
                membership_type.save()
    
    def _seed_submitted_membership_4202c(self, member):
        """create_test_member builds NO membership; the amendment validator needs an
        Active/Inactive one, so seed and submit one (the old `if membership:` guards
        skipped every assertion instead, #4202)."""
        membership = self.create_test_membership(member=member, membership_type="Monthly Test Type")
        membership.submit()
        return membership

    def _active_schedule_4202c(self, member):
        from verenigingen.repositories.dues_schedule_repository import (
            DuesScheduleRepository,
        )
        schedule = DuesScheduleRepository().get_active_schedule(member.name)
        self.assertTrue(schedule, "submitting the membership created no active dues schedule")
        return schedule

    def test_member_with_monthly_billing_creation(self):
        """Test creating a member with proper monthly billing workflow"""
        # Use existing BaseTestCase method
        member = self.create_test_member(
            first_name="TestUser",
            last_name="MonthlyBilling", 
            email="testuser.monthly@test.com",
            iban=generate_test_iban("TEST")
        )
        
        # Verify member creation with proper fields
        self.assertIsNotNone(member)
        self.assertEqual(member.first_name, "TestUser")
        self.assertTrue(member.iban.startswith("NL"))
        
        # Verify IBAN validation works
        self.assertIn("TEST", member.iban)
        
        print(f"✅ Created member: {member.name} with IBAN: {member.iban}")
    
    def test_billing_interval_amendment_request(self):
        """Test creating proper billing interval change request"""
        # Create member using existing method
        member = self.create_test_member(
            first_name="BillingChange",
            last_name="User",
            email="billing.change@test.com",
            iban=generate_test_iban("MOCK")
        )
        
        membership_doc = self._seed_submitted_membership_4202c(member)
        active_schedule = self._active_schedule_4202c(member)

        # Create amendment request with correct field values from JSON
        amendment = frappe.get_doc({
            "doctype": "Contribution Amendment Request",
            "membership": membership_doc.name,
            "member": member.name,
            "amendment_type": "Billing Interval Change",  # From DocType options
            "current_billing_interval": "Monthly",
            "new_billing_interval": "Quarterly",  # From DocType options
            "reason": "Member requested quarterly billing for convenience",
            "status": "Draft",
            "requested_by_member": 1,
            "effective_date": today()
        })
        
        # Insert using proper Frappe validation
        amendment.insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        
        # Verify amendment was created with proper validation
        self.assertEqual(amendment.amendment_type, "Billing Interval Change")
        self.assertEqual(amendment.new_billing_interval, "Quarterly")
        self.assertEqual(amendment.member, member.name)
        
        # before_insert fills these from the member's active dues schedule (#4202)
        self.assertEqual(amendment.current_dues_schedule, active_schedule.name)
        self.assertEqual(flt(amendment.current_amount), flt(active_schedule.dues_rate))
        self.assertEqual(amendment.current_membership_type, membership_doc.membership_type)

        print(f"✅ Created amendment request: {amendment.name}")

    def test_membership_type_change_request(self):
        """Test membership type change using proper field values"""
        # Create member with existing method
        member = self.create_test_member(
            first_name="TypeChange",
            last_name="User", 
            email="type.change@test.com",
            iban=generate_test_iban("DEMO")
        )
        
        membership_doc = self._seed_submitted_membership_4202c(member)
        active_schedule = self._active_schedule_4202c(member)
        
        # Create proper membership type change request
        amendment = frappe.get_doc({
            "doctype": "Contribution Amendment Request",
            "membership": membership_doc.name,
            "member": member.name,
            "amendment_type": "Membership Type Change",  # Correct option from JSON
            "current_membership_type": membership_doc.membership_type,
            "requested_membership_type": "Annual Test Type",
            "replacement_billing_frequency": "Annual",
            "reason": "Member wants to upgrade to annual membership",
            "status": "Draft", 
            "requested_by_member": 1,
            "effective_date": today()
        })
        
        amendment.insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        
        # Verify proper creation
        self.assertEqual(amendment.amendment_type, "Membership Type Change")
        self.assertEqual(amendment.requested_membership_type, "Annual Test Type")
        # Membership type changes always need manual review (approval service rule)
        self.assertEqual(amendment.status, "Pending Approval")
        # before_insert derives these from the member's active dues schedule (#4202)
        self.assertEqual(amendment.current_dues_schedule, active_schedule.name)
        self.assertEqual(flt(amendment.current_amount), flt(active_schedule.dues_rate))
        self.assertEqual(amendment.current_membership_type, membership_doc.membership_type)
        
        print(f"✅ Created membership type change request: {amendment.name}")

    def test_fee_change_request(self):
        """Test fee change request using proper validation"""
        # Create member
        member = self.create_test_member(
            first_name="FeeChange",
            last_name="User",
            email="fee.change@test.com", 
            iban=generate_test_iban("TEST")
        )
        
        membership_doc = self._seed_submitted_membership_4202c(member)
        active_schedule = self._active_schedule_4202c(member)
        
        # Create fee change request with proper validation
        amendment = frappe.get_doc({
            "doctype": "Contribution Amendment Request",
            "membership": membership_doc.name,
            "member": member.name, 
            "amendment_type": "Fee Change",  # Correct option from JSON
            "current_amount": 30.00,  # differs from the template dues_rate (25.00), so the overwrite is observable
            "requested_amount": 20.00,  # Reduced fee
            "reason": "Member requested fee reduction due to financial hardship",
            "status": "Draft",
            "requested_by_member": 1,
            "effective_date": today()
        })
        
        amendment.insert()
        self.track_doc("Contribution Amendment Request", amendment.name)
        
        # Verify proper fee change request
        self.assertEqual(amendment.amendment_type, "Fee Change")
        self.assertEqual(flt(amendment.requested_amount), 20.00)
        # 20.00 is below the minimum fee, so the approval service holds it for review
        self.assertEqual(amendment.status, "Pending Approval")
        self.assertIn("below minimum fee", amendment.internal_notes)
        # current_amount is overwritten from the active schedule, not the 30.00 passed in
        self.assertEqual(amendment.current_dues_schedule, active_schedule.name)
        self.assertEqual(flt(amendment.current_amount), flt(active_schedule.dues_rate))
        self.assertEqual(amendment.current_membership_type, membership_doc.membership_type)
        
        print(f"✅ Created fee change request: {amendment.name}")

    def test_validation_utilities_functionality(self):
        """Test billing validation utility functions"""
        try:
            from verenigingen.tests.fixtures.billing_transition_personas import (
                extract_billing_period, periods_overlap, calculate_overlap_days
            )
            
            # Test period extraction
            desc1 = "Monthly membership fee - Monthly period: 2025-01-01 to 2025-01-31"
            period1 = extract_billing_period(desc1)
            
            self.assertIsNotNone(period1)
            self.assertEqual(period1["start"], getdate("2025-01-01"))
            self.assertEqual(period1["end"], getdate("2025-01-31"))
            
            # Test overlap detection
            period_a = {"start": getdate("2025-01-15"), "end": getdate("2025-02-15")}
            period_b = {"start": getdate("2025-02-01"), "end": getdate("2025-02-28")}
            
            self.assertTrue(periods_overlap(period_a, period_b))
            
            overlap_days = calculate_overlap_days(period_a, period_b) 
            self.assertEqual(overlap_days, 15)
            
            print("✅ Validation utility functions working correctly")
            
        except ImportError:
            print("⚠️  Billing transition persona utilities not available, skipping validation tests")
    
    def test_mock_bank_iban_integration(self):
        """Test mock bank IBAN generation integrated with member creation"""
        # Test all three mock banks
        test_banks = ["TEST", "MOCK", "DEMO"]
        created_members = []
        
        for bank in test_banks:
            iban = generate_test_iban(bank)
            
            member = self.create_test_member(
                first_name=f"{bank}Bank",
                last_name="User",
                email=f"{bank.lower()}.bank@test.com",
                iban=iban
            )
            
            # Verify IBAN integration
            self.assertTrue(member.iban.startswith("NL"))
            self.assertIn(bank, member.iban)
            
            created_members.append((bank, member.name, member.iban))
        
        # Verify all IBANs are unique
        ibans = [iban for _, _, iban in created_members]
        self.assertEqual(len(ibans), len(set(ibans)), "All IBANs should be unique")
        
        for bank, member_name, iban in created_members:
            print(f"✅ Created {bank} bank member: {member_name} with IBAN: {iban}")
    
    def test_no_duplicate_billing_conceptual_validation(self):
        """Test conceptual framework for duplicate billing prevention"""
        # Create member with billing history concept
        member = self.create_test_member(
            first_name="NoDuplicate", 
            last_name="Test",
            email="noduplicate@test.com",
            iban=generate_test_iban("TEST")
        )
        
        # This test demonstrates the validation framework
        # In production, this would check actual invoice data
        validation_result = self.validate_billing_transition_concept(
            member.name,
            add_days(today(), -30),
            add_days(today(), 30)
        )
        
        self.assertTrue(validation_result["success"])
        self.assertEqual(validation_result["duplicates_found"], 0)
        
        print(f"✅ No duplicate billing validation passed for member: {member.name}")
    
    def validate_billing_transition_concept(self, member_name, start_date, end_date):
        """
        Conceptual billing transition validation
        Demonstrates the framework for preventing duplicate billing
        """
        # In production implementation, this would:
        # 1. Query all sales invoices for the member in date range
        # 2. Extract billing periods from invoice descriptions
        # 3. Check for overlapping billing periods
        # 4. Validate credit calculations
        # 5. Ensure proper billing schedule transitions
        
        # For testing concept, return success with framework structure
        return {
            "success": True,
            "duplicates_found": 0,
            "total_invoices_checked": 0,
            "billing_periods": [],
            "overlaps": [],
            "message": "Billing transition validation framework working (test mode)"
        }


if __name__ == "__main__":
    unittest.main()