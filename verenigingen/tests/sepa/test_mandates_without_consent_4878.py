"""No complete bank account numbers in the Error Log, and a bulk repair that says what it left (#4878).

The daily check of the mandates wrote its list, with complete IBANs, to the Error Log. Other code wrote the
number next to an error in the same way, or the text of a bank transaction, which starts with the number
and the name of the account holder. And the repair in bulk counted members as repaired whose problem
only a person can solve.
"""

from unittest.mock import patch

import frappe
import requests

from verenigingen.e_boekhouden.utils.bank_transaction_parser import BankTransactionParser
from verenigingen.e_boekhouden.utils.data_integrity import safe_log_mutation_error
from verenigingen.e_boekhouden.utils.eboekhouden_improved_item_naming import get_or_create_item_improved
from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
    _create_import_log_entry,
    _process_mutation_with_coordinator,
)
from verenigingen.e_boekhouden.utils.party_resolver import EBoekhoudenPartyResolver
from verenigingen.e_boekhouden.utils.payment_processing.payment_entry_handler import PaymentEntryHandler
from verenigingen.e_boekhouden.utils.processors.stock_processor import StockProcessor
from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager
from verenigingen.services.payment.validation_service import get_payment_validation_service
from verenigingen.tests.e_boekhouden.test_party_relation_outage_4435 import _http_stub_4435, _Resp4435
from verenigingen.tests.e_boekhouden.test_rest_orchestration_dispatch import (
    ITERATOR_TARGET,
    _FakeCoordinator,
    _RaisingIterator,
)
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.sepa.test_mandate_checks_say_the_truth_4858 import (
    DUES_IBAN,
    OTHER_IBAN,
    _MandateChecks4858,
)
from verenigingen.verenigingen_payments.mollie.services.dues_payment_processor import DuesPaymentProcessor
from verenigingen.verenigingen_payments.page.sepa_mandate_diagnostics.sepa_mandate_diagnostics import (
    bulk_fix_mandate_issues,
    get_mandate_issues,
)
from verenigingen.verenigingen_payments.utils import mt940_import
from verenigingen.verenigingen_payments.utils.mandate_candidates import log_ambiguous_mandate_refusal

BROKEN_IBAN = "NL91ABNA0417164301"  # DUES_IBAN with a wrong last digit
SPACED_IBAN = "NL91 ABNA 0417 1643 00"
HOLDER = "Testpersoon"
BANK_TEXT = f"{DUES_IBAN} ABNANL2A J. {HOLDER} contributie"


class _ErrorLog4878:
    def _logged(self, title, call):
        """The text of the one Error Log row that ``call`` adds under ``title``, without spaces."""
        self.expectErrorLog(title)
        filters = {"method": ["like", f"%{title}%"]}
        before = set(frappe.get_all("Error Log", filters=filters, pluck="name"))
        call()
        rows = frappe.get_all("Error Log", filters=filters, fields=["name", "method", "error"])
        (row,) = [row for row in rows if row.name not in before]
        return f"{row.method}\n{row.error}".replace(" ", "")

    def _assert_masked(self, text, *numbers):
        for number in numbers:
            self.assertNotIn(number, text)
            self.assertIn(f"*{number[-4:]}", text)


class TestTheDailyCheckLogsNoIban4878(_ErrorLog4878, _MandateChecks4858):
    TITLE = "SEPA Mandate Discrepancies"

    def setUp(self):
        super().setUp()
        self.manager = get_sepa_mandate_manager()

    def _results(self, *members):
        results = {
            key: []
            for key in ("missing_mandates", "iban_mismatches", "name_mismatches", "auto_fixed", "errors")
        }
        for member in members:
            self.manager._check_member_mandate_discrepancies(member, results)
        return {"total_checked": len(members), **results}

    def _list(self, results):
        return self._logged(self.TITLE, lambda: self.manager._create_discrepancy_log(results))

    def test_a_member_without_a_mandate(self):
        member = self._payer()
        results = self._results(member)
        self.assertEqual(results["missing_mandates"][0]["iban"].replace(" ", ""), DUES_IBAN, "fixture")
        text = self._list(results)
        self.assertIn(member.name, text)
        self._assert_masked(text, DUES_IBAN)

    def test_a_mandate_for_another_account(self):
        member = self._payer()
        mandate = self._mandate(member)
        frappe.db.set_value("Member", member.name, "iban", BROKEN_IBAN)
        member.reload()
        found = {}
        row = self._logged(
            "SEPA discrepancy: invalid member IBAN", lambda: found.update(self._results(member))
        )
        for text in (row, self._list(found)):
            self.assertIn(member.name, text)
            self.assertIn(mandate.mandate_id, text)
            self._assert_masked(text, BROKEN_IBAN)
        self.assertIn("*4300", self._list(found))

    def test_an_error_that_names_the_iban(self):
        results = self._results()
        results["errors"].append(
            {"member": "MEM-4878", "error": f"IBAN {DUES_IBAN} is refused", "action": "failed_to_deactivate"}
        )
        text = self._list(results)
        self.assertIn("MEM-4878", text)
        self.assertIn("isrefused", text)
        self._assert_masked(text, DUES_IBAN)

    def test_an_error_that_names_the_iban_in_groups_and_the_mandate(self):
        results = self._results()
        mandate = "SEPA-20251225-0001"
        results["errors"].append(
            {"member": "MEM-4878", "error": f"{mandate}: {SPACED_IBAN} is refused", "action": "failed"}
        )
        text = self._list(results)
        self.assertIn(mandate, text)
        self.assertIn("isrefused", text)
        self._assert_masked(text, DUES_IBAN)


