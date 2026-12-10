"""#3839: convert_mt940_to_csv emits each transaction once, with its own reference.

Every Transaction the mt940 library yields carries ``.transactions`` = the whole parent
container, so the converter's descent into it wrote every row N times (a 3-transaction
statement gave 9 rows), and the Reference Number column held the :20: statement
reference for every row. Real ``mt940`` parses, no mocking.
"""

import base64
import csv
import io

from frappe.tests.utils import FrappeTestCase

from verenigingen.tests.fixtures import mt940_sample_statements as S
from verenigingen.verenigingen_payments.utils import mt940_import as M

# A second statement (its own :20: block) appended to the 3-transaction one.
TWO_STATEMENTS_3839 = S.MULTI_TRANSACTION + "\n" + S.SEPA_INCOMING_CREDIT

# No EREF in :86: -> the reference falls back to the :61: bank reference.
_NO_EREF_3839 = """INGBNL2A
:20:STMTNOEREF
:25:NL02ABNA0123456789
:28C:00009/001
:60F:C231201EUR1000,00
:61:2312011201C12,50NTRFNONREF//BANKREFX
:86:Gewoon vrije tekst zonder tags
:62F:C231201EUR1012,50
-"""


def _rows_3839(mt940_text):
    result = M.convert_mt940_to_csv(S.as_base64(mt940_text), "Dummy Bank Account")
    assert result["success"], result.get("message")
    text = base64.b64decode(result["csv_content"]).decode()
    return list(csv.DictReader(io.StringIO(text)))


class TestMT940CsvRowsOnce3839(FrappeTestCase):
    def test_three_transactions_give_exactly_three_rows_in_file_order(self):
        rows = _rows_3839(S.MULTI_TRANSACTION)
        self.assertEqual(
            [(r["Bank Party Name"], float(r["Deposit"]), float(r["Withdrawal"])) for r in rows],
            [
                ("Donor One", 100.0, 0.0),
                ("Donor Two", 200.0, 0.0),
                ("Supplier Three", 0.0, 50.0),
            ],
        )

    def test_two_statements_each_transaction_once(self):
        rows = _rows_3839(TWO_STATEMENTS_3839)
        names = [r["Bank Party Name"] for r in rows]
        # 3 + 1 transactions across two :20: blocks. The 4th is the control that a
        # second statement is still read (a "first statement only" fix would lose it).
        self.assertEqual(len(rows), 4)
        self.assertEqual(names[:3], ["Donor One", "Donor Two", "Supplier Three"])
        self.assertEqual(names[3], "Jan de Vries")

    def test_two_genuinely_identical_transactions_both_appear(self):
        """Control: de-duplicating rows (instead of fixing the iteration) would hide one."""
        rows = _rows_3839(S.DUPLICATE_ENTRIES)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], rows[1])

    def test_reference_column_is_per_transaction_not_the_statement_reference(self):
        rows = _rows_3839(S.MULTI_TRANSACTION)
        self.assertEqual([r["Reference Number"] for r in rows], ["EREF-A", "EREF-B", "EREF-C"])
        self.assertNotIn("STATEMENT006", {r["Reference Number"] for r in rows})

    def test_reference_falls_back_to_bank_reference_not_statement_reference(self):
        rows = _rows_3839(_NO_EREF_3839)
        self.assertEqual([r["Reference Number"] for r in rows], ["BANKREFX"])

    def test_main_path_reference_rule_is_the_shared_helper(self):
        """The converter and the import path must agree on one reference per transaction."""
        sepa = {"eref": "NONREF"}
        self.assertEqual(M.get_mt940_transaction_reference(sepa, {"bank_reference": "B1"}), "B1")
        self.assertEqual(M.get_mt940_transaction_reference({"eref": "E1"}, {"bank_reference": "B1"}), "E1")
        self.assertEqual(M.get_mt940_transaction_reference(sepa, {"bank_reference": "NONREF"}), "")
        self.assertEqual(M.get_mt940_transaction_reference(sepa, {"transaction_reference": "STMT"}), "")
