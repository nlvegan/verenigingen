"""The page /mt940_import uses the import of the "MT940 Import" form (#5019).

It had an import of its own, which dropped payments and stored its rows under another key. Those rows must
be recognised, or the same file again creates them a second time.
"""

import hashlib
import os
import tempfile
from unittest.mock import patch

import frappe

from verenigingen.templates.pages import mt940_import as page
from verenigingen.tests.fixtures import mt940_sample_statements as S
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_mt940_equal_lines_5011 import COMPANY, PAYER_IBAN, line, statement
from verenigingen.tests.payment.test_mt940_import_integration import MT940BankAccountFixtureMixin
from verenigingen.verenigingen_payments.utils import mt940_import as M

OTHER_IBAN = "NL20INGB0001234567"
GIFT = f"Gift | Ref: STATEMENT5011|Vaste Gever|{PAYER_IBAN}|NOTPROVIDED"


def from_member(name, iban, **kwargs):
    return line(**kwargs).replace(PAYER_IBAN, iban).replace("Vaste Gever", name)


class TestMT940PageImport5019(MT940BankAccountFixtureMixin, EnhancedTestCase):
    OWN_ACCOUNT_NAME = "MT940 Page Test Account"

    def setUp(self):
        super().setUp()
        self.company = COMPANY
        self.bank_account = self._ensure_bank_account()
        # The import path commits mid-transaction (see the mixin), so rows can survive the rollback.
        self._cleanup_bank_transactions()

    def tearDown(self):
        self._cleanup_bank_transactions()
        super().tearDown()

    def _upload(self, content):
        """The call that the page makes."""
        return M.import_mt940_page_file(S.as_base64(content), self.bank_account)

    def _import(self, content, created, skipped):
        result = self._upload(content)
        self.assertTrue(result["success"], result)
        self.assertEqual(
            (result["transactions_created"], result["transactions_skipped"], result["errors"]),
            (created, skipped, []),
            result,
        )
        return result

    def _rows(self, **filters):
        return frappe.get_all(
            "Bank Transaction",
            {"bank_account": self.bank_account, "docstatus": ["<", 2], **filters},
            ["name", "deposit", "withdrawal", "bank_party_name"],
            order_by="deposit, withdrawal, bank_party_name",
        )

    def _row_of_the_old_page(self, hashed, amount, bank_account=None):
        """A row as the removed import stored it. `hashed` is the text it made its key of, without the account."""
        key = hashlib.sha256(f"{hashed}|{bank_account or self.bank_account}".encode()).hexdigest()[:16]
        row = frappe.get_doc(
            {
                "doctype": "Bank Transaction",
                "date": hashed[:10],
                "bank_account": self.bank_account,
                "company": self.company,
                "currency": "EUR",
                "deposit": max(amount, 0),
                "withdrawal": max(-amount, 0),
                "transaction_id": key,
            }
        ).insert()
        row.submit()
        return row

    def test_two_members_with_the_same_amount_text_and_day_are_two_payments(self):
        content = statement(from_member("Anna", PAYER_IBAN), from_member("Bert", OTHER_IBAN))

        self._import(content, created=2, skipped=0)

        self.assertEqual([row.bank_party_name for row in self._rows()], ["Anna", "Bert"])
        self._import(content, created=0, skipped=2)

    def test_lines_without_a_reference_of_their_own_are_all_stored(self):
        """The old import said "4 created" here and stored one."""
        self._import(statement(*(line(f"{amount},00") for amount in range(10, 14))), created=4, skipped=0)
        self.assertEqual([row.deposit for row in self._rows()], [10, 11, 12, 13])

    def test_the_page_gets_what_it_shows(self):
        content = statement(line(), line("40,00", bank_reference="//B1"))
        self._import(content, created=2, skipped=0)

        result = self._import(content, created=0, skipped=2)

        self.assertEqual(result["bank_account"], self.bank_account)
        self.assertIn("2023-12-11, 25.00, Vaste Gever", result["lines_to_check"][0])
        self.assertEqual(result["repeated_lines"], ["2023-12-11, 40.00, Vaste Gever"])

    def test_a_file_that_cannot_be_read_and_a_missing_account_are_failures(self):
        self.assertFalse(self._upload(S.GARBAGE_CONTENT)["success"])
        self.assertFalse(M.import_mt940_page_file(S.as_base64(statement(line())), "")["success"])

    # --- rows of the old page -----------------------------------------------------------
    def test_the_key_of_the_old_page(self):
        """The left side was written down from a run of the removed import, not from the function under test."""
        for hashed, content in (
            (f"2023-12-11|25.0|{GIFT}|", statement(line())),
            (f"2023-12-11|-11.0|{GIFT}|", statement(line("11,00", mark="D"))),
            (f"2023-12-11|12.0|{GIFT}|", statement(line("12,00", mark="RC"))),
            (f"2023-12-11|25.0|{GIFT}|B1", statement(line(bank_reference="//B1"))),
            (
                f"2023-12-01|150.0|Contributie 2024 | Ref: STATEMENT001|Jan de Vries|{PAYER_IBAN}|INV-2024-0001|BANKREF001",
                S.SEPA_INCOMING_CREDIT,
            ),
            (
                "2023-12-03|25.0|Betaling van M E J Eggermont NL96INGB0005119504 Contributie januari|"
                "M E J Eggermont|NL96INGB0005119504|STATEMENT003|BANKREF003",
                S.SEPA_REDUNDANT_PREFIX,
            ),
            (
                "2023-12-04|-500.0|Naar spaarrekening|Spaarrekening|L96981341|STATEMENT004|BANKREF004",
                S.ING_INTERNAL_TRANSFER,
            ),
            (
                "2023-12-05|300.0|/CNTP/NL80RABO0999888777/RABONL2U/Stichting Goede Doelen/Den Haag/NL//TRCD/00100/|"
                "Stichting Goede Doelen|NL80RABO0999888777|STATEMENT005|BANKREF005",
                S.TRCD_ONLY_DESCRIPTION,
            ),
        ):
            with self.subTest(hashed):
                transaction = S.parse_first(content)
                self.assertEqual(
                    M._key_of_the_old_page(
                        transaction, M.extract_sepa_data_enhanced(transaction), self.bank_account
                    ),
                    hashlib.sha256(f"{hashed}|{self.bank_account}".encode()).hexdigest()[:16],
                )

    def test_a_row_of_the_old_page_is_not_created_again(self):
        self._row_of_the_old_page(f"2023-12-11|25.0|{GIFT}|", 25)
        for _ in range(2):
            self._import(statement(line()), created=0, skipped=1)
        self.assertEqual(len(self._rows()), 1)

    def test_the_payments_that_the_old_page_dropped_are_created(self):
        """It stored one of two equal lines, and one of the lines without a reference of their own."""
        self._row_of_the_old_page(f"2023-12-11|25.0|{GIFT}|", 25)
        content = statement(line(), line(), line("40,00"))
        self._import(content, created=2, skipped=1)
        self._import(content, created=0, skipped=3)
        self.assertEqual([row.deposit for row in self._rows()], [25, 25, 40])

    def test_one_row_of_the_old_page_stands_for_one_line(self):
        """Its key has only the first 100 characters of the text, so two payments can share it."""
        text = "Contributie " + "x" * 100
        first, second = (line().replace("Gift", text + end) for end in ("A", "B"))
        self._row_of_the_old_page(
            f"2023-12-11|25.0|{text[:100]}|Vaste Gever|{PAYER_IBAN}|NOTPROVIDED|", 25
        )
        content = statement(first, second)
        self._import(content, created=1, skipped=1)
        self._import(content, created=0, skipped=2)

    def test_a_cancelled_row_of_the_old_page_is_not_created_again_but_named(self):
        self._row_of_the_old_page(f"2023-12-11|25.0|{GIFT}|", 25).cancel()
        result = self._import(statement(line()), created=0, skipped=1)
        self.assertIn("cancelled", result["lines_to_check"][0])

    def test_a_reversal_that_the_old_page_stored_as_a_deposit(self):
        self._row_of_the_old_page(f"2023-12-11|12.0|{GIFT}|", 12)
        content = statement(line("12,00", mark="RC"))

        result = self._import(content, created=1, skipped=0)

        self.assertEqual([(row.deposit, row.withdrawal) for row in self._rows()], [(0, 12), (12, 0)])
        self.assertIn("as a deposit", result["lines_to_check"][0])
        self._import(content, created=0, skipped=1)

    # --- who may use it -----------------------------------------------------------------
    WHO_MAY_IMPORT = (
        ("Verenigingen System Administrator", True),
        ("Verenigingen Administrator", True),
        ("Verenigingen Treasurer", True),
        ("Verenigingen National Board Member", False),
        ("Verenigingen Staff", False),
        ("Verenigingen Chapter Board Member", False),
    )

    def _files_of_the_import(self, call):
        """What `call` leaves in the folder for temporary files."""
        with tempfile.TemporaryDirectory() as folder, patch.object(tempfile, "tempdir", folder):
            call()
            return os.listdir(folder)

    def test_form_page_and_import_share_one_rule(self):
        calls = (lambda content: M.import_mt940_file(self.bank_account, S.as_base64(content)), self._upload)
        for number, (profile, allowed) in enumerate(self.WHO_MAY_IMPORT):
            for which, call in enumerate(calls):
                content = statement(line(f"{50 + 10 * which + number},00"))
                files = frappe.db.count("File")
                with self.subTest(profile, call=which), self.as_role(profile):
                    self.assertEqual(bool(frappe.has_permission("MT940 Import", "submit")), allowed)
                    before = self._rows()
                    if allowed:
                        self.assertEqual(call(content)["transactions_created"], 1)
                        self.assertEqual(len(self._rows()), len(before) + 1)
                        continue
                    self.expectErrorLog()

                    def refused():
                        with self.assertRaises(frappe.PermissionError):
                            call(content)
                        with self.assertRaises(frappe.PermissionError):
                            M.import_mt940_file("", "")

                    self.assertEqual(self._files_of_the_import(refused), [])
                    self.assertEqual(self._rows(), before)
                    self.assertEqual(frappe.db.count("File"), files)

    def test_the_page_opens_for_who_may_import(self):
        for profile, allowed in self.WHO_MAY_IMPORT:
            with self.subTest(profile), self.as_role(profile):
                if allowed:
                    context = frappe._dict()
                    page.get_context(context)
                    self.assertTrue(context.title)
                else:
                    with self.assertRaises(frappe.PermissionError):
                        page.get_context(frappe._dict())
