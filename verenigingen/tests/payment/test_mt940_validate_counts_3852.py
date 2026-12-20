"""#3852: validate_mt940_file reports the real transaction and statement counts.

Every Transaction the mt940 library yields carries ``.transactions`` = the whole parent
container, so summing ``len(statement.transactions)`` per yielded item gave N*N (a
3-transaction file reported 9). Real ``mt940`` parses, no mocking.
"""

from frappe.tests.utils import FrappeTestCase

from verenigingen.tests.fixtures import mt940_sample_statements as S
from verenigingen.verenigingen_payments.utils import mt940_import as M

# 3 transactions in one :20: block + 1 in a second block.
TWO_STATEMENTS_3852 = S.MULTI_TRANSACTION + "\n" + S.SEPA_INCOMING_CREDIT


# Two statements reusing one :20: (a constant bank reference is common).
SAME_REF_STATEMENTS_3852 = S.MULTI_TRANSACTION + "\n" + S.MULTI_TRANSACTION


def _validate_3852(mt940_text):
    result = M.validate_mt940_file(S.as_base64(mt940_text))
    assert result["success"], result.get("message")
    return result


class TestMT940ValidateCounts3852(FrappeTestCase):
    def test_three_transactions_count_three(self):
        result = _validate_3852(S.MULTI_TRANSACTION)
        self.assertEqual(result["transaction_count"], 3)
        self.assertIn("with 3 transactions", result["message"])

    def test_identical_transactions_are_both_counted(self):
        # Control: a dedupe-by-key "fix" would report 1 here.
        self.assertEqual(_validate_3852(S.DUPLICATE_ENTRIES)["transaction_count"], 2)

    def test_two_statement_file_counts_all_transactions(self):
        result = _validate_3852(TWO_STATEMENTS_3852)
        self.assertEqual(result["transaction_count"], 4)
        self.assertEqual(result["statements_count"], 2)

    def test_statements_count_is_statements_not_transactions(self):
        self.assertEqual(_validate_3852(S.MULTI_TRANSACTION)["statements_count"], 1)

    def test_statements_sharing_a_20_reference_are_still_two(self):
        result = _validate_3852(SAME_REF_STATEMENTS_3852)
        self.assertEqual(result["transaction_count"], 6)
        self.assertEqual(result["statements_count"], 2)

    def test_iban_comes_from_the_statement_header(self):
        self.assertEqual(_validate_3852(S.MULTI_TRANSACTION)["iban"], "NL02ABNA0123456789")

    def test_garbage_counts_zero(self):
        result = _validate_3852(S.GARBAGE_CONTENT)
        self.assertEqual((result["transaction_count"], result["statements_count"]), (0, 0))
