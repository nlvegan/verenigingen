# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt
"""Members who have left, according to the Lidmaatschapstype column of a MijnRood file (#4827).

Every test runs the real import job on a real file. Before the fix that job made no termination request for
anybody, and imported 'Opgezegd', 'Uitgeschreven' and 'Geschorst' as Active members.
"""

from unittest.mock import patch

import frappe
from frappe.utils import getdate, today

from verenigingen.services.termination import TerminationExecutionService
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.verenigingen.doctype.mijnrood_csv_import.mijnrood_csv_import import (
    MijnroodCSVImport,
    process_import_background,
)
from verenigingen.verenigingen.doctype.mijnrood_csv_import.test_mijnrood_csv_import_pipeline import (
    _BaseMijnroodPipelineTest,
)

MTR = "Membership Termination Request"


class _LeftMembersCase(_BaseMijnroodPipelineTest):
    def setUp(self):
        super().setUp()
        self._use_status_mapping({})  # the default table, whatever this site has configured

    def tearDown(self):
        frappe.db.rollback()
        for name in self._created_members:
            self._created_terminations += frappe.get_all(MTR, {"member": name}, pluck="name")
        super().tearDown()

    def _use_status_mapping(self, mapping):
        patcher = patch("verenigingen.mijnrood_sync.field_mapping._get_cached_mapping", return_value=mapping)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _file_row(self, text, number=None, **cells):
        number = number or f"L{frappe.generate_hash(length=9)}"
        return {
            "Lidnr.": number,
            "Voornaam": "Jan",
            "Achternaam": "Vertrokken",
            "E-mailadres": f"{number.lower()}@integrationtest.invalid",
            "Lidmaatschapstype": text,
            **cells,
        }

    def _import_rows(self, *rows):
        doc = self._make_import_doc(rows, create_volunteer_records=0, create_user_accounts=0)
        process_import_background(doc.name)
        doc.reload()
        for row in rows:
            name = frappe.db.get_value("Member", {"member_id": row["Lidnr."]})
            if name and name not in self._created_members:
                self._created_members.append(name)
        return doc

    def _imported_left_member(self, row):
        return frappe.db.get_value("Member", {"member_id": row["Lidnr."]}, ["name", "status"], as_dict=True)

    def _termination_requests_of(self, row):
        return frappe.get_all(
            MTR,
            filters={"member": self._imported_left_member(row).name},
            fields=["name", "termination_type", "status", "termination_date", "termination_reason"],
        )


class TestLeftMembersGetTheirTerminationType4827(_LeftMembersCase):
    def test_status_and_type_follow_the_sync_mapping(self):
        expected = {
            "Geroyeerd": ("Banned", "Disciplinary Action"),
            "expelled": ("Banned", "Disciplinary Action"),
            "Overleden": ("Deceased", "Deceased"),
            "OPGEZEGD": ("Quit", "Voluntary"),
            "Uitgeschreven": ("Quit", "Voluntary"),
            "terminated": ("Quit", "Voluntary"),
            "Geschorst": ("Suspended", "Policy Violation"),
        }
        for known_before in (False, True):
            rows = {text: self._file_row(text) for text in expected}
            if known_before:
                for row in rows.values():
                    self._make_member(member_id=row["Lidnr."], email=row["E-mailadres"], status="Active")
            doc = self._import_rows(*rows.values())
            self.assertEqual(doc.import_status, "Completed", msg=doc.error_log)
            self.assertNotIn("termination request", doc.import_summary)
            for text, (status, termination_type) in expected.items():
                with self.subTest(text, known_before=known_before):
                    self.assertEqual(self._imported_left_member(rows[text]).status, status)
                    (request,) = self._termination_requests_of(rows[text])
                    self.assertEqual(
                        (request.termination_type, request.status), (termination_type, "Approved")
                    )
                    self.assertEqual(request.termination_date, getdate(today()))
                    self.assertIn(doc.name, request.termination_reason)

    def test_members_who_have_not_left_get_no_request(self):
        rows = [self._file_row(text) for text in ("Lid", "Aspirant", "")]
        doc = self._import_rows(*rows)
        for row in rows:
            with self.subTest(row["Lidmaatschapstype"]):
                self.assertEqual(self._imported_left_member(row).status, "Active")
                self.assertEqual(self._termination_requests_of(row), [])
        self.assertNotIn("Lidmaatschapstype", doc.import_summary)

    def test_the_configured_mapping_decides(self):
        def entry(text, active, termination_type):
            return {"type_string": text, "is_active": active, "termination_type": termination_type}

        self._use_status_mapping(
            {
                4: entry("Geroyeerd", False, "Administrative"),
                5: entry("Overleden", False, ""),
                6: entry("Geschorst", True, ""),
            }
        )
        rows = [self._file_row(text) for text in ("Geroyeerd", "Overleden", "Geschorst", "Opgezegd")]
        expelled, deceased, suspended, not_in_table = rows
        doc = self._import_rows(*rows)
        self.assertEqual(self._termination_requests_of(expelled)[0].termination_type, "Administrative")
        self.assertEqual(self._termination_requests_of(deceased)[0].termination_type, "Administrative")
        self.assertEqual(self._termination_requests_of(suspended), [])
        # The import knows that this member left, but the table has no type for it
        self.assertEqual(self._termination_requests_of(not_in_table)[0].termination_type, "Administrative")
        self.assertIn(f"1 Lidmaatschapstype to check: Lidnr {not_in_table['Lidnr.']}", doc.import_summary)

    def test_an_unknown_text_is_reported(self):
        row = self._file_row("Geroyeerd (2024)")
        doc = self._import_rows(row)
        self.assertEqual(self._termination_requests_of(row), [])
        self.assertIn(f"1 Lidmaatschapstype to check: Lidnr {row['Lidnr.']}", doc.import_summary)
        self.assertIn(f"Lidnr {row['Lidnr.']}: 'Geroyeerd (2024)' is not known", doc.error_log)

    def test_a_second_import_of_the_file_makes_no_second_request(self):
        rows = [self._file_row("Geroyeerd"), self._file_row("Overleden")]
        self._import_rows(*rows)
        first = [self._termination_requests_of(row) for row in rows]
        doc = self._import_rows(*rows)
        self.assertEqual([self._termination_requests_of(row) for row in rows], first)
        self.assertEqual([len(requests) for requests in first], [1, 1])
        self.assertNotIn("termination request", doc.import_summary)

    def test_a_request_of_another_kind_is_reported_and_kept(self):
        row = self._file_row("Geroyeerd")
        member = self._make_member(member_id=row["Lidnr."], email=row["E-mailadres"], status="Active")
        request = self._make_voluntary_request(member.name)
        doc = self._import_rows(row)
        self.assertEqual([r.name for r in self._termination_requests_of(row)], [request])
        self.assertIn(
            f"1 member(s) without the right termination request: Lidnr {row['Lidnr.']}", doc.import_summary
        )
        self.assertIn(f"{request} says Voluntary, the file says Disciplinary Action", doc.error_log)

    def _make_voluntary_request(self, member):
        request = frappe.get_doc(
            {"doctype": MTR, "member": member, "termination_type": "Voluntary", "termination_reason": "x"}
        )
        return request.insert(ignore_permissions=True).name

    def test_a_request_from_before_a_rejoin_does_not_count(self):
        row = self._file_row("Geroyeerd")
        member = self._make_member(
            member_id=row["Lidnr."], email=row["E-mailadres"], status="Active", member_since="2024-01-01"
        )
        old = self._make_voluntary_request(member.name)
        frappe.db.set_value(MTR, old, {"status": "Executed", "termination_date": "2020-01-01"})
        self._import_rows(row)
        self.assertEqual(self._imported_left_member(row).status, "Banned")
        self.assertCountEqual(
            [r.termination_type for r in self._termination_requests_of(row)],
            ["Voluntary", "Disciplinary Action"],
        )

    def test_a_member_with_an_active_membership_can_be_terminated_afterwards(self):
        row = self._file_row("Geroyeerd", Contributiebedrag="25.00", Betaalperiode="Jaarlijks")
        member = self._make_member(member_id=row["Lidnr."], email=row["E-mailadres"], status="Active")
        membership = self.create_test_membership(member.name)
        # A commitment period refuses a request that staff make, but this member has left already
        frappe.db.set_value("Membership", membership.name, "commitment_end_date", "2099-01-01")
        self._import_rows(row)
        (request,) = self._termination_requests_of(row)
        self.assertEqual(self._imported_left_member(row).status, "Banned")
        self.assertEqual(frappe.db.get_value("Membership", membership.name, "status"), "Active")

        TerminationExecutionService().execute(frappe.get_doc(MTR, request.name))
        self.assertEqual(frappe.db.get_value(MTR, request.name, "status"), "Executed")
        self.assertNotEqual(frappe.db.get_value("Membership", membership.name, "status"), "Active")


