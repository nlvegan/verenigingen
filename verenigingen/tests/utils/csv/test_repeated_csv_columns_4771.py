# Copyright (c) 2026, Verenigingen and contributors
# For license information, please see license.txt

"""#4771: an import file in which a column that is read occurs twice is refused.

SecureCSVParser kept the last of the two values for a CSV file and the first for an Excel file. The
importer tests run process_import_background, which reads the file again when the import is executed.
The Mollie pages have their own tests, next to their other tests.
"""

import csv
import io

import frappe
import openpyxl

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.csv.csv_data_validator import CSVDataValidator
from verenigingen.utils.csv.procurios_mandate_validator import READ_COLUMNS as MANDATE_COLUMNS
from verenigingen.utils.csv.procurios_mandate_validator import ProcuriosMandateValidator
from verenigingen.utils.csv.procurios_membership_validator import READ_COLUMNS as MEMBERSHIP_COLUMNS
from verenigingen.utils.csv.procurios_membership_validator import ProcuriosMembershipValidator
from verenigingen.utils.csv.secure_csv_parser import SecureCSVParser
from verenigingen.utils.csv.vip_data_validator import VIPDataValidator


def _csv_bytes_4771(rows, delimiter=","):
    out = io.StringIO()
    csv.writer(out, delimiter=delimiter).writerows(rows)
    return out.getvalue().encode()


def _xlsx_bytes_4771(rows):
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _create_import_file_4771(content, extension):
    return (
        frappe.get_doc(
            {
                "doctype": "File",
                "file_name": f"repeat4771_{frappe.generate_hash(length=8)}.{extension}",
                "is_private": 1,
                "content": content,
            }
        )
        .insert()
        .file_url
    )


class _RecordingRow(dict):
    """A CSV row that remembers which columns were looked up."""

    def __init__(self, *args):
        super().__init__(*args)
        self.looked_up = set()

    def get(self, key, default=None):
        self.looked_up.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.looked_up.add(key)
        return super().__getitem__(key)


