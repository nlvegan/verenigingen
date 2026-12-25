"""No complete bank account numbers in the Error Log, and a bulk repair that says what it left (#4878).

The daily check of the mandates wrote its list, with complete IBANs, to the Error Log. Other code wrote the
number next to an error in the same way, or the text of a bank transaction, which starts with the number
and the name of the account holder. And the repair in bulk counted members as repaired whose problem
only a person can solve.
"""

from unittest.mock import patch

import frappe
import requests

from verenigingen.e_boekhouden.doctype.e_boekhouden_migration.e_boekhouden_migration import (
    import_single_mutation,
)
from verenigingen.e_boekhouden.utils.bank_transaction_parser import BankTransactionParser
from verenigingen.e_boekhouden.utils.consolidated.invoice_line_utils import (
    create_invoice_line_for_tegenrekening,
)
from verenigingen.e_boekhouden.utils.data_integrity import safe_log_mutation_error
from verenigingen.e_boekhouden.utils.eboekhouden_improved_item_naming import get_or_create_item_improved
from verenigingen.e_boekhouden.utils.eboekhouden_rest_full_migration import (
    _categorize_batch_errors,
    _create_import_log_entry,
    _log_batch_summary,
    _process_mutation_with_coordinator,
    _run_parallel_credit_note_validation,
)
from verenigingen.e_boekhouden.utils.invoice_helpers import create_single_line_fallback, process_line_items
from verenigingen.e_boekhouden.utils.party_extractor import EBoekhoudenPartyExtractor
from verenigingen.e_boekhouden.utils.party_resolver import EBoekhoudenPartyResolver
from verenigingen.e_boekhouden.utils.payment_processing.payment_entry_handler import PaymentEntryHandler
from verenigingen.e_boekhouden.utils.processors.stock_processor import StockProcessor
from verenigingen.e_boekhouden.utils.processors.transaction_coordinator import TransactionCoordinator
from verenigingen.services.payment.sepa_mandate_manager import get_sepa_mandate_manager
from verenigingen.services.payment.validation_service import get_payment_validation_service
from verenigingen.tests.e_boekhouden.test_party_relation_outage_4435 import _http_stub_4435, _Resp4435
from verenigingen.tests.e_boekhouden import test_payment_entry_handler_lock_errors_3195 as lock_errors_3195
from verenigingen.tests.e_boekhouden import test_payment_processor_lock_errors_3061 as lock_errors_3061
from verenigingen.tests.e_boekhouden.test_payment_processor_sweep import _PayProcBase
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
ROW_TEXT = f"{SPACED_IBAN} {HOLDER}"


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
        "rows": [{"ledgerId": 13, "amount": 12.5, "description": ROW_TEXT}],
    }

    def _assert_no_bank_text(self, text, number="48780001"):
        self.assertIn(number, text)
        for part in (DUES_IBAN, "ABNANL2A", HOLDER, "contributie"):
            self.assertNotIn(part, text)

    def test_a_payment_that_fails(self):
        handler = PaymentEntryHandler(company=None, cost_center="none")
        error = ValueError(f"no account for {SPACED_IBAN} in {BANK_TEXT}")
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
                "Shared 4878", self.MUTATION, ValueError(f"refused: {BANK_TEXT}"), f"Row of {ROW_TEXT}"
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

    def test_a_classifier_that_fails_on_the_text(self):
        with patch(
            "verenigingen.e_boekhouden.utils.invoice_classifier.get_invoice_classifier",
            side_effect=ValueError(f"cannot classify {BANK_TEXT}"),
        ):
            text = self._logged(
                "New Classifier Failed",
                lambda: _run_parallel_credit_note_validation(48780001, self.MUTATION, False, 12.5, []),
            )
        self.assertIn("cannotclassify", text)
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
            lambda: get_or_create_item_improved(
                None, "NoCompany4878", "Sales", BANK_TEXT, mutation_id=48780001
            ),
        )
        self.assertIn("NoCompany4878", text)
        self._assert_no_bank_text(text)

    def test_every_road_to_an_item_gives_the_number_of_the_mutation(self):
        given = []

        def stop(*args, mutation_id=None, **kwargs):
            given.append(mutation_id)
            raise ValueError("stop")

        invoice = frappe.new_doc("Sales Invoice")
        invoice.update({"company": "NoCompany4878", "eboekhouden_mutation_nr": "48780001"})
        line = {"tegenrekening_code": "8000", "amount": 1, "description": "x", "transaction_type": "sales"}
        module = "verenigingen.e_boekhouden.utils"
        # Mock justified: only the hand-over of the number is under test
        with (
            patch(f"{module}.eboekhouden_improved_item_naming.get_or_create_item_improved", stop),
            patch(f"{module}.invoice_helpers.resolve_ledger_code", return_value="8000"),
            patch(f"{module}.consolidated.ledger_utils.get_ledger_code_from_id", return_value="8000"),
            patch.object(frappe.db, "get_single_value", return_value="NoCompany4878"),
        ):
            for call in (
                lambda: process_line_items(invoice, [{"ledgerId": 1, "amount": 1}], "sales", None, []),
                lambda: create_single_line_fallback(invoice, self.MUTATION, None, []),
                lambda: create_invoice_line_for_tegenrekening(**line, mutation_id="48780001"),
            ):
                with self.assertRaisesRegex(ValueError, "stop"):
                    call()
        self.assertEqual([str(number) for number in given], ["48780001"] * 3)

    def test_an_error_of_a_processor_that_repeats_the_text(self):
        description = f"{BANK_TEXT}\nvan O'{HOLDER} \"thuis\""
        coordinator = TransactionCoordinator(None, "none")
        coordinator.processors = [_FailingProcessor4878(None, "none")]
        mutation = {**self.MUTATION, "description": description, "Omschrijving": description}
        text = self._logged(
            "eBoekhouden Processing Error",
            lambda: self.assertIsNone(coordinator.process_mutation(mutation)),
        )
        self.assertIn("refused:", text)
        self.assertNotIn("thuis", text)
        self._assert_no_bank_text(text)

    def test_the_detailed_errors_of_a_batch(self):
        failing = _RaisingIterator()
        failing.TAG = f"Could not find Customer: {BANK_TEXT}"
        with patch(ITERATOR_TARGET, new=failing):
            result = _process_mutation_with_coordinator(self.MUTATION, 48780001, 3, None, None, "none", [])
        self.assertEqual(result["action"], "error")
        errors = [result["error_msg"]]
        text = self._logged(
            "Detailed Errors",
            lambda: _log_batch_summary(
                [], "Payments", 0, 1, 0, errors, 0, 0, _categorize_batch_errors(errors)
            ),
        )
        self.assertIn("CouldnotfindCustomer", text)
        self._assert_no_bank_text(text)


