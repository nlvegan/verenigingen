# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt
"""Phone numbers in the forms that people and Excel write, through the real import job (#4831)."""

import frappe

from verenigingen.mijnrood_sync.services.event_application.mapping_service import get_mapping_service
from verenigingen.services.csv_import.member_import_service import get_member_import_service
from verenigingen.utils.csv_import_processor import bulk_member_operations
from verenigingen.verenigingen.doctype.mijnrood_csv_import.mijnrood_csv_import import (
    process_import_background,
)
from verenigingen.verenigingen.doctype.mijnrood_csv_import.test_mijnrood_csv_import_pipeline import (
    _BaseMijnroodPipelineTest,
)

READ_PHONES = {
    # Read by the code before #4831 too
    "0612345678": "0612345678",
    "06-1234 5678": "0612345678",
    "+31 6 12345678": "0612345678",
    "+31201234567": "0201234567",
    "+31 10 1234567": "+31101234567",
    "010-1234567": "0101234567",
    "0470123456": "0470123456",
    "+49 30 1234567": "+49301234567",
    # Dutch, written with the country code
    "0031612345678": "0612345678",
    "0031 (0)6 12345678": "0612345678",
    "+31(0)612345678": "0612345678",
    "00310612345678": "0612345678",
    "0031101234567": "+31101234567",
    "31612345678": "0612345678",
    "31 10 1234567": "+31101234567",
    # Excel removes the leading 0
    "612345678": "0612345678",
    "612345678.0": "0612345678",
    "101234567": "0101234567",
    "312345678": "0312345678",
    # Other countries
    "0049301234567": "+49301234567",
    "0032 470 12 34 56": "+32470123456",
    "(020) 1234567": "0201234567",
    "06.12.34.56.78": "0612345678",
    # The same number twice is one number
    "0612345678 / +31612345678": "0612345678",
}

FIRST_OF_TWO_PHONES = {
    "0612345678 / 0201234567": "0612345678",
    "0201234567/0031612345678": "0201234567",
    "1234567; 0612345678": "0612345678",
    "020-1234567 of 06-12345678": "0201234567",
    "0612345678 - 0201234567": "0612345678",
    "0612345678\n0201234567": "0612345678",
    "0201234567/68": "0201234567",
}

UNREADABLE_PHONES = (
    "12345",
    "20123456.0",
    "geheim",
    "0612345678 (moeder)",
    "003161234567",
    "0031612345678 12",
    "3161234567",
    "4915123456789",
    "+49/301234567",
    "0612345678 0201234567",
    "6.12345678E+08",
    # 00 and too few digits for a foreign number
    "00612345678",
    "0012345678",
    "001234567",
)


