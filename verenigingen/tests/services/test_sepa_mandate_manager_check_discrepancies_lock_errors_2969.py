"""#2969: the discrepancy check, its auto-fix handlers and the member refresh paths must not
swallow 1213/1205 (siblings of #2869).

Each site below ended in ``except Exception`` and turned a deadlock (the server already rolled
the whole transaction back) or a lock wait timeout (unit of work half-applied) into a results
dict / warning string / ``success: False`` dict that the caller then carried on from. Both must
propagate (#2700). The lock errors are injected at the DB call underneath the handler (a real
deadlock needs a second connection); the controls pin that an ordinary error keeps each site's
existing contract.

Not covered here: ``payment_gateways.py`` donation mandate creation (blocked by open PRs).
"""

import traceback
from unittest.mock import patch

import frappe

from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.validation.iban_validator import generate_test_iban
from verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics.sepa_mandate_diagnostics import (
    bulk_fix_mandate_issues,
    fix_member_mandate_issues,
)

LOCK_ERRORS = (frappe.QueryDeadlockError, frappe.QueryTimeoutError)


class TestSEPADiscrepancyLockErrors2969(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.manager = get_sepa_mandate_manager()
        self.member = self.create_test_member(
            first_name="Lock",
            last_name="Disc",
            birth_date="1990-01-01",
            email=f"lock.disc.{frappe.generate_hash(length=8)}@example.com",
        )
        self.iban = generate_test_iban("RABO", "0123456789")
        created = self.manager.create_mandate(
            member=self.member.name,
            iban=self.iban,
            account_holder_name="Lock Disc",
            mandate_id=f"M-2969-{frappe.generate_hash(length=8)}",
        )
        self.assertTrue(created.valid, created.message)
        self.mandate_name = frappe.db.get_value("SEPA Mandate", {"member": self.member.name}, "name")
        # create_mandate leaves it Draft; the discrepancy check only looks at Active mandates
        frappe.db.set_value("SEPA Mandate", self.mandate_name, {"status": "Active", "is_active": 1})

    # -- helpers --------------------------------------------------------------------------

    def _member_data(self, **overrides):
        data = {
            "name": self.member.name,
            "full_name": "Lock Disc",
            "iban": self.iban,
            "bic": None,
            "bank_account_name": "Lock Disc",
        }
        data.update(overrides)
        return frappe._dict(data)

    def _results(self):
        return {
            "missing_mandates": [],
            "iban_mismatches": [],
            "name_mismatches": [],
            "auto_fixed": [],
            "errors": [],
        }

    def _assert_propagates(self, error, call, filename):
        """assertRaises strips the traceback, so catch by hand and check the frame."""
        try:
            call()
        except error as exc:
            frames = [f.filename for f in traceback.extract_tb(exc.__traceback__)]
            self.assertTrue(any(n.endswith(filename) for n in frames), f"{filename} not on traceback")
        else:
            self.fail(f"{error.__name__} was swallowed")

    def _get_all_raising_2969(self, doctype, error):
        real = frappe.get_all

        def get_all(dt, *args, **kwargs):
            if dt == doctype:
                raise error(f"injected in the {doctype} query")
            return real(dt, *args, **kwargs)

        # Mock justified: fault injection, calls through for everything but one doctype
        return patch("frappe.get_all", get_all)

    def _mandate_save_raising(self, error):
        real = frappe.model.document.Document.save

        def save(doc, *args, **kwargs):
            if doc.doctype == "SEPA Mandate":
                raise error("injected at the SEPA Mandate save")
            return real(doc, *args, **kwargs)

        return patch("frappe.model.document.Document.save", save)

    def _get_single_raising(self, error):
        real = frappe.get_single

        def get_single(dt, *args, **kwargs):
            if dt == "Verenigingen Settings":
                raise error("injected in the settings read")
            return real(dt, *args, **kwargs)

        return patch("frappe.get_single", get_single)

    def _make_member_a_direct_debit_member(self):
        frappe.db.set_value(
            "Member",
            self.member.name,
            {"payment_method": "SEPA Direct Debit", "iban": self.iban, "bank_account_name": "Lock Disc"},
        )

    # -- the defect -----------------------------------------------------------------------

    def test_check_discrepancies_per_member_loop_propagates(self):
        self._make_member_a_direct_debit_member()
        for error in LOCK_ERRORS:
            with self.subTest(error=error.__name__):
                with self._get_all_raising_2969("SEPA Mandate", error):
                    self._assert_propagates(
                        error, self.manager.check_discrepancies, "sepa_mandate_manager.py"
                    )

    def test_check_discrepancies_outer_handler_propagates(self):
        for error in LOCK_ERRORS:
            with self.subTest(error=error.__name__):
                with self._get_all_raising_2969("Member", error):
                    self._assert_propagates(
                        error, self.manager.check_discrepancies, "sepa_mandate_manager.py"
                    )

    def test_iban_auto_fix_handler_propagates(self):
        other_iban = generate_test_iban("INGB", "9876543210")
        for error in LOCK_ERRORS:
            with self.subTest(error=error.__name__):
                results = self._results()
                with self._mandate_save_raising(error):
                    self._assert_propagates(
                        error,
                        lambda: self.manager._check_member_mandate_discrepancies(
                            self._member_data(iban=other_iban), results
                        ),
                        "sepa_mandate_manager.py",
                    )

    def test_name_auto_fix_handler_propagates(self):
        for error in LOCK_ERRORS:
            with self.subTest(error=error.__name__):
                results = self._results()
                with self._mandate_save_raising(error):
                    self._assert_propagates(
                        error,
                        lambda: self.manager._check_member_mandate_discrepancies(
                            self._member_data(bank_account_name="lock  disc."), results
                        ),
                        "sepa_mandate_manager.py",
                    )

    def test_company_settings_check_propagates(self):
        for error in LOCK_ERRORS:
            with self.subTest(error=error.__name__), self._get_single_raising(error):
                self._assert_propagates(
                    error, self.manager._check_company_sepa_settings, "sepa_mandate_manager.py"
                )

    def test_refresh_financial_data_propagates_from_the_mandate_sync(self):
        for error in LOCK_ERRORS:
            with self.subTest(error=error.__name__), self._get_all_raising_2969("SEPA Mandate", error):
                member = frappe.get_doc("Member", self.member.name)
                self._assert_propagates(error, member.refresh_financial_data, "sepa_mandate_manager.py")

    def test_refresh_financial_data_propagates_from_the_other_steps(self):
        for error in LOCK_ERRORS:
            with self.subTest(step="load_payment_history", error=error.__name__):
                member = frappe.get_doc("Member", self.member.name)

                def boom(*args, _error=error, **kwargs):
                    raise _error("injected in the step")

                # Mock justified: fault injection at the step's DB work
                with patch.object(type(member), "load_payment_history", boom):
                    self._assert_propagates(
                        error,
                        member.refresh_financial_data,
                        "test_sepa_mandate_manager_check_discrepancies_lock_errors_2969.py",
                    )

    def test_refresh_financial_data_propagates_from_the_fee_history_service(self):
        """The history step runs MemberHistoryUpdateService.refresh_fee_change_history (#3606).

        The lock error is injected INSIDE the service (after its ``for_update`` read), not at
        the service boundary, so the service's own ``except Exception`` -> OperationResult.fail
        is on the path: a fail result there would reach the mixin as an ordinary error entry.
        The traceback must carry the service frame, which also proves the injection was reached.
        """
        for error in LOCK_ERRORS:
            with self.subTest(error=error.__name__):
                member = frappe.get_doc("Member", self.member.name)
                with self._fee_history_cleanup_raising_2969(error):
                    self._assert_propagates(
                        error, member.refresh_financial_data, "member_history_update_service.py"
                    )

    def test_ordinary_error_in_the_fee_history_service_keeps_the_refresh_contract(self):
        """Control for the above: an ordinary error still becomes an ``errors`` entry with its cause."""
        member = frappe.get_doc("Member", self.member.name)
        with self._fee_history_cleanup_raising_2969(frappe.ValidationError):
            result = member.refresh_financial_data()
        self.assertFalse(result["results"]["dues_schedule_history"])
        self.assertEqual(
            [e for e in result["results"]["errors"] if e.startswith("Dues schedule history")],
            ["Dues schedule history: Error: injected in the fee history cleanup"],
        )

    def _fee_history_cleanup_raising_2969(self, error):
        def cleanup(*args, **kwargs):
            raise error("injected in the fee history cleanup")

        # Mock justified: fault injection at the service's first DB work after its locking read
        return patch("verenigingen.utils.member_history_integrity.cleanup_member_history", cleanup)

    def test_bulk_fix_aborts_on_a_lock_error_for_the_second_member(self):
        """The whitelisted bulk endpoint must abort, not count a failure and go on.

        Raising (no partial results dict) is what lets the request roll back the first
        member's fix together with everything else; the in-process test can only show the
        abort, the rollback itself is the framework's request-level behaviour.
        """
        second = self.create_test_member(
            first_name="Lock",
            last_name="Second",
            birth_date="1990-01-01",
            email=f"lock.second.{frappe.generate_hash(length=8)}@example.com",
        )
        real = frappe.get_all
        seen = []

        def get_all(dt, *args, **kwargs):
            if dt == "SEPA Mandate" and second.name in repr((args, kwargs)):
                raise self._error("injected for the second member")
            if dt == "SEPA Mandate":
                seen.append(repr((args, kwargs)))
            return real(dt, *args, **kwargs)

        for error in LOCK_ERRORS:
            with self.subTest(error=error.__name__):
                self._error = error
                seen.clear()
                # Mock justified: fault injection, calls through for everything else
                with patch("frappe.get_all", get_all):
                    self._assert_propagates(
                        error,
                        lambda: bulk_fix_mandate_issues(member_ids=[self.member.name, second.name]),
                        "sepa_mandate_diagnostics.py",
                    )
                self.assertTrue(seen, "the first member must actually have been processed")

    def test_fix_member_mandate_issues_propagates(self):
        for error in LOCK_ERRORS:
            with self.subTest(error=error.__name__), self._get_all_raising_2969("SEPA Mandate", error):
                self._assert_propagates(
                    error, lambda: fix_member_mandate_issues(self.member.name), "sepa_mandate_manager.py"
                )

    # -- the opposite harm: everything else keeps its contract -----------------------------

    def test_ordinary_errors_keep_the_results_contract(self):
        self._make_member_a_direct_debit_member()
        with self._get_all_raising_2969("SEPA Mandate", frappe.ValidationError):
            results = self.manager.check_discrepancies()
        self.assertEqual(results["errors"][0]["action"], "member_processing_failed")
        self.assertEqual(results["errors"][0]["member"], self.member.name)

        with self._get_all_raising_2969("Member", frappe.ValidationError):
            self.assertIn("injected", self.manager.check_discrepancies()["error"])

        other_iban = generate_test_iban("INGB", "9876543210")
        results = self._results()
        with self._mandate_save_raising(frappe.ValidationError):
            self.manager._check_member_mandate_discrepancies(self._member_data(iban=other_iban), results)
            self.manager._check_member_mandate_discrepancies(
                self._member_data(bank_account_name="lock  disc."), results
            )
        self.assertEqual(
            sorted(e["action"] for e in results["errors"]), ["failed_to_deactivate", "failed_to_update_name"]
        )

        with self._get_single_raising(frappe.ValidationError):
            self.assertIn(
                "Could not check company SEPA settings", self.manager._check_company_sepa_settings()
            )

    def test_ordinary_errors_keep_the_member_refresh_and_fix_contracts(self):
        member = frappe.get_doc("Member", self.member.name)
        with self._get_all_raising_2969("SEPA Mandate", frappe.ValidationError):
            result = member.refresh_financial_data()
            fixed = fix_member_mandate_issues(self.member.name)
        self.assertFalse(result["results"]["sepa_mandates"])
        # sync_member_mandates flattens an ordinary error to a failure result; the endpoint reports
        # it as a failure (#4858) and keeps the refresh result as details
        self.assertFalse(fixed["success"])
        self.assertFalse(fixed["details"]["success"])
        self.assertIn("injected", fixed["details"]["error"])

    def test_fix_member_mandate_issues_ordinary_error_in_the_endpoint_keeps_its_dict(self):
        with patch(
            "verenigingen.verenigingen.doctype.member.member.Member.refresh_sepa_mandates_table",
            side_effect=frappe.ValidationError("injected"),
        ):
            fixed = fix_member_mandate_issues(self.member.name)
        self.assertFalse(fixed["success"])
        self.assertIn("injected", fixed["error"])
