"""No complete bank account numbers in the Error Log, and a bulk repair that says what it left (#4878).

The daily check of the mandates wrote its list, with complete IBANs, to the Error Log. Other code wrote the
number next to an error in the same way. And the repair in bulk counted members as repaired whose problem
only a person can solve.
"""

from unittest.mock import patch

import frappe

from verenigingen.e_boekhouden.utils.bank_transaction_parser import BankTransactionParser
from verenigingen.e_boekhouden.utils.party_resolver import EBoekhoudenPartyResolver
from verenigingen.e_boekhouden.utils.payment_processing.payment_entry_handler import PaymentEntryHandler
from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager
from verenigingen.tests.e_boekhouden.test_party_relation_outage_4435 import _http_stub_4435, _Resp4435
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

    def test_a_bsn_that_is_not_a_number(self):
        donor = frappe.new_doc("Donor")
        text = self._logged(
            "BSN eleven-proof validation failed", lambda: donor.validate_bsn_eleven_proof("12345678X")
        )
        self.assertNotIn("12345678", text)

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