class TestPhoneNumbersInMijnroodImport4831(_BaseMijnroodPipelineTest):
    def _phone_row(self, phone, **cells):
        number = f"T{frappe.generate_hash(length=9)}"
        return {
            "Lidnr.": number,
            "Voornaam": "Jan",
            "Achternaam": "Beller",
            "E-mailadres": f"{number.lower()}@integrationtest.invalid",
            "Telefoonnr.": phone,
            **cells,
        }

    def _import_phones(self, rows):
        doc = self._make_import_doc(rows, create_volunteer_records=0, create_user_accounts=0)
        process_import_background(doc.name)
        doc.reload()
        self._created_members += frappe.get_all(
            "Member", {"member_id": ["in", [row["Lidnr."] for row in rows]]}, pluck="name"
        )
        self.assertEqual(doc.import_status, "Completed", msg=doc.error_log)
        return doc

    def _stored_phone(self, row):
        return frappe.db.get_value("Member", {"member_id": row["Lidnr."]}, "contact_number")

    def test_readable_numbers_are_stored_and_not_reported(self):
        rows = [self._phone_row(phone) for phone in (*READ_PHONES, "", "-")]
        doc = self._import_phones(rows)
        for row, expected in zip(rows, READ_PHONES.values()):
            with self.subTest(row["Telefoonnr."]):
                self.assertEqual(self._stored_phone(row), expected)
        self.assertNotIn("phone", doc.import_summary)
        self.assertFalse(doc.error_log)

    def test_the_first_of_two_numbers_is_used_and_reported(self):
        rows = [self._phone_row(phone) for phone in FIRST_OF_TWO_PHONES]
        doc = self._import_phones(rows)
        self.assertIn(f"{len(rows)} phone number(s) to check: Lidnr", doc.import_summary)
        for row in rows:
            with self.subTest(row["Telefoonnr."]):
                self.assertEqual(self._stored_phone(row), FIRST_OF_TWO_PHONES[row["Telefoonnr."]])
                self.assertIn(row["Lidnr."], doc.import_summary)
                self.assertIn(f"Lidnr {row['Lidnr.']}: only the first valid number was used", doc.error_log)
        self.assertNotIn("0612345678", doc.error_log)

    def test_an_unreadable_number_stays_empty_and_is_reported(self):
        rows = [self._phone_row(phone) for phone in UNREADABLE_PHONES]
        doc = self._import_phones(rows)
        self.assertIn(f"{len(rows)} phone number(s) to check: Lidnr", doc.import_summary)
        for row in rows:
            with self.subTest(row["Telefoonnr."]):
                self.assertFalse(self._stored_phone(row))
                self.assertIn(f"Lidnr {row['Lidnr.']}: could not be read, not imported", doc.error_log)
                self.assertNotIn(row["Telefoonnr."], doc.error_log)

    def test_an_unreadable_number_does_not_replace_the_stored_one(self):
        row = self._phone_row("geheim")
        self._make_member(member_id=row["Lidnr."], email=row["E-mailadres"], contact_number="0612345678")
        self._import_phones([row])
        self.assertEqual(self._stored_phone(row), "0612345678")

    def test_two_columns_with_the_same_number_in_two_forms(self):
        doc = self._import_phones(
            rows := [
                self._phone_row("612345678", Telefoon="0031612345678"),
                self._phone_row("0101234567", Telefoon="31101234567"),
                self._phone_row("geheim", Telefoon="0612345678"),
                self._phone_row("0612345678 / 0201234567", Telefoon="0201234567"),
            ]
        )
        self.assertEqual(
            [self._stored_phone(row) for row in rows],
            ["0612345678", "0101234567", "0612345678", "0612345678"],
        )
        self.assertIn(
            f"2 phone number(s) to check: Lidnr {rows[2]['Lidnr.']}, Lidnr {rows[3]['Lidnr.']}",
            doc.import_summary,
        )

    def test_the_sync_stores_the_same_number(self):
        """MijnRood itself has the 0 that Excel removes, so import and sync may not undo each other."""
        excel = {"612345678": "0612345678", "101234567": "0101234567", "31101234567": "+31101234567"}
        same = {phone: phone for phone in (*READ_PHONES, *FIRST_OF_TWO_PHONES)}
        in_file = {**same, **excel}
        rows = {phone: self._phone_row(phone) for phone in in_file}
        self._import_phones(list(rows.values()))
        for phone, row in rows.items():
            with self.subTest(phone):
                imported = self._stored_phone(row)
                mijnrood = {"id": row["Lidnr."], "first_name": "Jan", "last_name": "Beller"}
                frappe.db.set_value("Member", {"member_id": row["Lidnr."]}, "contact_number", None)
                data = get_mapping_service().map_member_fields({**mijnrood, "phone": in_file[phone]})
                with bulk_member_operations("test 4831"):
                    outcome, _name = get_member_import_service().create_or_update_member(
                        row_data=data, import_doc_name="MijnRood Sync: test 4831"
                    )
                self.assertEqual(outcome, "updated")
                self.assertTrue(imported)
                self.assertEqual(self._stored_phone(row), imported)