class _FailingProcessor4878(StockProcessor):
    def can_process(self, mutation):
        return True

    def process(self, mutation):
        raise ValueError(f"refused: {mutation['description']}")


class TestTheImportOfOneMutation4878(_ErrorLog4878, _PayProcBase):
    MUTATION = TestTheTextOfABankTransactionIsNotLogged4878.MUTATION
    _assert_no_bank_text = TestTheTextOfABankTransactionIsNotLogged4878._assert_no_bank_text
    _amount_3061 = staticmethod(lambda mutation_id: 12.5)
    _draft_je = lock_errors_3061.TestPaymentProcessorLockErrors3061._draft_je_3061

    def test_both_errors_that_repeat_the_text(self):
        migration = frappe.new_doc("E-Boekhouden Migration")
        migration.migration_name = "Import 4878"
        migration.company = self.company
        migration.insert()
        fetched = {"success": True, "status_code": 200, "data": frappe.as_json(self.MUTATION)}
        legacy = _RaisingIterator()
        legacy.TAG = f"old: {BANK_TEXT} and {SPACED_IBAN}"

        def call():
            # Mock justified: the API and the iterator are the network boundary
            with (
                patch("verenigingen.e_boekhouden.utils.eboekhouden_api.EBoekhoudenAPI") as api,
                patch.object(TransactionCoordinator, "__init__", side_effect=ValueError(f"new: {BANK_TEXT}")),
                patch(ITERATOR_TARGET, new=legacy),
            ):
                api.return_value.make_request.return_value = fetched
                self.assertFalse(import_single_mutation(migration.name, "48780001", False)["success"])

        first = []
        second = self._logged(
            "Import Error - Mutation", lambda: first.append(self._logged("New Processor Failed", call))
        )
        for text, start in ((first[0], "new:"), (second, "old:")):
            self.assertIn(start, text)
            self._assert_no_bank_text(text)

    def test_a_party_that_cannot_be_found(self):
        mutation = {**self.MUTATION, "id": 48780002, "type": 5}
        entry = self._draft_je(48780002)
        name = f"J. {HOLDER}"
        with patch.object(
            BankTransactionParser,
            "_match_party_by_name_exactly",
            side_effect=ValueError(f"no {name} in {BANK_TEXT}"),
        ):
            text = self._logged(
                "Party Resolution Error",
                lambda: self._processor()._create_bank_transaction_for_journal_entry(
                    mutation, entry, self.bank, self.bank_account, {"party_name": name, "party_type": "Customer"}
                ),
            )
        self.assertIn("Failedtoresolve", text)
        self._assert_no_bank_text(text, "48780002")


