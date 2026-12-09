"""#3831 (part 1): server-side CSV exports must neutralise spreadsheet formulas.

A cell starting with = + - @ tab or CR runs as a formula in Excel/LibreOffice.
Covers the shared helper plus four exports, each driven through its real
entry point and parsed back with csv.reader:

* volunteer_skills.export_skills_data   - real Volunteer rows in the DB
* mt940_import.convert_mt940_to_csv     - real MT940 text through the real mt940 parser
* mollie_subscription_recreation.export_subscriptions_from_customers
                                        - Mollie API boundary stubbed (as the existing
                                          page tests do); customer_id comes from the uploaded CSV
* my_dues_schedule.export_schedule      - FAULT INJECTION: get_payment_data and the
                                          member lookup are patched, because the description
                                          is system-generated ("Invoice <name>") and cannot be
                                          made to start with "=" through the real data flow.
"""

import base64
import csv
import io
from unittest.mock import patch

import frappe
from frappe.utils import today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.csv_safety import neutralise_csv_cell
from verenigingen.verenigingen_payments.mollie.services.shared.csv_utils import sanitize_csv_field

PAYLOAD = '=HYPERLINK("http://x","y")'


def _rows(text):
    return list(csv.reader(io.StringIO(text)))


class TestNeutraliseCsvCellHelper(EnhancedTestCase):
    def test_each_trigger_character_is_prefixed(self):
        for lead in ("=", "+", "-", "@", "\t", "\r"):
            with self.subTest(lead=repr(lead)):
                self.assertEqual(neutralise_csv_cell(f"{lead}cmd"), f"'{lead}cmd")

    def test_ordinary_strings_untouched(self):
        for value in ("Jan de Vries", "", "a=b", "x-1", "'=already", " =leading space", "NL44RABO"):
            with self.subTest(value=value):
                self.assertEqual(neutralise_csv_cell(value), value)

    def test_non_strings_untouched(self):
        for value in (-5, -5.25, 0, 7, None, True):
            with self.subTest(value=value):
                self.assertIs(neutralise_csv_cell(value), value)


class TestSanitizeCsvFieldSharesRule(EnhancedTestCase):
    def test_strings_neutralised_non_strings_unchanged(self):
        self.assertEqual(sanitize_csv_field("=cmd"), "'=cmd")
        self.assertEqual(sanitize_csv_field("benign"), "benign")
        self.assertEqual(sanitize_csv_field(""), "")
        self.assertIsNone(sanitize_csv_field(None))
        self.assertIs(sanitize_csv_field(-5), -5)  # was "'-5"
        self.assertEqual(sanitize_csv_field(-5.5), -5.5)


class TestVolunteerSkillsExportNeutralised(EnhancedTestCase):
    def test_csv_export_neutralises_text_and_keeps_numbers(self):
        from verenigingen.api.volunteer_skills import export_skills_data

        name = f"@evil {self.uid}"
        volunteer = frappe.get_doc(
            {
                "doctype": "Volunteer",
                "volunteer_name": name,
                "email": f"csv3831_{self.uid}@example.com",
                "status": "Active",
                "start_date": today(),
            }
        )
        row = volunteer.append("skills_and_qualifications", {})
        row.skill_category = "Technical"
        row.volunteer_skill = PAYLOAD
        row.proficiency_level = "3 - Intermediate"
        row.experience_years = -2  # negative number: must stay numeric, no apostrophe
        volunteer.insert()
        self.factory.track_document("Volunteer", volunteer.name, priority=4)

        result = export_skills_data("csv")
        self.assertTrue(result["success"], result)
        rows = _rows(result["data"]["data"])
        header = rows[0]
        mine = [r for r in rows[1:] if r[header.index("volunteer_id")] == volunteer.name]
        self.assertEqual(len(mine), 1)
        record = dict(zip(header, mine[0]))
        self.assertEqual(record["volunteer_name"], "'" + name)
        self.assertEqual(record["volunteer_skill"], "'" + PAYLOAD)
        # control: numeric / ordinary cells are not altered
        self.assertEqual(record["experience_years"], "-2")
        self.assertEqual(record["proficiency_level"], "3 - Intermediate")


