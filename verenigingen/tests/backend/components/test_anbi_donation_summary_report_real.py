"""
Real Integration Tests for ANBI Donation Summary Report
======================================================

Phase 5.1 Database Mock Elimination: Dutch Tax Compliance Report Testing
Replaces frappe.db.sql and frappe.db.get_single_value mocks with real database operations.

Key Improvements:
- Eliminates frappe.db.sql mocks - uses real Donation and Donor data
- Eliminates frappe.db.get_single_value mocks - uses actual Verenigingen Settings  
- Tests real Dutch tax compliance logic (BSN/RSIN fields)
- Validates authentic ANBI consent and reporting requirements
- Tests actual SQL query execution against real database schema

This approach catches real tax compliance issues, database schema problems, and 
Dutch regulatory compliance bugs that mocked tests completely miss.
"""

import frappe
from frappe.utils import add_days, today, flt, getdate

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen.report.donation_summary.donation_summary import (
    execute,
    get_data,
    get_columns,
    get_conditions,
)


class TestANBIDonationSummaryReportReal(EnhancedTestCase):
    """Real integration tests for ANBI Donation Summary report without SQL mocks"""

    def setUp(self):
        """Set up real test data using Enhanced Test Factory"""
        super().setUp()
        
        # Enable ANBI functionality in real settings (replaces get_single_value mock)
        if not frappe.db.get_single_value("Verenigingen Settings", "enable_anbi_functionality"):
            settings = frappe.get_single("Verenigingen Settings")
            settings.enable_anbi_functionality = 1
            # Clear any invalid chapter references from previous test runs
            settings.national_board_chapter = None
            settings.save()
        
        # Create test donors with real Dutch tax compliance data  
        from verenigingen.tests.fixtures.dutch_validation_helpers import get_test_bsn_numbers, generate_valid_rsin
        
        valid_bsns = get_test_bsn_numbers()
        
        self.individual_donor = self.create_test_donor(
            donor_name="Jan Test Donateur",
            donor_type="Individual", 
            bsn_citizen_service_number=valid_bsns[0],  # Valid BSN that passes eleven-proof
            anbi_consent=1  # Consent given for tax reporting
        )
        
        self.organization_donor = self.create_test_donor(
            donor_name="Test Organisatie BV",
            donor_type="Organization",
            rsin_organization_tax_number=generate_valid_rsin(),  # Valid RSIN that passes validation
            anbi_consent=1
        )
        
        self.no_consent_donor = self.create_test_donor(
            donor_name="Privacy Donateur",
            donor_type="Individual",
            bsn_citizen_service_number=valid_bsns[1],  # Different valid BSN
            anbi_consent=0  # No consent - should affect reporting
        )
        
        # Create real donations with different scenarios
        self.create_donation_scenarios()

    def create_donation_scenarios(self):
        """Create realistic donation test scenarios with real database operations"""
        
        # Individual donor - multiple small donations (reportable aggregate)
        self.individual_donation_1 = self.create_test_donation(
            donor=self.individual_donor.name,
            amount=250.0,
            donation_date=add_days(today(), -60),
            paid=1,
            belastingdienst_reportable=1,
            anbi_agreement_number="ANBI-2024-001"
        )
        
        self.individual_donation_2 = self.create_test_donation(
            donor=self.individual_donor.name,
            amount=300.0,
            donation_date=add_days(today(), -30),
            paid=1,
            belastingdienst_reportable=1,
            anbi_agreement_number="ANBI-2024-001"
        )
        
        # Organization donor - large donation
        self.organization_donation = self.create_test_donation(
            donor=self.organization_donor.name,
            amount=1500.0,
            donation_date=add_days(today(), -45),
            paid=1,
            belastingdienst_reportable=1,
            anbi_agreement_number="ANBI-2024-002"
        )
        
        # No consent donor - should appear but flagged appropriately
        self.no_consent_donation = self.create_test_donation(
            donor=self.no_consent_donor.name,
            amount=100.0,
            donation_date=add_days(today(), -20),
            paid=1,
            belastingdienst_reportable=1
        )

    def test_anbi_report_execution_real_database(self):
        """Test complete ANBI report execution with real database (no SQL mocks)"""

        # Execute report with real database operations
        # Real database execution - no mocking of frappe.db.sql
        filters = {
            "from_date": add_days(today(), -90),
            "to_date": today()
        }
        
        columns, data = execute(filters)
        
        # Verify report structure from real execution
        self.assertIsInstance(columns, list)
        self.assertGreater(len(columns), 0)
        self.assertIsInstance(data, list)
        
        # Verify column structure contains Dutch tax compliance fields
        column_names = [col["fieldname"] for col in columns]
        self.assertIn("tax_id", column_names)  # BSN/RSIN field
        self.assertIn("consent_given", column_names)  # ANBI consent
        self.assertIn("reportable", column_names)  # Tax reportable flag
        
        # Data should contain our test donors from real database
        donor_names = [row.get("donor_name") for row in data]
        self.assertIn("Jan Test Donateur", donor_names)
        self.assertIn("Test Organisatie BV", donor_names)

    def test_anbi_sql_query_real_execution(self):
        """Test get_data SQL query with real database execution (eliminates SQL mocks)"""

        # Execute data query with real database operations
        # Real query execution - no database mocking
        filters = {
            "from_date": add_days(today(), -90),
            "to_date": today()
        }
        
        data = get_data(filters)
        
        # Verify real SQL execution returns valid data structure
        self.assertIsInstance(data, list)
        self.assertGreater(len(data), 0)
        
        # Find our test donors in real results
        individual_result = next((row for row in data if row["donor"] == self.individual_donor.name), None)
        organization_result = next((row for row in data if row["donor"] == self.organization_donor.name), None)
        
        # Verify individual donor aggregation (real database calculations)
        self.assertIsNotNone(individual_result)
        self.assertEqual(individual_result["donor_type"], "Individual")
        self.assertEqual(flt(individual_result["total_donations"]), 550.0)  # 250 + 300
        self.assertEqual(individual_result["donation_count"], 2)
        self.assertEqual(individual_result["consent_given"], 1)
        
        # Verify organization donor data (real database queries)
        self.assertIsNotNone(organization_result)
        self.assertEqual(organization_result["donor_type"], "Organization") 
        self.assertEqual(flt(organization_result["total_donations"]), 1500.0)
        self.assertEqual(organization_result["donation_count"], 1)

    def test_dutch_tax_id_field_logic_real(self):
        """Test Dutch BSN/RSIN field logic with real database operations"""
        
        # Test that SQL query correctly selects BSN for individuals, RSIN for organizations
        # This validates the actual database schema and field references
        filters = {"from_date": add_days(today(), -90), "to_date": today()}
        data = get_data(filters)
        
        # Find results and verify tax ID field selection
        individual_result = next((row for row in data if row["donor"] == self.individual_donor.name), None)
        organization_result = next((row for row in data if row["donor"] == self.organization_donor.name), None)
        
        # Individual should show BSN (real database field)
        self.assertIsNotNone(individual_result)
        # Report returns 'tax_id' not 'tax_id_value' - see donation_summary.py line 137
        bsn_value = individual_result.get("tax_id")
        self.assertIsNotNone(bsn_value, "BSN should be present in report data")

        # Organization should show RSIN (real database field)
        self.assertIsNotNone(organization_result)
        # Report returns 'tax_id' not 'tax_id_value' - see donation_summary.py line 137
        rsin_value = organization_result.get("tax_id")
        self.assertIsNotNone(rsin_value, "RSIN should be present in report data")

    def test_anbi_consent_filtering_real_database(self):
        """Test ANBI consent logic with real database state"""
        
        # Execute query to get all donors including no-consent donor
        filters = {"from_date": add_days(today(), -90), "to_date": today()}
        data = get_data(filters)
        
        # Verify consent field comes from real database
        no_consent_result = next((row for row in data if row["donor"] == self.no_consent_donor.name), None)
        
        # The report has no consent filter unless consent_status is passed, so the
        # donor without consent must be listed, flagged consent_given == 0.
        self.assertIsNotNone(no_consent_result, "donor without ANBI consent must still be listed")
        self.assertEqual(no_consent_result["consent_given"], 0)
        
        # Verify donors with consent are present
        individual_result = next((row for row in data if row["donor"] == self.individual_donor.name), None)
        self.assertIsNotNone(individual_result)
        self.assertEqual(individual_result["consent_given"], 1)

    def test_anbi_settings_integration_real(self):
        """Test ANBI settings integration with real database configuration"""
        
        # Test that ANBI functionality check works with real settings
        # Real settings query - no mocking of frappe.db.get_single_value
        anbi_enabled = frappe.db.get_single_value("Verenigingen Settings", "enable_anbi_functionality")
        self.assertTrue(anbi_enabled)
        
        # Execute report - should work when ANBI is enabled
        columns, data = execute({"from_date": today(), "to_date": today()})
        self.assertIsInstance(columns, list)
        self.assertIsInstance(data, list)
        
        # Test disabling ANBI functionality temporarily
        settings = frappe.get_single("Verenigingen Settings")
        original_setting = settings.enable_anbi_functionality
        settings.enable_anbi_functionality = 0
        settings.save()
        
        try:
            # Should return empty results when ANBI disabled
            columns, data = execute({"from_date": today(), "to_date": today()})
            self.assertEqual(len(data), 0)
            
        finally:
            # Restore original setting
            settings.enable_anbi_functionality = original_setting
            settings.save()

    def test_donation_aggregation_real_sql(self):
        """Test donation aggregation logic with real SQL execution"""
        
        # Create additional donation for aggregation testing
        additional_donation = self.create_test_donation(
            donor=self.individual_donor.name,
            amount=150.0,
            donation_date=add_days(today(), -10),
            paid=1,
            belastingdienst_reportable=1
        )
        
        # Execute real SQL aggregation
        filters = {"from_date": add_days(today(), -90), "to_date": today()}
        data = get_data(filters)
        
        # Find individual donor result
        individual_result = next((row for row in data if row["donor"] == self.individual_donor.name), None)
        self.assertIsNotNone(individual_result)
        
        # Verify real SQL aggregation calculations  
        self.assertEqual(flt(individual_result["total_donations"]), 700.0)  # 250 + 300 + 150
        self.assertEqual(individual_result["donation_count"], 3)
        
        # Verify date range calculations (MIN/MAX from real SQL)
        self.assertIsNotNone(individual_result["first_donation"])
        self.assertIsNotNone(individual_result["last_donation"])

    def test_report_filtering_real_database_operations(self):
        """Test report filtering with real database queries"""
        
        # Test date range filtering with real SQL WHERE clauses
        recent_only_filters = {
            "from_date": add_days(today(), -25),
            "to_date": today()
        }
        
        recent_data = get_data(recent_only_filters)
        
        # Should exclude donations older than 25 days (real date filtering)
        # Only no_consent_donation and individual_donation_2 should be included
        total_results = len(recent_data)
        self.assertGreaterEqual(total_results, 1)  # At least some recent donations
        
        # Verify date filtering worked with real database operations
        for row in recent_data:
            if row["donor"] == self.individual_donor.name:
                # Should only include more recent donation, not the 60-day old one
                self.assertLess(flt(row["total_donations"]), 550.0)  # Less than full total

    def test_tax_id_field_processing_real_dutch_validation(self):
        """Test BSN/RSIN tax ID processing with real Dutch validation"""
        
        # This replaces mocked tax_id_value processing with real database field queries
        filters = {"from_date": add_days(today(), -90), "to_date": today()}
        data = get_data(filters)
        
        # Find our test donors in real results
        individual_result = next((row for row in data if row["donor"] == self.individual_donor.name), None)
        organization_result = next((row for row in data if row["donor"] == self.organization_donor.name), None)
        
        self.assertIsNotNone(individual_result, "individual donor missing from report")
        self.assertIsNotNone(organization_result, "organization donor missing from report")

        # Individual should show BSN from real database field, as 9 plain digits
        # (the report decrypts, so the ***ENCRYPTED*** fallback means decryption failed).
        tax_id = individual_result.get("tax_id")
        self.assertEqual(len(str(tax_id)), 9, f"BSN not a 9-digit value: {tax_id!r}")
        self.assertTrue(str(tax_id).isdigit(), f"BSN not numeric: {tax_id!r}")

        # Organization should show RSIN from real database field
        tax_id = organization_result.get("tax_id")
        self.assertEqual(len(str(tax_id)), 9, f"RSIN not a 9-digit value: {tax_id!r}")
        self.assertTrue(str(tax_id).isdigit(), f"RSIN not numeric: {tax_id!r}")

    def test_agreement_type_determination_real_database(self):
        """Test agreement type determination with real database operations"""

        # Create a periodic donation agreement for testing
        # Real document operations - no mocking of frappe.get_doc
        pda = frappe.get_doc({
            "doctype": "Periodic Donation Agreement",
            "donor": self.individual_donor.name,
            "anbi_eligible": 1,
            "agreement_number": "PDA-TEST-2024-001",
            "status": "Active",
            "start_date": add_days(today(), -30),
            "amount": 25.0,
            "frequency": "Monthly",
            "annual_amount": 300.0,  # Required field: 25.0 * 12 months
            "payment_method": "Bank Transfer",  # unset defaults to SEPA, which now needs a mandate (#814)
        })
        pda.insert()

        # Donations are submitted by the factory and the agreement link cannot be edited
        # afterwards (UpdateAfterSubmitError), so link it when creating a donation.
        self.create_test_donation(
            donor=self.individual_donor.name,
            amount=50.0,
            donation_date=add_days(today(), -10),
            paid=1,
            periodic_donation_agreement=pda.name,
        )

        # Execute report with real agreement data
        filters = {"from_date": add_days(today(), -90), "to_date": today()}
        data = get_data(filters)

        # Find individual donor result
        individual_result = next((row for row in data if row["donor"] == self.individual_donor.name), None)
        self.assertIsNotNone(individual_result, "individual donor missing from report")

        # Should show ANBI periodic agreement type from real database
        self.assertEqual(individual_result.get("agreement_type"), "ANBI Periodic Agreement (5+ years)")
        # Should show real agreement number
        self.assertEqual(individual_result.get("agreement_number"), "PDA-TEST-2024-001")

    def test_reportable_threshold_logic_real_settings(self):
        """Test reportable threshold logic with real settings"""
        
        # Test with real ANBI settings (replaces @patch("frappe.db.get_single_value"))
        
        # Get current threshold from real settings
        current_threshold = frappe.db.get_single_value("Verenigingen Settings", "anbi_minimum_reportable_amount") or 500
        
        # Create donations above and below threshold
        below_threshold_donation = self.create_test_donation(
            donor=self.no_consent_donor.name,
            amount=current_threshold - 150,  # with setUp's 100 the donor's aggregate stays below threshold
            donation_date=add_days(today(), -15),
            paid=1,
            belastingdienst_reportable=0  # Not marked as reportable
        )
        
        above_threshold_donation = self.create_test_donation(
            donor=self.organization_donor.name,
            amount=current_threshold + 100,  # Above threshold
            donation_date=add_days(today(), -25),
            paid=1,
            belastingdienst_reportable=1  # Should be reportable
        )
        
        # Execute report with real threshold logic
        filters = {"from_date": add_days(today(), -90), "to_date": today()}
        data = get_data(filters)
        
        # Find results for threshold testing
        below_result = next((row for row in data if row["donor"] == self.no_consent_donor.name), None)
        above_result = next((row for row in data if row["donor"] == self.organization_donor.name), None)
        
        # Verify threshold logic works with real settings. The totals are derived from
        # the fixture, so the branch under test is reached (a guard on the total would
        # skip it silently if the fixture drifted).
        self.assertIsNotNone(below_result, "below-threshold donor missing from report")
        self.assertIsNotNone(above_result, "above-threshold donor missing from report")
        self.assertEqual(flt(below_result["total_donations"]), 100.0 + current_threshold - 150)
        self.assertLess(flt(below_result["total_donations"]), current_threshold)
        self.assertFalse(below_result["reportable"], "aggregate below threshold must not be reportable")

        self.assertEqual(flt(above_result["total_donations"]), 1500.0 + current_threshold + 100)
        self.assertGreater(flt(above_result["total_donations"]), current_threshold)
        self.assertTrue(above_result["reportable"], "aggregate above threshold must be reportable")

    def test_consent_status_filtering_real_database(self):
        """Test consent status filtering with real database operations"""
        
        # Test filtering by consent status using real database queries
        # This replaces mocked consent filtering with actual SQL WHERE clauses
        
        # Test "consent given" filter
        consent_given_filters = {
            "from_date": add_days(today(), -90),
            "to_date": today(),
            "consent_status": "Given"
        }
        
        # This will execute real SQL with consent filtering
        consent_data = get_data(consent_given_filters)
        
        # All results should have consent = 1
        for row in consent_data:
            if "consent_given" in row:
                self.assertTrue(row["consent_given"], 
                              f"Donor {row['donor_name']} should have consent given")
        
        # Test "consent not given" filter
        no_consent_filters = {
            "from_date": add_days(today(), -90), 
            "to_date": today(),
            "consent_status": "Not Given"
        }
        
        no_consent_data = get_data(no_consent_filters)
        
        # All results should have consent = 0 or NULL
        for row in no_consent_data:
            if "consent_given" in row:
                self.assertFalse(row["consent_given"],
                               f"Donor {row['donor_name']} should not have consent given")

    def test_sql_field_name_regression_real_execution(self):
        """Test that corrected field names work with real SQL execution"""
        
        # This is a critical regression test to ensure the field name fixes work
        # in real database execution (not just mocked SQL)
        
        # Execute the report - this runs real SQL with corrected field names. No
        # try/except: an OperationalError (1054 unknown column) must fail the test.
        filters = {"from_date": add_days(today(), -90), "to_date": today()}
        columns, data = execute(filters)

        self.assertIsInstance(columns, list)
        self.assertIsInstance(data, list)
        # Our fixture donors are in range, so the row loop below is not vacuous
        self.assertGreaterEqual(len(data), 3, "fixture donors missing from report")

        # Verify the corrected fields are accessible in real results
        for row in data:
            tax_id = row["tax_id"]  # From bsn_citizen_service_number/rsin_organization_tax_number
            consent = row["consent_given"]  # From anbi_consent
            self.assertIsInstance(tax_id, (str, int))
            # anbi_consent is a Check column; a donor without it set reads as None
            self.assertIn(consent, (0, 1, True, False, None))

    def test_dutch_encryption_handling_real_database(self):
        """Test Dutch tax ID encryption handling with real database state"""
        
        # Test that the system handles both encrypted and unencrypted tax IDs
        # from real database storage
        
        filters = {"from_date": add_days(today(), -90), "to_date": today()}
        data = get_data(filters)

        # Check how real database handles tax ID encryption: both our donors carry a
        # tax id, so each must come back as 9 plain digits (not the ***ENCRYPTED*** fallback).
        for donor in (self.individual_donor, self.organization_donor):
            row = next((r for r in data if r["donor"] == donor.name), None)
            self.assertIsNotNone(row, f"{donor.name} missing from report")
            tax_id = str(row["tax_id"])
            self.assertEqual(len(tax_id), 9, f"{row['donor_type']} tax id not 9 chars: {tax_id!r}")
            self.assertTrue(tax_id.isdigit(), f"{row['donor_type']} tax id not numeric: {tax_id!r}")

    def test_date_range_filtering_real_sql_execution(self):
        """Test date range filtering with real SQL execution"""
        
        # Test narrow date range that should exclude some donations
        narrow_filters = {
            "from_date": add_days(today(), -35),  # Excludes 60-day old donation
            "to_date": add_days(today(), -25)     # Excludes 20-day old donation
        }
        
        narrow_data = get_data(narrow_filters)
        
        # Should only include donations within the narrow date range
        # This tests real SQL date filtering (not mocked date logic)
        from_date = getdate(narrow_filters["from_date"])
        to_date = getdate(narrow_filters["to_date"])
        for row in narrow_data:
            self.assertGreaterEqual(getdate(row["first_donation"]), from_date)
            self.assertLessEqual(getdate(row["last_donation"]), to_date)

        # Of our fixture only individual_donation_2 (-30 days) falls in the window
        by_donor = {row["donor"]: row for row in narrow_data}
        self.assertIn(self.individual_donor.name, by_donor, "in-window donation missing from report")
        self.assertEqual(flt(by_donor[self.individual_donor.name]["total_donations"]), 300.0)
        self.assertEqual(by_donor[self.individual_donor.name]["donation_count"], 1)
        self.assertNotIn(self.organization_donor.name, by_donor)  # -45 days
        self.assertNotIn(self.no_consent_donor.name, by_donor)  # -20 days

    def test_donation_count_aggregation_real_sql(self):
        """Test donation count aggregation with real SQL GROUP BY operations"""
        
        # Create additional donation for same donor to test aggregation
        additional_donation = self.create_test_donation(
            donor=self.individual_donor.name,
            amount=75.0,
            donation_date=add_days(today(), -5),
            paid=1,
            belastingdienst_reportable=1
        )
        
        # Execute report with real SQL aggregation
        filters = {"from_date": add_days(today(), -90), "to_date": today()}
        data = get_data(filters)
        
        # Find individual donor result
        individual_result = next((row for row in data if row["donor"] == self.individual_donor.name), None)
        
        self.assertIsNotNone(individual_result, "individual donor missing from report")

        # Should aggregate all donations for the donor (real SQL COUNT): original 2 + additional 1
        self.assertEqual(individual_result["donation_count"], 3)
        # Should sum all amounts (250 + 300 + 75)
        self.assertEqual(flt(individual_result["total_donations"]), 625.0)

        # Verify date range calculations from real SQL MIN/MAX
        self.assertEqual(getdate(individual_result["first_donation"]), getdate(add_days(today(), -60)))
        self.assertEqual(getdate(individual_result["last_donation"]), getdate(add_days(today(), -5)))