class TestParserRefusesRepeatedColumns4771(EnhancedTestCase):
    HEADER = ["id", "email", "note", "Email "]
    ROW = ["1", "a@example.com", "x", "b@example.com"]

    def _read(self, content, extension, **parser_options):
        """Read the file both ways the parser supports: from its path and from its content."""
        parser = SecureCSVParser(**parser_options)
        url = _create_import_file_4771(content, extension)
        by_path = parser.read_csv_file(url)
        self.assertEqual(parser._read_file_from_content(content, f"x.{extension}"), by_path)
        return by_path

    def _assert_refused(self, content, extension, column, positions, **parser_options):
        parser = SecureCSVParser(**parser_options)
        url = _create_import_file_4771(content, extension)
        with self.assertRaises(frappe.ValidationError) as refused:
            parser.read_csv_file(url)
        # The whole message: not wrapped in "Error reading CSV file" or "try converting to CSV".
        self.assertEqual(
            str(refused.exception),
            f"The '{column}' column occurs more than once (columns {positions}), so it is not certain "
            "which value is right. Nothing was imported. Remove the extra column and upload the file again.",
        )
        with self.assertRaisesRegex(ValueError, "occurs more than once"):
            parser._read_file_from_content(content, f"x.{extension}")

    def test_a_repeated_column_that_is_read_is_refused(self):
        reads = {"reads_column": lambda name: name.lower() == "email"}
        for delimiter, name in ((",", "Comma"), (";", "Semicolon"), ("\t", "Tab")):
            content = _csv_bytes_4771([self.HEADER, self.ROW], delimiter)
            for given in (None, name):
                with self.subTest(delimiter=name, given=given):
                    self._assert_refused(content, "csv", "email", "2, 4", delimiter=given, **reads)
        with self.subTest("a short row, so the delimiter is not detected"):
            content = _csv_bytes_4771([self.HEADER, self.ROW[:2]])
            self._assert_refused(content, "csv", "email", "2, 4", **reads)
        with self.subTest("xlsx"):
            content = _xlsx_bytes_4771([self.HEADER, self.ROW])
            self._assert_refused(content, "xlsx", "email", "2, 4", **reads)

    def test_a_repeated_column_that_is_not_read_is_accepted(self):
        rows = [["id", "note", "note", "", ""], ["1", "a", "b", "c", "d"]]
        reads = {"reads_column": {"id"}.__contains__}
        for content, extension in ((_csv_bytes_4771(rows), "csv"), (_xlsx_bytes_4771(rows), "xlsx")):
            with self.subTest(extension):
                self.assertEqual([row["id"] for row in self._read(content, extension, **reads)], ["1"])

    def test_without_a_list_of_read_columns_every_named_column_counts(self):
        rows = [["id", "note", "note"], ["1", "a", "b"]]
        self._assert_refused(_csv_bytes_4771(rows), "csv", "note", "2, 3")
        self._assert_refused(_xlsx_bytes_4771(rows), "xlsx", "note", "2, 3")
        # Columns without a name, as a trailing delimiter gives, are never read.
        rows = [["id", "note", "", ""], ["1", "a", "b", "c"]]
        self.assertEqual(self._read(_csv_bytes_4771(rows), "csv")[0]["note"], "a")

    def test_an_excel_column_named_like_the_pandas_suffix_is_not_a_repeat(self):
        rows = [["note", "note.1"], ["a", "b"]]
        self.assertEqual(self._read(_xlsx_bytes_4771(rows), "xlsx"), [{"note": "a", "note.1": "b"}])

    def test_equal_repeats_are_accepted_only_on_request_and_only_when_every_row_agrees(self):
        header = ["Id", "Type", "Type"]
        equal = [header, ["1", "Maandlid", "Maandlid "], ["2", "Jaarlid", "Jaarlid"]]
        differs = [*equal, ["3", "Jaarlid", "Maandlid"]]
        one_is_empty = [*equal, ["3", "Jaarlid", ""]]
        for to_bytes, extension in ((_csv_bytes_4771, "csv"), (_xlsx_bytes_4771, "xlsx")):
            with self.subTest(extension):
                rows = self._read(to_bytes(equal), extension, accept_equal_repeats=True)
                self.assertEqual([row["Type"].strip() for row in rows], ["Maandlid", "Jaarlid"])
                self._assert_refused(to_bytes(equal), extension, "Type", "2, 3")
                for rows in (differs, one_is_empty):
                    self._assert_refused(
                        to_bytes(rows), extension, "Type", "2, 3", accept_equal_repeats=True
                    )

    def test_two_csv_cells_that_are_both_read_as_empty_agree(self):
        """The parser reads "-", "nb" and an empty cell of a CSV file as no value."""
        rows = [["Id", "Type", "Type"], ["1", "-", ""], ["2", " NB ", "-"], ["3", "x", "x"]]
        parsed = self._read(_csv_bytes_4771(rows), "csv", accept_equal_repeats=True)
        self.assertEqual([row["Type"] for row in parsed], [None, None, "x"])
        for differing in (["4", "-", "x"], ["4", "0", ""]):
            with self.subTest(differing=differing):
                content = _csv_bytes_4771([*rows, differing])
                self._assert_refused(content, "csv", "Type", "2, 3", accept_equal_repeats=True)

    def test_the_procurios_lists_hold_exactly_the_columns_that_map_row_reads(self):
        """A column that map_row reads but the list omits would be picked silently again."""
        dates = {"Datum van ondertekening", "Opzegdatum", "Ingangsdatum"}
        # The period and the amounts are only read for an active membership (#4934).
        cancelled = {}
        active = {
            "Opgezegd": "",
            "Einddatum": "",
            "Looptijd": "1 Maand",
            "Normale prijs (type)": "2,50",
            "Normale prijs (abonnement)": "2,50",
        }
        for validator, columns, variants in (
            (ProcuriosMandateValidator(), MANDATE_COLUMNS, ({},)),
            (ProcuriosMembershipValidator(), MEMBERSHIP_COLUMNS, (cancelled, active)),
        ):
            with self.subTest(type(validator).__name__):
                looked_up = set()
                for variant in variants:
                    row = _RecordingRow({c: "2024-01-01" if c in dates else "x" for c in columns})
                    row.update({c: value for c, value in variant.items() if c in columns})
                    validator.map_row(row, 1)
                    looked_up |= row.looked_up
                self.assertEqual(looked_up, columns)

    def test_mijnrood_and_vip_know_which_columns_they_read(self):
        for reads, read, unread in (
            (CSVDataValidator.reads_column, ("IBAN", " E-mailadres ", "Mollie CID"), ("Betaald", "Opmerking")),
            (VIPDataValidator.reads_column, ("ID", "nvv_relatie_nummer", "status"), ("groups", "extra")),
        ):
            for name in read:
                self.assertTrue(reads(name), msg=name)
            for name in unread:
                self.assertFalse(reads(name), msg=name)