class TestTheTextOfABankTransactionIsNotLogged4878(_ErrorLog4878, EnhancedTestCase):
    MUTATION = {
        "id": 48780001,
        "type": 3,
        "date": "2026-01-15",
        "relationId": "77",
        "amount": 12.5,
        "description": BANK_TEXT,
        "rows": [{"ledgerId": 13, "amount": 12.5, "description": f"{SPACED_IBAN} {HOLDER}"}],
    }

    def _assert_no_bank_text(self, text, number="48780001"):
        self.assertIn(number, text)
        for part in (DUES_IBAN, "ABNANL2A", HOLDER, "contributie"):
            self.assertNotIn(part, text)

    def test_a_payment_that_fails(self):
        handler = PaymentEntryHandler(company=None, cost_center="none")
        error = ValueError(f"no account for {SPACED_IBAN}")
        with patch.object(EBoekhoudenPartyResolver, "resolve_customer", side_effect=error):
            text = self._logged(
                "E-Boekhouden Payment Import", lambda: handler.process_payment_mutation(self.MUTATION)
            )
        self.assertIn("noaccountfor", text)
        self._assert_no_bank_text(text)

    def test_the_shared_function_for_errors(self):
        text = self._logged(
            "Shared 4878",
            lambda: safe_log_mutation_error(
                "Shared 4878", self.MUTATION, ValueError(f"refused: {SPACED_IBAN}"), f"Row of {DUES_IBAN}"
            ),
        )
        self.assertIn("refused:", text)
        self.assertIn("Rowof", text)
        self._assert_no_bank_text(text)

    def test_a_mutation_that_the_new_processors_do_not_take(self):
        stock = StockProcessor(company=None, cost_center="none")
        self.assertIsNone(stock.process({"id": 48780001, "description": BANK_TEXT, "rows": []}))
        self.assertIn("48780001", "".join(stock.debug_info), "fixture")
        coordinator = _FakeCoordinator(returns=None, debug_info=[*stock.debug_info, f"from {SPACED_IBAN}"])
        with patch(ITERATOR_TARGET, new=_RaisingIterator()):
            text = self._logged(
                "New Processor Returned None",
                lambda: _process_mutation_with_coordinator(
                    {**self.MUTATION, "type": 99}, 48780001, 99, coordinator, None, "none", []
                ),
            )
        self.assertIn("Processingstockmutation", text)
        self._assert_no_bank_text(text)

    def test_a_transaction_of_zero(self):
        text = self._logged(
            "eBoekhouden Zero-Amount Import", lambda: _create_import_log_entry(self.MUTATION, None, [])
        )
        self.assertIn("Row1:Amount€12.5,Ledger13", text)
        self._assert_no_bank_text(text)

    def test_an_item_without_an_account_code(self):
        no_network = patch("requests.sessions.Session.request", side_effect=requests.ConnectionError("stub"))
        no_network.start()
        self.addCleanup(no_network.stop)
        text = self._logged(
            "Missing Account Code",
            lambda: get_or_create_item_improved(None, "NoCompany4878", "Sales", BANK_TEXT),
        )
        self._assert_no_bank_text(text, "NoCompany4878")


