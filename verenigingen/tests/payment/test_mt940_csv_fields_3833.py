"""#3833: convert_mt940_to_csv must read the keys the mt940 library really produces.

The converter used to read ``purpose`` / ``counterparty_name`` / ``counterparty_account``
from ``Transaction.data``; the library never sets them, so Description was always the
literal default and the party columns were always empty. These tests drive the real
``mt940`` parse (no mocking) through the whitelisted converter, one sample per :86:
layout, with a control that a free-text :86: yields NO invented name or IBAN.
"""

import base64
import csv
import io

from frappe.tests.utils import FrappeTestCase

from verenigingen.tests.fixtures import mt940_sample_statements as S
from verenigingen.verenigingen_payments.utils import mt940_import as M

_HEADER = """{bic}
:20:STMT3833
:25:NL02ABNA0123456789
:28C:00001/001
:60F:C231201EUR1000,00
:61:2312011201C12,50NTRFNONREF
:86:{details}
:62F:C231201EUR1012,50
-"""

# ING style: /IBAN/ and /NAME/ subfields, no /CNTP/ block.
ING_NAME_IBAN = _HEADER.format(
    bic="INGBNL2A",
    details="/TRTP/SEPA OVERBOEKING/IBAN/NL91ABNA0417164300/BIC/ABNANL2A/NAME/J Jansen/REMI/USTD//Lidmaatschap 2024/",
)
# Free text, no structure at all (older Triodos / manual bookings).
UNSTRUCTURED = _HEADER.format(bic="TRIONL2U", details="Gewoon vrije tekst zonder tags")


def _csv_rows_3833(mt940_text):
    result = M.convert_mt940_to_csv(S.as_base64(mt940_text), "Dummy Bank Account")
    assert result["success"], result.get("message")
    text = base64.b64decode(result["csv_content"]).decode()
    return list(csv.DictReader(io.StringIO(text)))


class TestMT940CsvFields3833(FrappeTestCase):
    def test_cntp_layout_abn_rabo(self):
        row = _csv_rows_3833(S.SEPA_INCOMING_CREDIT)[0]
        self.assertEqual(row["Description"], "Contributie 2024")
        self.assertEqual(row["Bank Party Name"], "Jan de Vries")
        self.assertEqual(row["Bank Party IBAN"], "NL44RABO0123456789")

    def test_name_iban_layout_ing(self):
        row = _csv_rows_3833(ING_NAME_IBAN)[0]
        self.assertEqual(row["Description"], "Lidmaatschap 2024")
        self.assertEqual(row["Bank Party Name"], "J Jansen")
        self.assertEqual(row["Bank Party IBAN"], "NL91ABNA0417164300")

    def test_each_row_gets_its_own_party(self):
        rows = _csv_rows_3833(S.MULTI_TRANSACTION)
        # A set, not a list: the converter also emits every row once per transaction
        # (separate defect, tracked in its own issue), which is not this test's subject.
        self.assertEqual(
            {(r["Bank Party Name"], r["Bank Party IBAN"]) for r in rows},
            {
                ("Donor One", "NL44RABO0123456789"),
                ("Donor Two", "NL20INGB0001234567"),
                ("Supplier Three", "NL80RABO0999888777"),
            },
        )

    def test_unstructured_86_invents_no_party(self):
        row = _csv_rows_3833(UNSTRUCTURED)[0]
        self.assertEqual(row["Bank Party Name"], "")
        self.assertEqual(row["Bank Party IBAN"], "")
        self.assertEqual(row["Description"], M.DEFAULT_TRANSACTION_DESCRIPTION)

    def test_parsed_party_name_starting_with_equals_is_neutralised(self):
        """#3831 x #3833: the name now comes from parsed bank text, so a formula must not survive."""
        hostile = ING_NAME_IBAN.replace("NAME/J Jansen", "NAME/=HYPERLINK(1)")
        row = _csv_rows_3833(hostile)[0]
        self.assertEqual(row["Bank Party Name"], "'=HYPERLINK(1)")
        # control: an ordinary name is passed through untouched
        self.assertEqual(_csv_rows_3833(ING_NAME_IBAN)[0]["Bank Party Name"], "J Jansen")