class TestImportersRefuseRepeatedColumns4771(EnhancedTestCase):
    def _run_import_job(self, doctype, rows, extension="csv", **fields):
        """Run the background job on an unvalidated import: the check may not depend on the preview."""
        to_bytes = _csv_bytes_4771 if extension == "csv" else _xlsx_bytes_4771
        url = _create_import_file_4771(to_bytes(rows), extension)
        doc = frappe.get_doc({"doctype": doctype, "csv_file": url, **fields}).insert()
        frappe.get_module(doc.__module__).process_import_background(doc.name)
        doc.reload()
        return doc

    def _assert_import_refused(self, doc, column, positions):
        self.assertEqual(doc.import_status, "Failed", msg=doc.error_log)
        self.assertIn(f"'{column}' column occurs more than once (columns {positions})", doc.error_log)

    def test_mijnrood(self):
        self.expectErrorLog("CSV Import Background Job Failed")
        for extension in ("csv", "xlsx"):
            with self.subTest(extension):
                last_name = f"Dubbel{frappe.generate_hash(length=6)}"
                rows = [
                    ["Voornaam", "Achternaam", "IBAN", "iban"],
                    ["Jan", last_name, "NL91ABNA0417164300", "NL02ABNA0123456789"],
                ]
                doc = self._run_import_job("Mijnrood CSV Import", rows, extension, encoding="utf-8")
                self._assert_import_refused(doc, "IBAN", "3, 4")
                self.assertFalse(frappe.db.exists("Member", {"last_name": last_name}))

    def test_the_mijnrood_preview_shows_the_whole_message(self):
        """validate_import_file cuts the text off after 200 characters."""
        from verenigingen.verenigingen.doctype.mijnrood_csv_import.mijnrood_csv_import import (
            validate_import_file,
        )

        rows = [["Voornaam", "Achternaam", "IBAN", "IBAN"], ["Jan", "Berg", "a", "b"]]
        url = _create_import_file_4771(_csv_bytes_4771(rows), "csv")
        doc = frappe.get_doc({"doctype": "Mijnrood CSV Import", "csv_file": url, "encoding": "utf-8"}).insert()
        result = validate_import_file(doc.name)
        self.assertEqual(result["status"], "error")
        self.assertIn("'IBAN' column occurs more than once (columns 3, 4)", result["message"])
        self.assertTrue(result["message"].endswith("upload the file again."), msg=result["message"])

    def test_vip(self):
        self.expectErrorLog("VIP Import")
        for extension in ("csv", "xlsx"):
            with self.subTest(extension):
                suffix = frappe.generate_hash(length=8)
                members = [
                    self.create_test_member(
                        first_name="Vip", last_name=f"{n}{suffix}", email=f"{n}{suffix}@example.com"
                    )
                    for n in ("a", "b")
                ]
                rows = [
                    ["id", "nvv_relatie_nummer", "status", "nvv_relatie_nummer"],
                    [suffix, members[0].member_id, "available", members[1].member_id],
                ]
                doc = self._run_import_job("VIP Import", rows, extension, encoding="utf-8")
                self._assert_import_refused(doc, "nvv_relatie_nummer", "2, 4")
                self.assertFalse(frappe.db.exists("Volunteer", {"vip_user_id": suffix}))

    # The next tests show that each importer hands its own list to the parser: a column that it does
    # not read occurs twice with different values, and the job gets past reading the file. Member
    # Import has no such test, because it stores every column.

    def test_mijnrood_accepts_a_repeat_of_a_column_it_does_not_read(self):
        rows = [
            ["Voornaam", "Achternaam", "E-mailadres", "Opmerking", "Opmerking"],
            ["Jan", "Berg", "not-an-address", "a", "b"],
        ]
        doc = self._run_import_job("Mijnrood CSV Import", rows, encoding="utf-8")
        self.assertIn("Invalid email format", doc.error_log)

    def test_vip_accepts_a_repeat_of_a_column_it_does_not_read(self):
        from verenigingen.verenigingen.doctype.vip_import.vip_import import validate_import_file

        suffix = frappe.generate_hash(length=8)
        rows = [["id", "nvv_relatie_nummer", "groups", "groups"], [suffix, f"none{suffix}", "a", "b"]]
        doc = self._run_import_job("VIP Import", rows, encoding="utf-8")
        self.assertEqual(doc.members_not_found, 1, msg=doc.error_log)
        result = validate_import_file(doc.name)
        self.assertTrue(result["success"], msg=result)

    def test_procurios_mandates_accept_a_repeat_of_a_column_that_is_not_read(self):
        suffix = frappe.generate_hash(length=8)
        header = ["Mandaatnummer", "IBAN", "Rekeninghouder", "Debiteur ID", "Datum van ondertekening"]
        rows = [
            [*header, "Incassant", "Incassant"],
            [f"M{suffix}", "NL91ABNA0417164300", "J. Jansen", f"none{suffix}", "2024-01-01", "a", "b"],
        ]
        doc = self._run_import_job("Procurios Mandate Import", rows, csv_delimiter="Comma")
        self.assertEqual((doc.import_status, doc.mandates_skipped), ("Completed", 1), msg=doc.error_log)
        self.assertIn("no Member with procurios_id", doc.error_log)

    def test_procurios_memberships_accept_a_repeat_of_a_column_that_is_not_read(self):
        rows = [
            ["Id", "Type", "Debiteur Id", "Ingangsdatum", "Herkomst", "Herkomst"],
            ["7112", "Maandlid", "67017", "2024-01-01", "a", "b"],
        ]
        doc = self._run_import_job("Procurios Membership Import", rows, csv_delimiter="Comma")
        self.assertIn("Complete the membership-type mapping", doc.error_log)

    def test_member_import(self):
        last_name = f"Dubbel{frappe.generate_hash(length=6)}"
        rows = [
            ["Systeem ID", "Voornaam", "Volledige naam", "Bankrekening", "Bankrekening"],
            [last_name, "Jan", f"Jan {last_name}", "NL91ABNA0417164300", "NL02ABNA0123456789"],
        ]
        doc = self._run_import_job("Member Import", rows, csv_delimiter="Comma")
        self._assert_import_refused(doc, "Bankrekening", "4, 5")
        self.assertFalse(frappe.db.exists("Member", {"last_name": last_name}))

    def test_procurios_mandates(self):
        suffix = frappe.generate_hash(length=8)
        members = [self.create_test_member(procurios_id=f"{n}{suffix}") for n in ("a", "b")]
        rows = [
            ["Mandaatnummer", "IBAN", "Rekeninghouder", "Debiteur ID", "Datum van ondertekening", "Debiteur ID"],
            [f"M{suffix}", "NL91ABNA0417164300", "J. Jansen", f"a{suffix}", "2024-01-01", f"b{suffix}"],
        ]
        doc = self._run_import_job("Procurios Mandate Import", rows, csv_delimiter="Comma")
        self._assert_import_refused(doc, "Debiteur ID", "4, 6")
        self.assertFalse(
            frappe.db.exists("SEPA Mandate", {"member": ["in", [member.name for member in members]]})
        )

    def test_procurios_memberships_accept_the_two_equal_type_columns_of_the_real_export(self):
        header = ["Id", "Type", "Debiteur Id", "Ingangsdatum", "Type"]
        for second_type, expected in (("Maandlid", None), ("Jaarlid", "2, 5")):
            with self.subTest(second_type):
                rows = [header, ["7112", "Maandlid", "67017", "2024-01-01", second_type]]
                fields = {"csv_delimiter": "Comma"}
                doc = self._run_import_job("Procurios Membership Import", rows, **fields)
                if expected:
                    self._assert_import_refused(doc, "Type", expected)
                else:
                    # The file was read: the job stops at the next step, the type that is not mapped.
                    self.assertIn("Complete the membership-type mapping", doc.error_log)