class TestAFailedTerminationRequestIsReported4827(_LeftMembersCase):
    def _termination_fault(self, code, **kwargs):
        return driver_fault(
            code, frames={"_create_termination_record"}, match=f"INTO `tab{MTR}`", write_only=True, **kwargs
        )

    def test_the_member_is_imported_and_named(self):
        self.expectErrorLog("CSV Import - Termination Error")
        rows = [self._file_row("Geroyeerd"), self._file_row("Overleden"), self._file_row("Lid")]
        failed, made, broken = rows
        # The errors of other rows are written to the same field and may not replace the report
        related = MijnroodCSVImport._create_related_records_via_services

        def break_last_row(doc, member_name, row_data):
            if row_data["member_id"] == broken["Lidnr."]:
                raise ValueError("broken row")
            return related(doc, member_name, row_data)

        self.expectErrorLog("CSV Import Unexpected Error")
        with (
            patch.object(MijnroodCSVImport, "_create_related_records_via_services", break_last_row),
            self._termination_fault(1064) as fired,
        ):
            doc = self._import_rows(*rows)
        self.assertTrue(fired, "the fault never fired")
        self.assertIn("broken row", doc.error_log)
        self.assertEqual(doc.import_status, "Completed")
        self.assertEqual(self._imported_left_member(failed).status, "Banned")
        self.assertEqual(self._termination_requests_of(failed), [])
        self.assertEqual(len(self._termination_requests_of(made)), 1)
        self.assertIn(
            f"1 member(s) without the right termination request: Lidnr {failed['Lidnr.']}", doc.import_summary
        )
        self.assertIn(f"Lidnr {failed['Lidnr.']}: not created", doc.error_log)

        self._import_rows(failed)
        self.assertEqual(
            len(self._termination_requests_of(failed)), 1, "importing the file again must repair it"
        )

    def test_a_lock_error_stops_the_import(self):
        rows = [self._file_row("Geroyeerd (2024)"), self._file_row("Geroyeerd"), self._file_row("Lid")]
        for code in (1213, 1205):
            with self.subTest(code), self._termination_fault(code, rollback_sql="ROLLBACK") as fired:
                doc = self._import_rows(*rows)
                self.assertTrue(fired, "the fault never fired")
                self.assertEqual(doc.import_status, "Failed")
                self.assertIsNone(self._imported_left_member(rows[2]))
                self.assertIn(f"Lidnr {rows[0]['Lidnr.']}: 'Geroyeerd (2024)' is not known", doc.error_log)