class TestMt940CsvExportNeutralised(EnhancedTestCase):
    # The hostile text sits in the per-transaction EREF, which is what the Reference Number
    # column carries (#3839); the :20: statement reference is ordinary.
    STATEMENT = """ABNANL2A
:20:STMT{n}
:25:NL02ABNA0123456789
:28C:00001/001
:60F:C231201EUR1000,00
:61:2312011201D150,00NTRFNONREF//BANKREF001
:86:/CNTP/NL44RABO0123456789/RABONL2U/Jan/Amsterdam/NL//REMI/USTD//Dues/EREF/@REF{n}/
:62F:C231201EUR850,00
-"""

    def test_reference_and_bank_account_neutralised_amounts_numeric(self):
        from verenigingen.verenigingen_payments.utils.mt940_import import convert_mt940_to_csv

        content = base64.b64encode(self.STATEMENT.format(n="1").encode()).decode()
        result = convert_mt940_to_csv(content, "Bank Account")
        self.assertTrue(result["success"], result.get("message"))
        rows = _rows(base64.b64decode(result["csv_content"]).decode())
        record = dict(zip(rows[0], rows[1]))
        self.assertEqual(record["Reference Number"], "'@REF1")
        # bank_account is a link name: left verbatim so a re-import still resolves it
        self.assertEqual(record["Bank Account"], "Bank Account")
        # control: the debit is a Withdrawal of 150 (never "'150"), Deposit 0
        self.assertEqual(float(record["Withdrawal"]), 150.0)
        self.assertEqual(float(record["Deposit"]), 0.0)
        self.assertFalse(record["Date"].startswith("'"))


class TestMollieRecreationExportNeutralised(EnhancedTestCase):
    def test_uploaded_customer_id_and_ids_neutralised(self):
        from verenigingen.templates.pages import mollie_subscription_recreation as msr

        class Fake:
            def __init__(self, *a, **k):
                pass

            def debug_customer(self, customer_id):
                return {
                    "subscriptions": [
                        {
                            "id": "sub_a",
                            "status": "active",
                            "amount": "25.00 EUR",
                            "interval": "1 month",
                            "description": "Dues",
                            "next_payment_date": "2026-01-01",
                            "mandate_id": "+mdt",
                        }
                    ]
                }

        with self.as_role("Verenigingen Administrator"):
            with patch("verenigingen.templates.pages.mollie_subscription_recreation.MollieDebugService", Fake):
                result = msr.export_subscriptions_from_customers(
                    'customer_id\n"' + PAYLOAD.replace('"', '""') + '"\n'
                )
        rows = _rows(result["csv_content"])
        record = dict(zip(rows[0], rows[1]))
        self.assertEqual(record["customer_id"], "'" + PAYLOAD)
        self.assertEqual(record["mandate_id"], "'+mdt")
        # control: ordinary cells unchanged
        self.assertEqual(record["subscription_id"], "sub_a")
        self.assertEqual(record["amount"], "25.00")


class TestDuesScheduleExportNeutralised(EnhancedTestCase):
    def test_description_neutralised_negative_amount_stays_numeric(self):
        from verenigingen.templates.pages import my_dues_schedule as mds

        payments = [
            {"date": "2026-01-01", "amount": -12.5, "status": "due", "description": PAYLOAD},
            {"date": "2026-02-01", "amount": 25.0, "status": "paid", "description": "Invoice X"},
        ]
        base = "verenigingen.templates.pages.my_dues_schedule."
        try:
            with patch(base + "get_current_user_member_name_required", return_value="MEM-X"), patch(
                base + "get_payment_data", return_value=payments
            ):
                mds.export_schedule()
            rows = _rows(frappe.response["filecontent"])
        finally:
            for key in ("type", "filename", "filecontent"):
                frappe.response.pop(key, None)
        self.assertEqual(rows[1][3], "'" + PAYLOAD)
        self.assertEqual(rows[1][1], "-12.5")  # numeric column: no apostrophe
        self.assertEqual(rows[2][3], "Invoice X")