class TestTheStepsOfAPaymentNameNobody4878(_ErrorLog4878, _PayProcBase):
    """The debug lines of the payment processor go to the Error Log, so they do not hold the bank text."""

    PROCESSOR = "verenigingen.e_boekhouden.utils.processors.payment_processor"
    NAME = f"J. {HOLDER} contributie januari"  # what the import reads from the description
    TEXT = f"{DUES_IBAN} ABNANL2A {NAME}"
    _amount_3061 = staticmethod(lambda mutation_id: 12.5)
    _draft_je = lock_errors_3061.TestPaymentProcessorLockErrors3061._draft_je_3061

    def setUp(self):
        super().setUp()
        self._auto_create(0)

    def _auto_create(self, value):
        frappe.db.set_single_value(
            "E-Boekhouden Settings", "auto_create_parties_from_bank_transactions", value
        )

    def _assert_no_bank_text(self, text, number=None):
        self.assertIn(str(number or ""), text)
        for part in (DUES_IBAN, "ABNANL2A", HOLDER, "contributie", "januari"):
            self.assertNotIn(part.lower(), text.lower())

    def _mutation(self, number, mutation_type=5, description=TEXT):
        return self._money_mutation(mutation_type, 12.5, 48780, number, description)

    def _ledgers(self, row_account):
        """Mock justified: the look-up of a ledger asks e-Boekhouden."""

        def account(ledger_id, *args, **kwargs):
            return row_account if ledger_id == 48780 else self.bank

        return patch(f"{self.PROCESSOR}.get_erpnext_account_from_ledger_id", account)

    def _party(self, doctype, name, new_id=None):
        field = f"{doctype.lower()}_name"
        party = frappe.get_doc({"doctype": doctype, field: name}).insert()
        if not new_id:
            return party.name
        frappe.rename_doc(doctype, party.name, new_id)
        frappe.db.set_value(doctype, new_id, field, name)  # ERPNext makes the new ID the name as well
        return new_id

    def _steps(self, number, mutation_type=5, name=NAME, **party_info):
        """The debug lines of making the Bank Transaction of a payment."""
        party_type = "Customer" if mutation_type == 5 else "Supplier"
        mutation = self._mutation(number, mutation_type)
        info = {
            "party_type": party_type,
            "party_name": name,
            "relation_id": None,
            "original_description": self.TEXT,
            "cleaned_description": self.TEXT,
            "extraction_method": "description_pattern",
            **party_info,
        }
        entry = self._draft_je(number)
        entry.submit()
        processor = self._processor()
        self.made = processor._create_bank_transaction_for_journal_entry(
            mutation, entry, self.bank, self.bank_account, info
        )
        return "\n".join(processor.debug_info)

    def _existing(self, number, **values):
        bank_transaction = frappe.get_doc(
            {
                "doctype": "Bank Transaction",
                "date": "2026-01-15",
                "bank_account": self.bank_account,
                "company": self.company,
                "deposit": 12.5,
                "currency": "EUR",
                "reference_number": f"EB-{number}",
                "description": self.TEXT,
                "status": "Unreconciled",
                **values,
            }
        )
        return bank_transaction.insert().name

    def test_a_party_whose_id_is_a_name(self):
        old_name = self._party("Customer", "Former 4878")
        frappe.db.set_value("Customer", old_name, {"customer_name": "Other", "name": self.NAME})
        capitals = self._party("Customer", self.NAME, f"{self.NAME.upper()} - 1")
        for number, values in (
            (48780018, {"party_type": "Customer", "party": self.NAME}),  # the customer has a new name now
            (48780019, {"party_type": "Customer", "party": capitals}),
            (48780020, {"party_type": None, "party": self.NAME}),
        ):
            with self.subTest(number):
                frappe.db.set_value("Bank Transaction", self._existing(number), values)
                text = self._steps(number)
                self.assertIn(f"(see mutation {number})", text)
                self._assert_no_bank_text(text, number)

    def test_a_party_on_the_bank_row(self):
        for number, mutation_type in ((48780032, 5), (48780033, 6)):
            processor = self._processor()
            self.expectErrorLog("Money Transfer Journal Entry Error")
            # Mock justified: a bank account of the type Receivable is refused before this step
            with (
                self.subTest(mutation_type),
                self._ledgers("NoAccount4878 - X"),
                patch.object(
                    EBoekhoudenPartyExtractor,
                    "resolve_party_for_journal_entry",
                    return_value=("Customer", self.NAME),
                ),
                self.assertRaises(frappe.LinkValidationError),
            ):
                processor._process_money_transfer(self._mutation(number, mutation_type))
            text = "\n".join(processor.debug_info)
            self.assertIn(f"(see mutation {number}) to bank account entry", text)
            self._assert_no_bank_text(text, number)

    def test_a_description_that_cannot_be_read(self):
        processor = self._processor()
        self.expectErrorLog("Party Extraction Error")
        error = ValueError(f"unreadable: {self.TEXT}")
        with (
            self._ledgers(self.income),
            patch.object(EBoekhoudenPartyExtractor, "extract_party_from_mutation", side_effect=error),
            self.assertRaises(ValueError),
        ):
            processor._process_money_transfer(self._mutation(48780034))
        text = "\n".join(processor.debug_info)
        self.assertIn("unreadable:", text)
        self._assert_no_bank_text(text, 48780034)

    def test_an_import_that_fails_on_an_unknown_account(self):
        migration = frappe.new_doc("E-Boekhouden Migration")
        migration.migration_name = "Steps 4878"
        migration.company = self.company
        migration.insert()
        legacy = _RaisingIterator()
        for number, mutation_type, party_type in ((48780011, 5, "Customer"), (48780012, 6, "Supplier")):
            data = frappe.as_json(self._mutation(number, mutation_type))

            def call():
                # Mock justified: the API and the iterator are the network boundary
                with (
                    patch("verenigingen.e_boekhouden.utils.eboekhouden_api.EBoekhoudenAPI") as api,
                    self._ledgers("NoAccount4878 - X"),
                    patch(ITERATOR_TARGET, new=legacy),
                ):
                    api.return_value.make_request.return_value = {
                        "success": True,
                        "status_code": 200,
                        "data": data,
                    }
                    result = import_single_mutation(migration.name, str(number), False)
                    self.assertFalse(result["success"])

            with self.subTest(party_type):
                rows = []
                rows.append(
                    self._logged(
                        "Import Error - Mutation",
                        lambda: rows.append(
                            self._logged(
                                "eBoekhouden Processing Error",
                                lambda: rows.append(self._logged("Money Transfer Journal Entry Error", call)),
                            )
                        ),
                    )
                )
                self.assertEqual(len(rows), 3)
                for text in rows:
                    self.assertIn("NoAccount4878", text)
                    self._assert_no_bank_text(text, number)
                for text in rows[1:]:
                    self.assertIn("FailedtocreateJournalEntry", text)
                    self.assertIn(f"{party_type}viadescription_pattern", text)
                    self.assertIn(f"[{len(self.NAME)}characters,notlogged]", text)

    def test_costs_of_the_bank(self):
        processor = self._processor()
        mutation = self._mutation(48780013, 6, f"Rente credit {self.TEXT}")
        with self._ledgers("NoAccount4878 - X"), self.assertRaises(frappe.LinkValidationError):
            self.expectErrorLog("Money Transfer Journal Entry Error")
            processor._process_money_transfer(mutation)
        text = "\n".join(processor.debug_info)
        self.assertIn("Bank internal transaction detected", text)
        self._assert_no_bank_text(text, 48780013)

    def test_an_account_that_needs_a_party(self):
        account = self._make_account("Debtors 4878", "Receivable", "Asset")
        self._party("Customer", self.NAME, "CUST-4878-14")
        self._party("Customer", self.NAME, "CUST-4878-15")
        mutation = self._mutation(48780014)
        processor = self._processor()
        self.expectErrorLog("Money Transfer Journal Entry Error", "mbiguous")
        with self._ledgers(account), self.assertRaisesRegex(ValueError, "requires a Customer party") as raised:
            processor._process_money_transfer(mutation)
        self._assert_no_bank_text(str(raised.exception), 48780014)

    def test_a_party_on_a_row_of_the_entry(self):
        for number, mutation_type, doctype, kind, root in (
            (48780015, 5, "Customer", "Receivable", "Asset"),
            (48780016, 6, "Supplier", "Payable", "Liability"),
        ):
            with self.subTest(doctype):
                account = self._make_account(f"{kind} 4878", kind, root)
                self.assertIn(HOLDER, self._party(doctype, self.NAME), "fixture: the ID is the name")
                processor = self._processor()
                with self._ledgers(account):
                    entry = processor._process_money_transfer(self._mutation(number, mutation_type))
                self.assertEqual(entry.accounts[1].party, self.NAME)
                text = "\n".join(processor.debug_info)
                self.assertIn(f"Assigned {doctype}", text)
                self._assert_no_bank_text(text, number)

    def test_an_entry_that_is_refused_because_of_its_party(self):
        party = self._party("Customer", self.NAME.upper())
        frappe.db.set_value("Customer", party, "disabled", 1)
        account = self._make_account("Receivable 4878", "Receivable", "Asset")
        processor = self._processor()

        def call():
            with self._ledgers(account), self.assertRaisesRegex(Exception, "disabled"):
                processor._process_money_transfer(self._mutation(48780017))

        for text in (self._logged("Money Transfer Journal Entry Error", call), "".join(processor.debug_info)):
            self.assertIn("disabled", text)
            self._assert_no_bank_text(text, 48780017)

    def test_a_party_that_is_found_by_its_name(self):
        for number, new_id, shown in (
            (48780021, None, "Customer (see mutation 48780021)"),
            (48780022, "CUST-4878-22", "Customer (see mutation 48780022)"),
            (48780023, f"{self.NAME} - 1", "Customer (see mutation 48780023)"),
        ):
            for auto_create, step in ((0, "Resolved party via name"), (1, "Matched existing Customer")):
                with self.subTest(new_id=new_id, auto_create=auto_create):
                    frappe.db.savepoint("party_4878")
                    self._auto_create(auto_create)
                    party = self._party("Customer", self.NAME, new_id)
                    text = self._steps(number)
                    self.assertEqual(frappe.db.get_value("Bank Transaction", self.made, "party"), party)
                    self.assertIn(step, text)
                    self.assertEqual(text.count(shown), 2, text)  # the match, and the Bank Transaction
                    self._assert_no_bank_text(text)
                    frappe.db.rollback(save_point="party_4878")

    def test_a_party_that_is_made(self):
        self._auto_create(1)
        text = self._steps(48780024, 6)
        self.assertTrue(frappe.db.exists("Supplier", {"supplier_name": self.NAME}))
        self.assertIn("Created new Supplier", text)
        self._assert_no_bank_text(text)

    def test_a_party_that_is_not_there(self):
        text = self._steps(48780025)
        self.assertIn("not found in Customer", text)
        self.assertIn("Party: None", text)
        self._assert_no_bank_text(text)

    def test_a_name_of_two_parties(self):
        self._party("Customer", self.NAME, "CUST-4878-26")
        self._party("Customer", self.NAME, "CUST-4878-27")
        self.expectErrorLog(".*")
        text = self._steps(48780026)
        self.assertIn("matches several parties: Bank Transaction created without party", text)
        self._assert_no_bank_text(text)

    def test_a_party_of_a_relation(self):
        party = self._party("Customer", self.NAME)
        frappe.db.set_value("Customer", party, "eboekhouden_relation_code", "4878028")
        text = self._steps(48780028, relation_id="4878028")
        self.assertIn("Resolved party via relation_id 4878028", text)
        self._assert_no_bank_text(text)

    def test_a_relation_that_gives_an_error(self):
        error = ValueError(f"no relation for {self.NAME} in {self.TEXT}")
        with patch.object(EBoekhoudenPartyResolver, "resolve_customer", side_effect=error):
            self._auto_create(1)
            text = self._steps(48780029, relation_id="4878029")
        self.assertIn("Relation ID lookup error: no relation for", text)
        self._assert_no_bank_text(text)

    def test_a_name_that_gives_an_error(self):
        self.expectErrorLog("Party Resolution Error")
        error = ValueError(f"cannot match {self.NAME}")
        with patch.object(BankTransactionParser, "_match_party_by_name_exactly", side_effect=error):
            text = self._steps(48780030)
        self.assertIn("Failed to resolve/create party", text)
        self.assertIn("cannot match", text)
        self._assert_no_bank_text(text)

    def test_a_bank_transaction_that_cannot_be_made(self):
        self._party("Customer", self.NAME.upper())
        steps = []
        error = ValueError(f"refused: {self.NAME.upper()}, {self.NAME}, {self.TEXT}")
        with patch(
            "verenigingen.verenigingen_payments.services.bank_transaction_creator.get_bank_transaction_creator"
        ) as creator:
            creator.return_value.create_from_dict.side_effect = error
            row = self._logged(
                "E-Boekhouden Journal Entry Bank Transaction Creation",
                lambda: steps.append(self._steps(48780031)),
            )
        self.assertIn("ERROR creating Bank Transaction: refused", steps[0])
        self.assertIn("48780031", row)
        for text in (row, steps[0]):
            self.assertIn("refused:", text)
            self._assert_no_bank_text(text)

    def test_a_bank_transaction_that_was_there(self):
        for number, auto_create, new_id, step in (
            (48780041, 0, None, "Matched party by name"),
            (48780042, 1, None, "Matched existing Customer"),
            (48780043, 0, "CUST-4878-43", "Customer (see mutation 48780043)"),
        ):
            with self.subTest(number):
                frappe.db.savepoint("party_4878")
                self._auto_create(auto_create)
                party = self._party("Customer", self.NAME, new_id)
                existing = self._existing(number)
                text = self._steps(number)
                self.assertEqual(self.made, existing)
                self.assertEqual(frappe.db.get_value("Bank Transaction", existing, "party"), party)
                self.assertIn(step, text)
                self.assertIn(f"Updated Bank Transaction {existing}", text)
                self._assert_no_bank_text(text)
                frappe.db.rollback(save_point="party_4878")

    def test_a_bank_transaction_that_gets_a_new_party(self):
        self._auto_create(1)
        self._existing(48780044)
        text = self._steps(48780044)
        self.assertIn("Created new Customer", text)
        self._assert_no_bank_text(text)

    def test_a_party_with_a_former_name_and_a_number_as_id(self):
        party = self._party("Customer", self.NAME, f"{self.NAME} - 1")
        frappe.db.set_value("Customer", party, "customer_name", "Other")
        self._existing(48780048, party_type="Customer", party=party)
        text = self._steps(48780048)
        self.assertIn("Party: Customer (see mutation 48780048)", text)
        self._assert_no_bank_text(text, 48780048)

    def test_a_bank_transaction_that_cannot_be_linked_to_the_entry(self):
        error = ValueError(f"refused: {self.TEXT}")
        for number, there_already in ((48780049, True), (48780050, False)):
            with self.subTest(there_already=there_already):
                if there_already:
                    self._existing(number)
                steps = []
                self.expectErrorLog("E-Boekhouden Journal Entry Bank Transaction Creation")
                with patch(f"{self.PROCESSOR}.record_pool_outcome", side_effect=error):
                    row = self._logged(
                        "E-Boekhouden Bank Transaction JE Linking", lambda n=number: steps.append(self._steps(n))
                    )
                for text in (row, steps[0]):
                    self.assertIn("refused:", text)
                    self._assert_no_bank_text(text, number)

    def test_a_bank_transaction_whose_party_is_gone(self):
        existing = self._existing(48780055)
        frappe.db.set_value("Bank Transaction", existing, {"party_type": "Customer", "party": self.NAME.upper()})
        steps = []
        self.expectErrorLog("E-Boekhouden Journal Entry Bank Transaction Creation")
        row = self._logged(
            "E-Boekhouden Bank Transaction JE Linking", lambda: steps.append(self._steps(48780055))
        )
        for text in (row, steps[0]):
            self.assertIn("Could not find" if text is steps[0] else "Couldnotfind", text)
            self._assert_no_bank_text(text, 48780055)

    def test_a_bank_transaction_with_a_party_that_cannot_be_replaced(self):
        party = self._party("Customer", self.NAME.upper())
        self._existing(48780056, party_type="Customer", party=party)
        processor = self._processor()
        processor.overwrite_existing = True
        error = ValueError(f"refused: {party}, {self.NAME}")
        with (
            patch.object(self, "_processor", return_value=processor),
            patch(f"{self.PROCESSOR}.frappe.delete_doc", side_effect=error),
        ):
            text = self._steps(48780056)
        self.assertIn("Error deleting Bank Transaction", text)
        self._assert_no_bank_text(text)

    def test_a_bank_transaction_that_cannot_be_linked_to_a_payment(self):
        processor = self._processor()
        mutation = self._mutation(48780051)
        bank_transaction = self._existing(48780051)

        def call():
            with self.assertRaises(frappe.DoesNotExistError):
                processor._link_bank_transaction_to_payment(bank_transaction, self.TEXT, mutation)

        row = self._logged("E-Boekhouden Bank Transaction Linking", call)
        for text in (row, "".join(processor.debug_info).replace(" ", "")):
            self.assertIn("PaymentEntry[", text)  # "Payment Entry [.. characters, not logged] not found"
            self._assert_no_bank_text(text, 48780051)

    def test_a_payment_of_an_invoice_whose_bank_transaction_fails(self):
        handler = PaymentEntryHandler(self.company)
        mutation = self._mutation(48780054, 3)
        payment = frappe._dict(
            payment_type="Receive", paid_amount=12.5, received_amount=12.5, posting_date="2026-01-15"
        )
        error = ValueError(f"refused: {self.TEXT}")
        # Mock justified: fault injection; both helpers only fail on data that another check refuses first
        with patch(
            "verenigingen.verenigingen_payments.services.bank_transaction_creator."
            "BankTransactionCreator.create_from_dict",
            side_effect=error,
        ):
            made = self._logged(
                "E-Boekhouden Bank Transaction Creation",
                lambda: handler._create_bank_transaction_for_payment(mutation, payment, self.bank_account),
            )
        bank_transaction = self._existing(48780054)
        entry = lock_errors_3195.TestPaymentEntryHandlerLockErrors3195._draft_payment_entry_3195(self, 48780054)

        def link():
            with self.assertRaises(frappe.ValidationError) as refused:
                handler._link_bank_transaction_to_payment(bank_transaction, entry.name, mutation)
            self._assert_no_bank_text(str(refused.exception), 48780054)

        with patch("verenigingen.utils.secure_operations.secure_document_operation", side_effect=error):
            linked = self._logged("E-Boekhouden Bank Transaction Linking", link)
        for text in (made, linked):
            self.assertIn("refused:", text)
            self._assert_no_bank_text(text, 48780054)
        handler._track_bank_transaction_stats(mutation, None, None, False, error)
        summary = self._logged("Bank Transaction Summary", handler.log_bank_transaction_summary)
        for text in (summary, "\n".join(map(str, handler.get_debug_log()))):
            self.assertIn("refused:", text)
            self._assert_no_bank_text(text)

    def test_a_bank_transaction_that_cannot_be_replaced(self):
        self._existing(48780052)
        processor = self._processor()
        processor.overwrite_existing = True
        with (
            patch.object(self, "_processor", return_value=processor),
            patch(f"{self.PROCESSOR}.frappe.delete_doc", side_effect=ValueError(f"refused: {self.TEXT}")),
        ):
            text = self._steps(48780052)
        self.assertIn("Error deleting Bank Transaction", text)
        self.assertIn("refused:", text)
        self._assert_no_bank_text(text)

    def test_a_gateway_amount_that_cannot_be_adjusted(self):
        frappe.db.set_single_value(
            "E-Boekhouden Settings",
            {"payment_gateway_virtual_account": self.bank, "payment_gateway_invoice_prefix": "GW4878-"},
        )
        ledger = frappe.db.get_value("E-Boekhouden Ledger Mapping", {"erpnext_account": self.bank}, "ledger_id")
        if not ledger:
            ledger = "48781"
            frappe.get_doc(
                {
                    "doctype": "E-Boekhouden Ledger Mapping",
                    "ledger_id": ledger,
                    "ledger_code": ledger,
                    "ledger_name": "Gateway 4878",
                    "erpnext_account": self.bank,
                }
            ).insert()
        processor = self._processor()
        mutation = {**self._mutation(48780053, 4), "ledgerId": ledger, "invoiceNumber": "GW4878-1"}
        error = ValueError(f"refused: {self.TEXT}")
        # Mock justified: fault injection, the look-up of the invoice has no other way to fail
        with patch(f"{self.PROCESSOR}.frappe.get_all", side_effect=error):
            self.assertEqual(processor._adjust_payment_gateway_amount(mutation), mutation)
        text = "\n".join(processor.debug_info)
        self.assertIn("Error adjusting amount: refused:", text)
        self._assert_no_bank_text(text, 48780053)

    def test_a_bank_transaction_that_has_a_party(self):
        party = self._party("Customer", self.NAME)
        self._existing(48780045, party_type="Customer", party=party)
        text = self._steps(48780045)
        self.assertIn("Party: Customer (see mutation 48780045)", text)
        self._assert_no_bank_text(text, 48780045)

    def test_a_bank_transaction_with_a_name_of_two_parties(self):
        self._party("Customer", self.NAME, "CUST-4878-46")
        self._party("Customer", self.NAME, "CUST-4878-47")
        self._existing(48780046)
        self.expectErrorLog(".*")
        text = self._steps(48780046)
        self.assertIn("matches several parties: not linked", text)
        self._assert_no_bank_text(text)

    def test_a_bank_transaction_that_cannot_get_a_party(self):
        self._existing(48780047)
        steps = []
        error = ValueError(f"refused: {self.NAME}, {self.TEXT}")
        with patch.object(BankTransactionParser, "_match_party_by_name_exactly", side_effect=error):
            row = self._logged(
                "E-Boekhouden Bank Transaction Party Update",
                lambda: steps.append(self._steps(48780047)),
            )
        self.assertIn("ERROR updating Bank Transaction party", steps[0])
        for text in (row, steps[0]):
            self.assertIn("refused:", text)
            self._assert_no_bank_text(text)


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
