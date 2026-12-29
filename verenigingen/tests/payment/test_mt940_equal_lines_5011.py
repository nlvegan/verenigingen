"""Equal lines in an MT940 file: same day, amount, payer and text (#5011).

Two equal lines in one file are two payments, unless the bank gave both the same reference. The same file
again, or one that overlaps it, creates nothing double. What the file cannot tell is named in the result.
"""

from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures import mt940_sample_statements as S
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_mt940_import_integration import MT940BankAccountFixtureMixin
from verenigingen.verenigingen_payments.utils import mt940_import as M

COMPANY = "_Test Company 2"
PAYER_IBAN = "NL44RABO0123456789"
HEAD = "ABNANL2A\n:20:STATEMENT5011\n:25:NL02ABNA0123456789\n:28C:00011/001\n:60F:C231211EUR1000,00\n"
TAIL = ":62F:C231211EUR1000,00\n-\n"
NO_REFERENCE = "cannot tell"


def line(amount="25,00", bank_reference="", eref="NOTPROVIDED"):
    return (
        f":61:2312111211C{amount}NTRFNONREF{bank_reference}\n"
        f":86:/CNTP/{PAYER_IBAN}/RABONL2U/Vaste Gever/Amsterdam/NL//REMI/USTD//Gift/EREF/{eref}/\n"
    )


def statement(*lines):
    return HEAD + "".join(lines) + TAIL


class TestMT940EqualLines(MT940BankAccountFixtureMixin, EnhancedTestCase):
    OWN_ACCOUNT_NAME = "MT940 Equal Lines Test Account"

    def setUp(self):
        super().setUp()
        self.company = COMPANY
        self.bank_account = self._ensure_bank_account()
        # The import path commits mid-transaction (see the mixin), so rows can survive the rollback.
        self._cleanup_bank_transactions()

    def tearDown(self):
        self._cleanup_bank_transactions()
        super().tearDown()

    def _import(self, content, created, skipped, errors=0):
        result = M.process_mt940_document(content, self.bank_account, self.company)
        self.assertTrue(result["success"], result)
        self.assertEqual(
            (result["transactions_created"], result["transactions_skipped"], len(result["errors"])),
            (created, skipped, errors),
            result,
        )
        return result

    def _stored(self, amount=25.0):
        return frappe.get_all(
            "Bank Transaction",
            {"bank_account": self.bank_account, "deposit": amount, "docstatus": ["<", 2]},
            pluck="name",
        )

    def test_two_equal_lines_are_two_payments_and_a_second_upload_adds_nothing(self):
        content = statement(line(), line(), line("40,00"))

        first = self._import(content, created=3, skipped=0)
        self.assertEqual(first["lines_to_check"], [])
        self.assertEqual(len(self._stored()), 2)

        self._import(content, created=0, skipped=3)
        self.assertEqual(len(self._stored()), 2)

    def test_a_file_with_more_equal_lines_than_are_stored_adds_only_the_difference(self):
        """An overlapping file; also the way back for a payment that the import dropped before #5011."""
        self._import(statement(line()), created=1, skipped=0)

        self._import(statement(line(), line(), line()), created=2, skipped=1)

        self.assertEqual(len(self._stored()), 3)

    def test_rows_stored_before_this_change_are_still_recognised(self):
        """The key is in the database of every site, so it may not change."""
        parsed = S.parse_first(statement(line()))
        key = M.get_enhanced_duplicate_hash(parsed, M.extract_sepa_data_enhanced(parsed))[:32]
        self.assertEqual(key, "75b2934952d53dd8d34f072ad04775ff")

    def test_a_line_that_may_be_a_second_payment_is_named(self):
        """A day split over two files, or the same line twice: the file cannot tell."""
        self._import(statement(line()), created=1, skipped=0)

        result = self._import(statement(line(), line("40,00")), created=1, skipped=1)

        self.assertEqual(len(result["lines_to_check"]), 1, result)
        for part in ("2023-12-11", "25.00", "Vaste Gever", NO_REFERENCE):
            self.assertIn(part, result["lines_to_check"][0])
        self.assertIn(result["lines_to_check"][0], result["message"])
        self.assertNotIn(PAYER_IBAN, result["message"])

    def test_a_repeated_line_with_a_reference_of_the_bank_is_not_named(self):
        content = statement(line(bank_reference="//B1"), line(bank_reference="//B2"))
        self._import(content, created=2, skipped=0)

        result = self._import(content, created=0, skipped=2)

        self.assertEqual(result["lines_to_check"], [])
        self.assertEqual(result["message"], "Import completed: 0 transactions created, 2 skipped")

    def test_equal_lines_with_one_reference_of_the_bank_are_one_payment_and_named(self):
        result = self._import(S.DUPLICATE_ENTRIES, created=1, skipped=1)

        self.assertEqual(len(result["lines_to_check"]), 1, result)
        self.assertIn("same bank reference", result["lines_to_check"][0])

    def test_a_cancelled_transaction_is_not_created_again_but_named(self):
        content = statement(line(bank_reference="//B1"), line(), line())
        self._import(content, created=3, skipped=0)
        cancelled = frappe.get_doc("Bank Transaction", self._stored()[0])
        cancelled.cancel()

        result = self._import(content, created=0, skipped=3)

        self.assertEqual(len(self._stored()), 2)
        self.assertTrue([row for row in result["lines_to_check"] if "cancelled" in row], result)

    def test_a_deleted_transaction_is_created_again(self):
        content = statement(line(), line())
        self._import(content, created=2, skipped=0)
        deleted = frappe.get_doc("Bank Transaction", self._stored()[0])
        deleted.cancel()
        deleted.delete()

        self._import(content, created=1, skipped=1)

        self.assertEqual(len(self._stored()), 2)

    def test_an_import_that_failed_halfway_is_completed_by_the_next_one(self):
        content = statement(line(), line(), line("40,00"))
        real, calls = M.insert_and_submit_atomically, []

        def second_fails(doc):
            calls.append(doc)
            if len(calls) == 2:
                raise frappe.ValidationError("second line fails")
            return real(doc)

        # Mock justified: fault injection for one line; the real insert runs for the others
        with patch.object(M, "insert_and_submit_atomically", second_fails):
            self._import(content, created=2, skipped=0, errors=1)
        self.assertEqual(len(self._stored()), 1)

        self._import(content, created=1, skipped=2)
        self.assertEqual(len(self._stored()), 2)

    def test_a_statement_that_is_in_the_file_twice_is_read_once(self):
        """Two downloads joined in one file. Equal down to the opening and closing balance: not new payments."""
        content = statement(line(), line())

        result = self._import(content + content, created=2, skipped=0)

        self.assertEqual(len(self._stored()), 2)
        self.assertIn("STATEMENT5011", result["message"])

    def test_the_unique_reference_key_does_not_stop_the_second_payment(self):
        """#1267: that key is for references a system gave out, not for what a payer typed."""
        self._import(statement(line(eref="EB-2024"), line(eref="EB-2024")), created=2, skipped=0)
        self.assertEqual(len(self._stored()), 2)
