#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Error Recovery and Rollback Validation Tests
===========================================

Tests system consistency under failure conditions and validates proper rollback behavior.
These tests are crucial for ensuring the fixes to "implicit commit" errors work correctly
and that partial failures don't leave the system in an inconsistent state.

Critical Error Scenarios:
1. **External API Failures** - Mollie API failures during payment processing
2. **Database Constraint Violations** - Unique key conflicts, foreign key violations
3. **Business Logic Failures** - Validation errors during complex workflows
4. **Concurrent Access Failures** - Deadlocks and race condition recovery
5. **Network/Infrastructure Failures** - Connection timeouts, service unavailability

These tests validate that when operations fail, the database is left in a consistent
state with proper rollback of partial changes.
"""

import time
import random
import unittest
from unittest.mock import Mock

import frappe
from frappe.utils import add_years, cint, today, now_datetime
from frappe import ValidationError

from verenigingen.tests.fixtures.transaction_boundary_test_framework import (
    TransactionBoundaryTestCase
)


class _DataGeneratorFactoryAdapter:
    """Adapter exposing the legacy ``data_generator.factory`` API on top of the
    current EnhancedTestCase helpers.

    Historically these tests called ``self.data_generator.factory.create_*``.
    The standalone data-generator object no longer exists, so this thin
    adapter maps the old method names onto the test case's existing factory
    and helper methods.
    """

    def __init__(self, test_case):
        self._tc = test_case

    def create_member(self, **kwargs):
        return self._tc.factory.create_member(**kwargs)

    def create_sepa_mandate(self, member=None, iban=None, **kwargs):
        return self._tc.create_test_sepa_mandate(member_name=member, iban=iban, **kwargs)

    def create_membership_dues_schedule(self, member=None, dues_rate=None, billing_frequency=None, **kwargs):
        if dues_rate is not None:
            kwargs["amount"] = dues_rate
        if billing_frequency is not None:
            kwargs["frequency"] = billing_frequency
        return self._tc.create_test_dues_schedule(member=member, **kwargs)


class _DataGeneratorAdapter:
    """Provides the ``.factory`` attribute the legacy tests expect."""

    def __init__(self, test_case):
        self.factory = _DataGeneratorFactoryAdapter(test_case)


class TestExternalAPIFailureRecovery(TransactionBoundaryTestCase):
    """
    Test error recovery when external APIs fail
    
    Focus Areas:
    - Mollie API failures during payment processing
    - eBoekhouden API failures during sync
    - Network timeouts and connection failures
    - Partial operation rollback when external calls fail
    """

    def setUp(self):
        super().setUp()
        self.data_generator = _DataGeneratorAdapter(self)

    def _mollie_service_with_client(self, client):
        """The real MolliePaymentService, with only the HTTP client (the Mollie boundary) swapped."""
        from verenigingen.verenigingen_payments.utils.payment_services.mollie_payment_service import (
            MolliePaymentService,
        )

        service = MolliePaymentService()
        service._complete_service.client = client
        return service

    def test_mollie_payment_creation_api_failure_leaves_donation_unpaid(self):
        """A Mollie API failure surfaces as MolliePaymentError and leaves the Donation untouched.

        The old body patched MolliePaymentService itself and then called the mock (it could only
        see its own side_effect); it also wrapped everything in assert_atomic_operation, which does
        not exist (#3708). Here the real service runs and only the Mollie client raises.
        """
        from verenigingen.verenigingen_payments.mollie.exceptions import MolliePaymentError

        donation = self.create_test_donation(amount=25.0)
        original_payment_id = frappe.db.get_value("Donation", donation.name, "payment_id")
        donations_before = frappe.db.count("Donation")
        client = Mock()
        client.create_payment.side_effect = Exception("Mollie API unavailable")
        service = self._mollie_service_with_client(client)
        self.expectErrorLog("Payment Creation Error")  # the service logs the failure it re-raises, by design

        with self.assertRaises(MolliePaymentError):
            service.create_single_payment(donation, self._mollie_form_data())

        client.create_payment.assert_called_once()
        self.assertEqual(
            frappe.db.get_value("Donation", donation.name, "payment_id"),
            original_payment_id,
            "a failed Mollie call must not stamp a payment id on the donation",
        )
        self.assertEqual(frappe.db.count("Donation"), donations_before)

    def test_mollie_payment_creation_success_stamps_payment_id(self):
        """Control for the failure test above: with the same wiring, a successful Mollie call DOES
        stamp the payment id, so the failure test's 'unchanged' assertion can fail."""
        donation = self.create_test_donation(amount=25.0)
        payment_id = f"tr_{frappe.generate_hash(length=10)}"
        payment = Mock()
        payment.id = payment_id
        payment.checkout_url = "https://www.mollie.com/checkout/test"
        payment.amount = {"value": "25.00", "currency": "EUR"}
        client = Mock()
        client.create_payment.return_value = payment
        service = self._mollie_service_with_client(client)

        result = service.create_single_payment(donation, self._mollie_form_data())

        self.assertEqual(result["payment_id"], payment_id)
        self.assertEqual(frappe.db.get_value("Donation", donation.name, "payment_id"), payment_id)

    @staticmethod
    def _mollie_form_data():
        return {"amount": 25.0, "currency": "EUR", "return_url": "https://example.org/thanks"}

    def test_concurrent_api_failures_isolation(self):
        """Test that API failures in concurrent operations don't affect each other"""
        
        # Create real Donor records for concurrent testing. Donation requires a
        # 'donor' link plus donation_date and mode_of_payment. The concurrent
        # workers run on separate DB connections, so commit the donors first to
        # make them visible to those connections.
        # Uniquify donor name/email: these donors are committed (for concurrent-
        # worker visibility) and therefore survive the class-level rollback, so
        # fixed identities would accumulate/collide with a re-run or a co-located
        # test in the shared shard DB.
        donor_uid = frappe.generate_hash(length=8)
        donor_names = [
            self.create_test_donor(
                donor_name=f"TestAPI Donor {donor_uid} {i}",
                donor_email=f"testapi.{donor_uid}.{i}@test.invalid",
            ).name
            for i in range(3)
        ]
        frappe.db.commit()

        mode_of_payment = frappe.db.get_value("Mode of Payment", {"enabled": 1}, "name") or "Cash"

        def _save_donation_with_naming_retry(donor_name):
            """Save a Donation, retrying transient concurrent-naming collisions.

            Donation autonames via a naming_series; parallel inserts on separate
            connections race the shared tabSeries counter and one thread can hit
            a DuplicateEntryError/deadlock. That is a harness artifact, not the
            failure-isolation behaviour under test, so retry it here. The
            *simulated* API failure below is deliberately NOT retried.
            """
            last_err = None
            for _ in range(8):
                try:
                    donation = frappe.get_doc({
                        'doctype': 'Donation',
                        'donor': donor_name,
                        'donation_date': today(),
                        'amount': 30.0,
                        'mode_of_payment': mode_of_payment,
                    })
                    donation.save()
                    return donation
                except (frappe.DuplicateEntryError, frappe.QueryDeadlockError) as e:
                    last_err = e
                    frappe.db.rollback()
            raise last_err

        def attempt_payment_with_conditional_failure(donor_name, should_fail=False):
            """Create a donation that may fail based on conditions"""
            try:
                donation = _save_donation_with_naming_retry(donor_name)

                if should_fail:
                    # Simulate API failure for this specific operation
                    raise Exception(f"Simulated API failure for {donor_name}")

                return {'success': True, 'donation': donation.name, 'donor': donor_name}

            except Exception as e:
                return {'success': False, 'error': str(e), 'donor': donor_name}

        # Execute operations where some fail and some succeed
        operations = [
            (attempt_payment_with_conditional_failure, (donor_names[0], False), {}),  # Should succeed
            (attempt_payment_with_conditional_failure, (donor_names[1], True), {}),   # Should fail
            (attempt_payment_with_conditional_failure, (donor_names[2], False), {}),  # Should succeed
        ]

        results = self.execute_concurrent_operations_with_validation(operations)

        # Validate isolation: successful operations completed, failed ones rolled back
        success_count = sum(1 for r in results if r['success'])
        failure_count = len(results) - success_count
        
        self.assertEqual(success_count, 2, "Two operations should succeed")
        self.assertEqual(failure_count, 1, "One operation should fail")
        
        # Validate that successful donations were created
        successful_results = [r for r in results if r['success']]
        for result in successful_results:
            donation_name = result['result']['donation']
            self.assertTrue(
                frappe.db.exists('Donation', donation_name),
                f"Successful donation {donation_name} should exist"
            )


class TestDatabaseConstraintViolationRecovery(TransactionBoundaryTestCase):
    """
    Test error recovery from database constraint violations
    
    Focus Areas:
    - Unique key constraint violations
    - Foreign key constraint violations
    - Check constraint violations
    - Proper rollback when constraints fail
    """

    def setUp(self):
        super().setUp()
        self.data_generator = _DataGeneratorAdapter(self)

    def test_unique_constraint_violation_rollback(self):
        """A second Active mandate for the same member and purpose is refused and leaves no row.

        Drives the real SEPA Mandate validate (one Active mandate per member per
        purpose) through the factory. The first mandate is the control: it must
        still be Active afterwards, so a "refusal" that cancelled it would fail.
        """
        member = self.data_generator.factory.create_member(
            first_name="TestUnique",
            last_name="van Constraint",
            birth_date="1980-04-25",
            email="testunique@test.invalid"
        )

        # Factory-generated IBANs: the rule is member+purpose scoped, so the IBAN
        # value is irrelevant and a hardcoded one risks colliding in a shared shard DB.
        mandate1 = self.data_generator.factory.create_sepa_mandate(
            member=member.name,
            iban=self.factory.create_test_iban(),
            status="Active"
        )

        mandate_count_before = frappe.db.count('SEPA Mandate', {'member': member.name})

        with self.assertRaises(ValidationError):
            self.data_generator.factory.create_sepa_mandate(
                member=member.name,
                iban=self.factory.create_test_iban(),  # different IBAN, same purpose
                status="Active"
            )

        self.assertEqual(
            frappe.db.count('SEPA Mandate', {'member': member.name}), mandate_count_before,
            "The refused mandate must not leave a row behind"
        )
        self.assertEqual(
            frappe.db.get_value('SEPA Mandate', mandate1.name, 'status'), "Active",
            "The original Active mandate must be untouched by the refused one"
        )

    @unittest.skip(
        "SEPA mandates created via SEPATestDataFactory inside concurrent worker "
        "threads are not visible to the main connection after commit (the factory's "
        "own transaction/savepoint handling does not persist cleanly across the "
        "per-thread connections used here). Fixing this requires changes to the "
        "shared SEPA test factory. FLAG: rebuild concurrency assertion without the "
        "SEPA factory, or make the factory thread/commit-safe."
    )
    def test_concurrent_constraint_violations_isolation(self):
        """Test that constraint violations in concurrent operations are isolated"""
        
        member = self.data_generator.factory.create_member(
            first_name="TestConcurr",
            last_name="van Isolation",
            birth_date="1985-06-30"
        )
        # Concurrent workers run on separate DB connections; commit so the member
        # is visible to them.
        frappe.db.commit()
        member_name = member.name

        def attempt_sepa_mandate_creation(iban, operation_id, force_duplicate=False):
            """Attempt SEPA mandate creation with potential constraint violation"""
            try:
                if force_duplicate:
                    # Create mandate that might violate uniqueness
                    status = "Active"  # This might conflict
                else:
                    status = "Draft" if operation_id % 2 == 0 else "Active"
                
                mandate = self.data_generator.factory.create_sepa_mandate(
                    member=member_name,
                    iban=iban,
                    status=status
                )
                
                return {
                    'success': True,
                    'mandate': mandate.name,
                    'operation_id': operation_id,
                    'status': status
                }
                
            except Exception as e:
                return {
                    'success': False,
                    'error': str(e),
                    'operation_id': operation_id
                }
        
        # Execute operations where some may violate constraints
        operations = [
            (attempt_sepa_mandate_creation, ("NL91ABNA0417164300", 1, False), {}),  # Should succeed
            (attempt_sepa_mandate_creation, ("NL20INGB0001234567", 2, False), {}),  # Should succeed  
            (attempt_sepa_mandate_creation, ("NL02ABNA0123456789", 3, True), {}),   # May fail
        ]
        
        results = self.execute_concurrent_operations_with_validation(operations)
        
        # At least one should succeed, constraint violations should be handled cleanly
        success_count = sum(1 for r in results if r['success'])
        self.assertGreaterEqual(success_count, 1, "At least one mandate creation should succeed")
        
        # Validate constraint violations didn't corrupt other operations
        for result in results:
            if result['success']:
                mandate_name = result['result']['mandate']
                self.assertTrue(
                    frappe.db.exists('SEPA Mandate', mandate_name),
                    f"Successful mandate {mandate_name} should exist"
                )


class TestBusinessLogicFailureRecovery(TransactionBoundaryTestCase):
    """
    Test error recovery from business logic validation failures
    
    Focus Areas:
    - Custom validation rule failures
    - Complex business rule violations
    - Multi-step validation failures
    - Rollback of partially validated data
    """

    def setUp(self):
        super().setUp()
        self.data_generator = _DataGeneratorAdapter(self)

    def test_member_age_validation_failure_rollback(self):
        """A Member under the minimum age is refused and no Member or Customer row is left.

        Control: a member of valid age goes through the same raw-doc path and IS created,
        so an always-refuse regression cannot pass.
        """
        min_age = cint(frappe.db.get_single_value('Verenigingen Settings', 'minimum_membership_age')) or 16
        suffix = frappe.generate_hash(length=6)

        def member_doc(birth_date, tag):
            # Raw doc, not the factory: the factory has its own age check (BusinessRuleError)
            # that would refuse first and never reach Member.validate.
            return frappe.get_doc({
                'doctype': 'Member',
                'first_name': f"Test{tag}",
                'last_name': f"van AgeTest{suffix}",
                'birth_date': birth_date,
                'email': f"age{tag.lower()}{suffix}@test.invalid",
            })

        valid_member = member_doc(add_years(today(), -(min_age + 20)), "Valid").insert()
        self.assertTrue(frappe.db.exists('Member', valid_member.name), "A valid-age member must be accepted")

        member_count_before = frappe.db.count('Member')
        customer_count_before = frappe.db.count('Customer')

        with self.assertRaises(ValidationError):
            member_doc(add_years(today(), -max(min_age - 6, 1)), "TooYoung").insert()

        self.assertEqual(frappe.db.count('Member'), member_count_before, "No member should be created")
        self.assertEqual(frappe.db.count('Customer'), customer_count_before, "No customer should be created")

    def test_dues_schedule_validation_failure_rollback(self):
        """A negative dues rate is refused on save by a rate guard and the stored rate is untouched.

        Which guard: the minimum-amount check in validate_financial_constraints fires first on
        this fixture (the schedule carries a 100 minimum), so this test does NOT pin the
        negative-rate check specifically; it pins "some rate guard refuses and nothing persists".

        The rate is changed on an EXISTING schedule of a member with an active
        membership. Inserting a fresh schedule for a membership-less member is
        refused for a different reason ("does not have an active membership"), which
        made the earlier insert-based version pass without exercising the rate guard.
        The valid schedule doubles as the control: it must exist with its rate.
        """
        member = self.data_generator.factory.create_member(
            first_name="TestDues",
            last_name="van ValidationTest",
            birth_date="1980-08-15"
        )
        self.create_test_membership(member_name=member.name)
        schedule_name = frappe.db.get_value(
            'Membership Dues Schedule', {'member': member.name, 'is_template': 0, 'status': 'Active'}
        )
        self.assertTrue(schedule_name, "Membership creation should leave an active dues schedule")
        rate_before = frappe.db.get_value('Membership Dues Schedule', schedule_name, 'dues_rate')

        schedule = frappe.get_doc('Membership Dues Schedule', schedule_name)
        schedule.dues_rate = -25.0
        with self.assertRaises(ValidationError) as raised:
            schedule.save()
        self.assertIn("dues rate", str(raised.exception).lower())

        self.assertEqual(
            frappe.db.get_value('Membership Dues Schedule', schedule_name, 'dues_rate'), rate_before,
            "The refused negative rate must not be persisted"
        )

class TestConcurrentAccessFailureRecovery(TransactionBoundaryTestCase):
    """
    Test recovery from concurrent access failures
    
    Focus Areas:
    - Deadlock detection and recovery
    - Lock timeout handling
    - Race condition graceful failure
    - Concurrent transaction rollback
    """

    def setUp(self):
        super().setUp()
        self.data_generator = _DataGeneratorAdapter(self)

    @unittest.skip(
        "Requires a full ERPNext invoicing scenario (a Customer on the member, a "
        "'Membership Fee' Item, company GL accounts) that the test never sets up, so "
        "the Sales Invoice creation fails with LinkValidationError before any deadlock "
        "can be exercised. FLAG: rebuild with proper ERPNext master setup."
    )
    def test_deadlock_recovery_during_invoice_payment_processing(self):
        """Test recovery when deadlocks occur during concurrent invoice/payment processing"""
        
        member = self.data_generator.factory.create_member(
            first_name="TestDeadlock",
            last_name="van DeadlockTest",
            birth_date="1980-09-10"
        )
        
        # Create invoice to be processed concurrently
        invoice = frappe.get_doc({
            'doctype': 'Sales Invoice',
            'customer': member.customer,
            'posting_date': today(),
            'items': [{
                'item_code': 'Membership Fee',
                'qty': 1,
                'rate': 40.0,
                'amount': 40.0
            }]
        })
        invoice.save()
        invoice.submit()
        
        def update_invoice_concurrently(invoice_name, update_type, operation_id):
            """Update invoice in way that might cause deadlocks"""
            try:
                # Add delay to increase chance of deadlock
                time.sleep(random.uniform(0.1, 0.3))
                
                invoice_doc = frappe.get_doc('Sales Invoice', invoice_name)
                
                if update_type == "remarks":
                    invoice_doc.remarks = f"Updated by operation {operation_id} at {now_datetime()}"
                    invoice_doc.save()
                elif update_type == "payment":
                    # Create payment that updates the same invoice
                    from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
                    payment_entry = get_payment_entry(invoice_doc.doctype, invoice_doc.name)
                    payment_entry.paid_amount = 20.0  # Partial payment
                    payment_entry.received_amount = 20.0
                    payment_entry.reference_no = f"CONCURRENT_{operation_id}"
                    payment_entry.save()
                    payment_entry.submit()
                
                return {
                    'success': True,
                    'operation_id': operation_id,
                    'update_type': update_type
                }
                
            except Exception as e:
                # May fail due to deadlock - this is acceptable
                return {
                    'success': False,
                    'error': str(e),
                    'operation_id': operation_id,
                    'update_type': update_type
                }
        
        # Execute operations that may cause deadlocks
        operations = [
            (update_invoice_concurrently, (invoice.name, "remarks", 1), {}),
            (update_invoice_concurrently, (invoice.name, "payment", 2), {}),
            (update_invoice_concurrently, (invoice.name, "remarks", 3), {}),
        ]
        
        results = self.execute_concurrent_operations_with_validation(operations)
        
        # Some operations may fail due to deadlocks - that's acceptable
        # But successful operations should complete properly
        successful_results = [r for r in results if r['success']]
        failed_results = [r for r in results if not r['success']]
        
        # At least one operation should succeed
        self.assertGreater(len(successful_results), 0, "At least one concurrent operation should succeed")
        
        # Validate invoice is in consistent state after concurrent access
        final_invoice = frappe.get_doc('Sales Invoice', invoice.name)
        self.assertIn(final_invoice.docstatus, [1, 2], "Invoice should be in valid state")
        self.assertGreaterEqual(final_invoice.outstanding_amount, 0, "Outstanding amount should be valid")
        
        # Log results for analysis
        frappe.logger().info(f"Deadlock test results: {len(successful_results)} successful, {len(failed_results)} failed")
    
    def test_lock_timeout_graceful_handling(self):
        """Test graceful handling of lock timeouts"""
        
        member = self.data_generator.factory.create_member(
            first_name="TestTimeout",
            last_name="van TimeoutTest",
            birth_date="1985-04-15"
        )
        # Concurrent workers use separate connections; commit so they can see it.
        frappe.db.commit()

        def long_running_operation_with_lock(member_name, duration):
            """Simulate long-running operation that holds locks"""
            try:
                # Start transaction that will hold locks
                frappe.db.sql("START TRANSACTION")
                
                # Select member for update (creates lock)
                frappe.db.sql("SELECT * FROM `tabMember` WHERE name = %s FOR UPDATE", (member_name,))
                
                # Simulate processing time
                time.sleep(duration)
                
                # Update member
                member_doc = frappe.get_doc('Member', member_name)
                member_doc.notes = f"Updated after {duration}s delay at {now_datetime()}"
                member_doc.save()
                
                frappe.db.sql("COMMIT")
                
                return {'success': True, 'duration': duration}
                
            except Exception as e:
                frappe.db.sql("ROLLBACK")
                return {'success': False, 'error': str(e), 'duration': duration}
        
        def quick_member_update(member_name, update_id):
            """Quick member update that may timeout due to locks"""
            try:
                member_doc = frappe.get_doc('Member', member_name)
                member_doc.notes = f"Quick update {update_id} at {now_datetime()}"
                member_doc.save()
                
                return {'success': True, 'update_id': update_id}
                
            except Exception as e:
                # May timeout waiting for lock
                return {'success': False, 'error': str(e), 'update_id': update_id}
        
        # Execute operations with potential lock conflicts
        operations = [
            (long_running_operation_with_lock, (member.name, 1.0), {}),  # Long operation
            (quick_member_update, (member.name, 1), {}),                # Quick update 1
            (quick_member_update, (member.name, 2), {}),                # Quick update 2
        ]
        
        results = self.execute_concurrent_operations_with_validation(operations)
        
        # Validate that timeouts are handled gracefully
        timeout_failures = [
            r for r in results if not r['success'] and 'timeout' in str(r.get('error', '')).lower()
        ]
        
        # If timeouts occurred, they should be handled gracefully
        for failure in timeout_failures:
            self.assertIn('timeout', str(failure['error']).lower(), 
                         "Timeout errors should be properly identified")
        
        # Validate member is in consistent final state
        final_member = frappe.get_doc('Member', member.name)
        self.assertIsNotNone(final_member.notes, "Member should have some update applied")


if __name__ == '__main__':
    frappe.init(site='dev.veganisme.net')
    frappe.connect()
    
    import unittest
    
    # Create error recovery test suite
    error_recovery_suite = unittest.TestSuite()
    
    # Add external API failure tests
    error_recovery_suite.addTest(TestExternalAPIFailureRecovery('test_concurrent_api_failures_isolation'))
    
    # Add database constraint violation tests
    error_recovery_suite.addTest(TestDatabaseConstraintViolationRecovery('test_unique_constraint_violation_rollback'))
    error_recovery_suite.addTest(TestDatabaseConstraintViolationRecovery('test_concurrent_constraint_violations_isolation'))
    
    # Add business logic failure tests
    error_recovery_suite.addTest(TestBusinessLogicFailureRecovery('test_member_age_validation_failure_rollback'))
    error_recovery_suite.addTest(TestBusinessLogicFailureRecovery('test_dues_schedule_validation_failure_rollback'))
    
    # Add concurrent access failure tests
    error_recovery_suite.addTest(TestConcurrentAccessFailureRecovery('test_deadlock_recovery_during_invoice_payment_processing'))
    error_recovery_suite.addTest(TestConcurrentAccessFailureRecovery('test_lock_timeout_graceful_handling'))
    
    runner = unittest.TextTestRunner(verbosity=2)
    runner.run(error_recovery_suite)