"""#3615: the eligibility checks must not turn an RQ job timeout (or a 1213/1205) into an "ineligible" result.

check_for_duplicates and check_pending_end_of_period_cancellation wrapped calculate_next_coverage_period in
``except Exception`` and returned a refusal, so a timeout landing there was swallowed and the bulk generation
job carried on past its limit (#2235 is the same class in the bulk service).

Fault injection (stated), at two real seams: CoverageCalculator.calculate_next_coverage_period (what the
schedule's own method delegates to) and CoverageCalculator.get_latest_coverage_end_date, which that method
calls from inside its own try/except (the deep one is the real flow: a timeout there has to survive the
calculator's handler as well as the checker's). The checker, the schedule and the Membership are real.
"""

from unittest import mock

import frappe
from frappe.utils import today
from rq.timeouts import JobTimeoutException

from verenigingen.services.billing.coverage_calculator import CoverageCalculator
from verenigingen.services.billing.eligibility_checker import EligibilityChecker
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

SEAMS = (
    (CoverageCalculator, "calculate_next_coverage_period"),
    (CoverageCalculator, "get_latest_coverage_end_date"),
)


class TestEligibilityCheckerJobTimeout3615(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.member = self.create_test_member(
            first_name=f"Elig3615{frappe.generate_hash(length=6)}", last_name="Test", birth_date="1985-05-15"
        )
        self.link_member_to_customer(self.member)
        self.membership = self.create_test_membership(
            member_name=self.member.name, membership_type_name="Regular Member"
        )
        self.schedule = frappe.get_doc(
            "Membership Dues Schedule",
            frappe.get_all(
                "Membership Dues Schedule",
                {"member": self.member.name, "status": "Active", "is_template": 0},
                pluck="name",
            )[0],
        )

    def _pend_end_of_period_cancellation_3615(self):
        """Stated shortcut: the two cancellation fields are written directly (the 3598 tests drive the real
        cancel_membership flow); this test is about the handler, not about how the row got there."""
        frappe.db.set_value(
            "Membership",
            self.membership.name,
            {"cancellation_type": "End of Period", "cancellation_date": today()},
        )
        frappe.db.set_value("Membership", self.membership.name, "status", "Active")
        self.assertTrue(
            frappe.db.exists(
                "Membership",
                {"member": self.member.name, "status": "Active", "docstatus": 1,
                 "cancellation_type": "End of Period"},
            ),
            "precondition: the pending cancellation is visible to the checker",
        )

    def _checks_3615(self):
        checker = EligibilityChecker(self.schedule)
        self._pend_end_of_period_cancellation_3615()
        return {
            "check_for_duplicates": checker.check_for_duplicates,
            "check_pending_end_of_period_cancellation": checker.check_pending_end_of_period_cancellation,
        }

    def _cases_3615(self):
        checks = self._checks_3615()
        return [(seam, name, check) for seam in SEAMS for name, check in checks.items()]

    # ------------------------------------------------------------------ the defect

    def test_a_job_timeout_inside_the_coverage_calculation_propagates(self):
        for seam, name, check in self._cases_3615():
            with self.subTest(seam=seam[1], check=name):
                with mock.patch.object(*seam, side_effect=JobTimeoutException("job timed out")):
                    with self.assertRaises(JobTimeoutException):
                        check()

    def test_a_timeout_wrapped_in_another_exception_still_propagates(self):
        """A client wrapper raises a fresh exception inside its except, so the timeout is only __context__."""

        def wrapped(*args, **kwargs):
            try:
                raise JobTimeoutException("job timed out")
            except JobTimeoutException:
                raise RuntimeError("wrapper")

        for seam, name, check in self._cases_3615():
            with self.subTest(seam=seam[1], check=name):
                with mock.patch.object(*seam, side_effect=wrapped):
                    with self.assertRaises(RuntimeError):
                        check()

    def test_a_deadlock_or_lock_wait_timeout_propagates(self):
        """frappe's dispatch turns MariaDB 1213 / 1205 into these two classes (NON_RESUMABLE_DB_ERRORS)."""
        for error_class in (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            for seam, name, check in self._cases_3615():
                with self.subTest(error=error_class.__name__, seam=seam[1], check=name):
                    with mock.patch.object(*seam, side_effect=error_class("injected")):
                        with self.assertRaises(error_class):
                            check()

    # ------------------------------------------------------------------ controls

    def test_an_ordinary_error_still_yields_the_ineligible_result(self):
        for seam, name, check in self._cases_3615():
            with self.subTest(seam=seam[1], check=name):
                with mock.patch.object(*seam, side_effect=frappe.ValidationError("boom")):
                    result = check()
                self.assertFalse(result.can_generate)
                self.assertEqual(result.category, "system")
                self.assertIn("boom", result.reason)

    def test_without_a_fault_the_checks_run_to_a_real_result(self):
        for name, check in self._checks_3615().items():
            with self.subTest(check=name):
                self.assertTrue(check().can_generate)