class TestOtherErrorsLogNoCompleteNumber4878(_ErrorLog4878, EnhancedTestCase):
    def _fails(self, function, *args):
        def call():
            with self.assertRaises(Exception):
                function(*args)

        return call

    def test_a_bank_account_that_cannot_be_made(self):
        nobody = f"NoSuchCustomer-{frappe.generate_hash(length=8)}"
        dues = DuesPaymentProcessor.__new__(DuesPaymentProcessor)
        for title, call in {
            "MT940 Bank Account Creation Failed": self._fails(
                mt940_import._ensure_bank_account_link, OTHER_IBAN, nobody, "Customer"
            ),
            "Bank Account Creation Failed": self._fails(
                dues._ensure_customer_bank_account, nobody, OTHER_IBAN, "Holder"
            ),
        }.items():
            with self.subTest(title):
                text = self._logged(title, call)
                self.assertIn(nobody, text)
                self._assert_masked(text, OTHER_IBAN)

    def test_a_bank_statement_line_without_a_party(self):
        with patch.object(BankTransactionParser, "find_or_create_party", side_effect=ValueError("boom")):
            text = self._logged(
                "MT940 Party Matching Failed",
                self._fails(mt940_import.find_party_by_iban_or_name, OTHER_IBAN, "Nobody 4878", True),
            )
        self.assertIn("Nobody4878", text)
        self._assert_masked(text, OTHER_IBAN)

    def test_two_mandates_for_one_purpose(self):
        rows = [
            frappe._dict(mandate_id="M-4878-A", iban=DUES_IBAN),
            frappe._dict(mandate_id="M-4878-B", iban=OTHER_IBAN),
        ]
        text = self._logged(
            "Two mandates 4878",
            lambda: log_ambiguous_mandate_refusal("MEM-4878", rows, "memberships", "Two mandates 4878"),
        )
        for row in rows:
            self.assertIn(row.mandate_id, text)
        self._assert_masked(text, DUES_IBAN, OTHER_IBAN)
        self.assertNotIn("NL91", text)  # the check digits are not needed to tell two accounts apart

    def test_a_bsn_that_is_not_a_number(self):
        donor = frappe.new_doc("Donor")
        text = self._logged(
            "BSN eleven-proof validation failed", lambda: donor.validate_bsn_eleven_proof("12345678X")
        )
        self.assertNotIn("12345678", text)

    def test_an_rsin_that_is_not_a_number(self):
        donor = frappe.new_doc("Donor")
        text = self._logged(
            "RSIN eleven-proof validation failed", lambda: donor.validate_rsin_eleven_proof("12345678X")
        )
        self.assertNotIn("12345678", text)

    def test_the_log_file_of_the_bank_details_check(self):
        service = get_payment_validation_service()
        validator = "verenigingen.utils.validation.iban_validator"
        for function, call in {
            "format_iban": lambda: service.validate_iban_with_context(DUES_IBAN),
            "derive_bic_from_iban": lambda: service.validate_bank_details(DUES_IBAN),
        }.items():
            with (
                self.subTest(function),
                patch(f"{validator}.{function}", side_effect=ValueError("boom")),
                patch.object(service, "logger") as logger,
            ):
                call()
                (text,) = logger.warning.call_args.args
                self.assertIn("boom", text)
                self._assert_masked(text, DUES_IBAN)

    def test_a_payment_from_e_boekhouden(self):
        mutation = {
            "id": 4878,
            "type": 3,
            "relationId": "77",
            "iban": DUES_IBAN,
            "rows": [{"bankAccount": OTHER_IBAN}],
        }
        handler = PaymentEntryHandler(company=None, cost_center="none")
        with patch.object(EBoekhoudenPartyResolver, "resolve_customer", side_effect=ValueError("boom")):
            text = self._logged(
                "E-Boekhouden Payment Import", lambda: handler.process_payment_mutation(mutation)
            )
        self.assertIn("4878", text)
        self.assertNotIn(DUES_IBAN, text)
        self.assertNotIn(OTHER_IBAN, text)
        self.assertEqual(mutation["iban"], DUES_IBAN)

    def test_a_relation_from_e_boekhouden_without_a_name(self):
        relation = {"id": 77, "iban": DUES_IBAN}
        for stub in _http_stub_4435(lambda *args, **kwargs: _Resp4435(200, relation)):
            stub.start()
            self.addCleanup(stub.stop)
        resolver, found = EBoekhoudenPartyResolver(), []
        text = self._logged(
            "E-Boekhouden Empty Relation", lambda: found.append(resolver.fetch_relation_details("77", []))
        )
        self.assertIn("77", text)
        self.assertNotIn(DUES_IBAN, text)
        self.assertEqual(found, [{"id": 77, "iban": DUES_IBAN}])


class TestBulkFixSaysWhatIsLeft4878(_MandateChecks4858):
    NO_MANDATE = "SEPA Payment Method Without Mandate"
    MISMATCH = "Mandate/Member Data Mismatch"

    def _unlinked(self, **mandate):
        """A member with one problem that Fix can repair: the mandate is not in the member's list."""
        member = self._payer()
        self._mandate(member, **mandate)
        frappe.db.delete("Member SEPA Mandate Link", {"parent": member.name})
        return member

    def _counts(self, result):
        return result["total"], result["success"], result["failed"]

    def _left(self, result):
        return {row["member"]: row["issues"] for row in result["by_hand"]}

    def test_a_member_without_a_mandate_is_not_repaired(self):
        member = self._payer()
        result = bulk_fix_mandate_issues(member_ids=[member.name])
        self.assertEqual(self._counts(result), (1, 0, 0))
        self.assertEqual(
            result["by_hand"],
            [{"member": member.name, "member_name": member.full_name, "issues": [self.NO_MANDATE]}],
        )

    def test_a_mandate_for_another_account_is_not_repaired(self):
        member = self._payer()
        self._mandate(member, iban=OTHER_IBAN)
        result = bulk_fix_mandate_issues(member_ids=[member.name])
        self.assertEqual(self._counts(result), (1, 0, 0))
        self.assertEqual(self._left(result), {member.name: [self.MISMATCH]})

    def test_a_repaired_member_counts_as_repaired(self):
        member = self._unlinked()
        result = bulk_fix_mandate_issues(member_ids=[member.name])
        self.assertEqual(self._counts(result), (1, 1, 0))
        self.assertEqual(result["by_hand"], [])
        self.assertFalse(self._listed(member, "missing_child_table_entries"))

    def test_a_healthy_member_is_not_counted_as_repaired(self):
        healthy, broken = self._payer(), self._unlinked()
        self._mandate(healthy)
        result = bulk_fix_mandate_issues(member_ids=[healthy.name, broken.name])
        self.assertEqual(self._counts(result), (2, 1, 0))
        self.assertEqual(result["by_hand"], [])

    def test_the_members_as_text(self):
        member = self._unlinked()
        result = bulk_fix_mandate_issues(member_ids=frappe.as_json([member.name]))
        self.assertEqual(self._counts(result), (1, 1, 0))

    def test_members_that_are_no_list_are_refused(self):
        member = self._unlinked()
        for value in (member.name, '{"a": 1}', "5", "[5]"):
            with self.subTest(value), self.assertRaisesRegex(frappe.ValidationError, "member_ids"):
                bulk_fix_mandate_issues(member_ids=value)
        self.assertTrue(self._listed(member, "missing_child_table_entries"))

    def test_an_empty_list_repairs_nobody(self):
        member = self._unlinked()
        for value in ([], "[]"):
            self.assertEqual(self._counts(bulk_fix_mandate_issues(member_ids=value)), (0, 0, 0))
        self.assertTrue(self._listed(member, "missing_child_table_entries"))

    def test_a_member_with_both_kinds_is_repaired_and_still_listed(self):
        member = self._unlinked(iban=OTHER_IBAN)
        result = bulk_fix_mandate_issues(member_ids=[member.name])
        self.assertEqual(self._counts(result), (1, 1, 0))
        self.assertEqual(self._left(result), {member.name: [self.MISMATCH]})

    def test_the_call_without_members_reports_the_same(self):
        waiting, repaired = self._payer(), self._unlinked()
        everything = bulk_fix_mandate_issues()
        self.assertIn(waiting.name, self._left(everything))
        self.assertNotIn(repaired.name, self._left(everything))
        self.assertFalse(self._listed(repaired, "missing_child_table_entries"))

        by_hand_only = bulk_fix_mandate_issues(issue_type="sepa_selected_no_mandate")
        self.assertIn(waiting.name, self._left(by_hand_only))
        self.assertEqual(by_hand_only["success"], 0)

    def test_one_kind_of_problem_reports_only_its_own_members(self):
        waiting, repaired = self._payer(), self._unlinked()
        result = bulk_fix_mandate_issues(issue_type="missing_child_table_entries")
        self.assertGreaterEqual(result["success"], 1)
        self.assertFalse(self._listed(repaired, "missing_child_table_entries"))
        self.assertNotIn(waiting.name, self._left(result))

    def test_a_member_with_two_lines_counts_once(self):
        member = self._payer()
        for values in ({}, {"used_for_memberships": 0, "used_for_donations": 1}):
            self._mandate(member, account_holder_name="Somebody Else", **values)
        frappe.db.set_value("Member SEPA Mandate Link", {"parent": member.name}, "status", "Draft")
        lines = get_mandate_issues()["issues"]["outdated_child_table_data"]["members"]
        members = len({line["member_id"] for line in lines})
        self.assertGreater(len(lines), members, "fixture")
        result = bulk_fix_mandate_issues(issue_type="outdated_child_table_data")
        self.assertEqual(result["total"], members)
        self.assertEqual([row["member"] for row in result["by_hand"]].count(member.name), 1)
        self.assertEqual(self._left(result)[member.name], [self.MISMATCH])

    def test_no_iban_is_in_the_result(self):
        member = self._payer()
        self._mandate(member, iban=OTHER_IBAN)
        text = frappe.as_json(bulk_fix_mandate_issues(member_ids=[member.name])).replace(" ", "")
        self.assertNotIn(DUES_IBAN, text)
        self.assertNotIn(OTHER_IBAN, text)
