# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt
"""Members who have left, according to the Lidmaatschapstype column of a MijnRood file (#4827).

Every test runs the real import job on a real file, unless it says otherwise.
"""

import json
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime, today
from rq.timeouts import JobTimeoutException

from verenigingen.services.csv_import.open_member_records import what_is_open
from verenigingen.services.termination import TerminationAuditService, TerminationExecutionService
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.role_profile_helper import grant_matching_role_profiles
from verenigingen.tests.support.sepa_test_company import get_eur_test_company
from verenigingen.tests.support.verenigingen_settings import pin_setting
from verenigingen.verenigingen.doctype.mijnrood_csv_import.mijnrood_csv_import import (
    ImportRun,
    MijnroodCSVImport,
    process_import_background,
)
from verenigingen.verenigingen.doctype.mijnrood_csv_import.test_mijnrood_csv_import_pipeline import (
    _BaseMijnroodPipelineTest,
)

MTR = "Membership Termination Request"
SCHEDULE = "Membership Dues Schedule"
STATUS_OF_TEXT = {
    "Geroyeerd": "Banned",
    "expelled": "Banned",
    "Overleden": "Deceased",
    "OPGEZEGD": "Quit",
    "Uitgeschreven": "Quit",
    "terminated": "Quit",
    "Geschorst": "Suspended",
}


def _table_entry(text, active, termination_type):
    return {"type_string": text, "is_active": active, "termination_type": termination_type}


class _LeftMembersCase(_BaseMijnroodPipelineTest):
    def setUp(self):
        super().setUp()
        self._use_status_table({})  # the default table, whatever this site has configured
        self._use_own_import_settings()

    def tearDown(self):
        frappe.db.rollback()
        for name in self._created_members:
            self._created_terminations += frappe.get_all(MTR, {"member": name}, pluck="name")
        super().tearDown()

    def _use_status_table(self, table):
        patcher = patch("verenigingen.mijnrood_sync.field_mapping._get_cached_mapping", return_value=table)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _use_own_import_settings(self):
        """A clean site has none, and only a submit checks them: without them the job makes no membership."""
        membership_type = self.create_test_membership_type(amount=15.0)
        pin_setting(self, "default_membership_type", membership_type.name)
        pin_setting(self, "csv_annual_dues_schedule", membership_type.dues_schedule_template)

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

    def _address_cells(self):
        """A street of its own: the import links an Address that this site already has, and makes none."""
        street = f"Straat {frappe.generate_hash(length=9)}"
        return {"Adres": street, "Plaats": "Utrecht", "Postcode": "1234 AB"}

    def _import_rows(self, *rows, **options):
        doc = self._make_import_doc(
            rows, **{"create_volunteer_records": 0, "create_user_accounts": 0, **options}
        )
        process_import_background(doc.name, test_mode=bool(options.get("test_mode")))
        doc.reload()
        for row in rows:
            key = {"member_id": row["Lidnr."]} if row["Lidnr."] else {"email": row["E-mailadres"]}
            for name in frappe.get_all("Member", filters=key, pluck="name"):
                if name not in self._created_members:
                    self._created_members.append(name)
        return doc

    def _known_member(self, row, status="Active", **fields):
        member = self._make_member(member_id=row["Lidnr."], email=row["E-mailadres"], status="Active")
        # Straight into the database: the import must cope with what is stored, however it got there
        frappe.db.set_value("Member", member.name, {"status": status, **fields})
        return member

    def _known_member_with_membership(self, row, status="Active"):
        member = self._known_member(row)
        membership = self.create_test_membership(member.name)
        frappe.db.set_value("Member", member.name, "status", status)
        return member, membership

    def _user_of(self, member, enabled=1, roles=("Verenigingen Member",)):
        email = f"u{frappe.generate_hash(length=9)}1@integrationtest.invalid"
        self.create_test_user(email, roles=list(roles))
        frappe.db.set_value("User", email, "enabled", enabled)
        frappe.db.set_value("Member", member.name, "user", email)
        return email

    def _team_place_of(self, volunteer):
        # Its history job would change the volunteer in a live worker while the import runs
        with patch("frappe.enqueue"):
            return self.create_test_team_member(self.create_test_team().name, volunteer)

    def _name_of(self, row):
        return frappe.db.get_value("Member", {"member_id": row["Lidnr."]})

    def _employee_of(self, member):
        employee = frappe.get_doc(
            {
                "doctype": "Employee",
                "first_name": "Jan",
                "gender": "Other",
                "date_of_birth": "1980-01-01",
                "date_of_joining": "2020-01-01",
                "status": "Active",
                "company": get_eur_test_company(),
            }
        )
        employee.insert()
        frappe.db.set_value("Member", member.name, "employee", employee.name)
        return employee.name

    def _member_status(self, row):
        return frappe.db.get_value("Member", {"member_id": row["Lidnr."]}, "status")

    def _termination_requests_of(self, row):
        return frappe.get_all(
            MTR,
            filters={"member": frappe.db.get_value("Member", {"member_id": row["Lidnr."]})},
            fields=[
                "name",
                "termination_type",
                "status",
                "termination_date",
                "member_request_date",
                "termination_reason",
                "approved_by",
            ],
            order_by="creation",
        )

    def _make_stored_request(self, member, termination_type, status, **fields):
        request = frappe.get_doc(
            {
                "doctype": MTR,
                "member": member,
                "termination_type": termination_type,
                "termination_reason": "x",
            }
        )
        request.flags.skip_termination_validation = True
        request.insert(ignore_permissions=True)
        frappe.db.set_value(MTR, request.name, {"status": status, **fields})
        return request.name

    def assertOnlyNotInvoiced(self, doc, row, row_number):
        """The file has no amount column, so the one active member without a membership is reported (#4934)."""
        self.assertEqual(
            doc.error_log,
            "=== 1 member(s) for whom no invoices will be made ===\n"
            f"Lidnr {row['Lidnr.']}: Row {row_number}: the member has no active membership, "
            "and the file has no column Contributiebedrag",
        )

    def assertReported(self, doc, title, row, text):
        self.assertIn(f"{title}: Lidnr {row['Lidnr.']}", doc.import_summary)
        self.assertIn(f"Lidnr {row['Lidnr.']}: {text}", doc.error_log)


class TestStatusOfLeftMembers4827(_LeftMembersCase):
    def test_who_has_nothing_open_gets_the_status_and_no_request(self):
        for known_before in (False, True):
            # An expelled member who is known here needs an approval first
            texts = {t: s for t, s in STATUS_OF_TEXT.items() if not (known_before and s == "Banned")}
            rows = {text: self._file_row(text) for text in texts}
            if known_before:
                for row in rows.values():
                    self._known_member(row)
            doc = self._import_rows(*rows.values())
            self.assertEqual(doc.import_status, "Completed", msg=doc.error_log)
            banned = [row for text, row in rows.items() if texts[text] == "Banned"]
            for row in banned:
                self.assertReported(
                    doc,
                    f"{len(banned)} member(s) set to Banned",
                    banned[0],
                    "set to Banned without an approved expulsion request here. Check that this is right",
                )
                self.assertIn(f"Lidnr {row['Lidnr.']}: set to Banned without", doc.error_log)
            self.assertEqual(bool(doc.error_log), bool(banned))
            for text, status in texts.items():
                with self.subTest(text, known_before=known_before):
                    self.assertEqual(self._member_status(rows[text]), status)
                    self.assertEqual(self._termination_requests_of(rows[text]), [])

    def test_the_configured_table_decides_before_the_fixed_list(self):
        self._use_status_table(
            {
                1: _table_entry("Lid", False, "Non-payment"),
                4: _table_entry("Geroyeerd", False, "Administrative"),
                5: _table_entry("Overleden", False, ""),
                6: _table_entry("Geschorst", True, ""),
                7: _table_entry("Oud-lid", False, "Voluntary"),
                8: _table_entry("Weggestuurd", False, "Disciplinary Action"),
                9: _table_entry("Uitgeschreven", False, "Non-payment"),
                10: _table_entry("Donateur-lid", True, ""),
                11: _table_entry("Verdwenen", False, ""),
            }
        )
        expected = {
            "Lid": ("Quit", "Non-payment"),
            "Geroyeerd": ("Banned", "Administrative"),
            "Overleden": ("Deceased", "Deceased"),
            "Geschorst": ("Active", None),
            "oud-lid ": ("Quit", "Voluntary"),
            "Weggestuurd": ("Banned", "Disciplinary Action"),
            "Uitgeschreven": ("Quit", "Non-payment"),
            "Donateur-lid": ("Active", None),
            "Verdwenen": ("Quit", "Administrative"),
            "Opgezegd": ("Quit", "Voluntary"),  # not in the table
        }
        new = {text: self._file_row(text) for text in expected}
        with_membership = {text: self._file_row(text) for text in expected}
        for row in with_membership.values():
            self._known_member_with_membership(row)
        self._import_rows(*new.values(), *with_membership.values())
        for text, (status, termination_type) in expected.items():
            with self.subTest(text):
                self.assertEqual(self._member_status(new[text]), status)
                self.assertEqual(self._termination_requests_of(new[text]), [])
                requests = self._termination_requests_of(with_membership[text])
                self.assertEqual(
                    [r.termination_type for r in requests], [termination_type] if termination_type else []
                )

    def test_an_unknown_text_refuses_the_row(self):
        texts = ("Geroyeerd (2024)", "Lid?", "unknown", "nb", "?", "-", "n/a")
        new = [self._file_row(text) for text in texts]
        known = [self._file_row(text) for text in texts]
        for row in known:
            self._known_member(row, status="Quit")
        fine = self._file_row("Lid")
        doc = self._import_rows(*new, *known, fine)
        self.assertEqual(doc.import_status, "Completed", msg=doc.error_log)
        self.assertEqual((doc.members_created, doc.members_updated), (1, 0))
        self.assertEqual(doc.members_skipped, 14)
        self.assertEqual(self._member_status(fine), "Active")
        self.assertIn(f"14 row(s) not imported: Lidnr {new[0]['Lidnr.']}, Lidnr", doc.import_summary)
        for text, new_row, known_row in zip(texts, new, known):
            with self.subTest(text):
                self.assertIsNone(self._member_status(new_row))
                stored = frappe.db.get_value(
                    "Member", {"member_id": known_row["Lidnr."]}, ["status", "last_name"]
                )
                self.assertEqual(stored[0], "Quit")
                self.assertNotEqual(stored[1], "Vertrokken")
                for row in (new_row, known_row):
                    self.assertIn(
                        f"Lidnr {row['Lidnr.']}: Lidmaatschapstype '{text}' is not known: add it to the status table in MijnRood Sync Settings, or correct the file",
                        doc.error_log,
                    )

    def test_the_summary_names_at_most_twenty_members(self):
        rows = [self._file_row("onbekend") for _number in range(22)]
        doc = self._import_rows(*rows)
        self.assertIn("22 row(s) not imported", doc.import_summary)
        self.assertIn(f"Lidnr {rows[19]['Lidnr.']} and 2 more (see Error Log)", doc.import_summary)
        self.assertNotIn(rows[20]["Lidnr."], doc.import_summary)
        self.assertIn(rows[21]["Lidnr."], doc.error_log)

    def test_an_empty_cell_keeps_the_status_of_a_known_member(self):
        new, quit_member, banned = (self._file_row("") for _member in range(3))
        self._known_member(quit_member, status="Quit")
        self._known_member(banned, status="Banned")
        doc = self._import_rows(new, quit_member, banned)
        self.assertEqual(
            [self._member_status(row) for row in (new, quit_member, banned)], ["Active", "Quit", "Banned"]
        )
        self.assertOnlyNotInvoiced(doc, new, 2)

    def test_the_name_of_a_membership_type_is_an_active_member(self):
        row = self._file_row(self.create_test_membership_type().name)
        doc = self._import_rows(row)
        self.assertEqual(self._member_status(row), "Active", msg=doc.error_log)

    def test_a_stricter_status_is_kept_and_reported(self):
        cases = [
            ("Banned", "Opgezegd"),
            ("Banned", "Lid"),
            ("Banned", "Geschorst"),
            ("Deceased", "Geroyeerd"),
            ("Deceased", "Lid"),
            ("Suspended", "Lid"),
            ("Quit", "Geschorst"),
        ]
        rows = [self._file_row(text) for _status, text in cases]
        for row, (status, _text) in zip(rows, cases):
            self._known_member(row, status=status)
        doc = self._import_rows(*rows)
        self.assertEqual(doc.members_updated, len(cases))
        for row, (status, text) in zip(rows, cases):
            with self.subTest(status, text=text):
                self.assertEqual(self._member_status(row), status)
                self.assertEqual(self._termination_requests_of(row), [])
                self.assertIn(f"Lidnr {row['Lidnr.']}: stays {status}, the file says '{text}'", doc.error_log)
        self.assertReported(
            doc, "7 member(s) whose status was not changed", rows[0], "stays Banned, the file says 'Opgezegd'"
        )

    def test_a_stricter_status_from_the_file_is_used(self):
        cases = [
            ("Quit", "Geroyeerd", "Banned"),
            ("Suspended", "Opgezegd", "Quit"),
            ("Banned", "Overleden", "Deceased"),
        ]
        rows = [self._file_row(text) for _old, text, _new in cases]
        for row, (old, _text, _new) in zip(rows, cases):
            self._known_member(row, status=old)
        doc = self._import_rows(*rows)
        self.assertEqual([self._member_status(row) for row in rows], [new for _old, _text, new in cases])
        self.assertReported(
            doc,
            "1 member(s) set to Banned",
            rows[0],
            "set to Banned without an approved expulsion request here. Check that this is right",
        )

    def test_the_table_decides_who_is_an_aspirant(self):
        texts = {"Aspirant": 1, "Aspirant-lid": 1, "Donateur-lid": 0, "Lid": 0}
        self._use_status_table({n: _table_entry(text, True, "") for n, text in enumerate(texts)})
        rows = {text: self._file_row(text) for text in texts}
        self._import_rows(*rows.values())
        for text, is_aspirant in texts.items():
            with self.subTest(text):
                self.assertEqual(
                    frappe.db.get_value(
                        "Member", {"member_id": rows[text]["Lidnr."]}, ["status", "is_aspirant"]
                    ),
                    ("Active", is_aspirant),
                )

    def test_who_joined_again_is_active_and_staff_hears_what_to_check(self):
        again = self._file_row("Lid", Contributiebedrag="25.00", Betaalperiode="Jaarlijks")
        bare = self._file_row("Lid")
        user = self._user_of(self._known_member(again, "Quit"), enabled=0)
        self._known_member(bare, "Quit")
        doc = self._import_rows(again)
        self.assertEqual(self._member_status(again), "Active")
        member = frappe.db.get_value("Member", {"member_id": again["Lidnr."]})
        membership = frappe.db.get_value("Membership", {"member": member, "docstatus": 1})
        schedule = frappe.db.get_value(SCHEDULE, {"member": member})
        self.assertTrue(membership and schedule)
        self.assertReported(
            doc,
            "1 member(s) active again after leaving",
            again,
            f"was Quit, is Active now. Check Membership {membership}, {SCHEDULE} {schedule}. "
            f"Missing: an active SEPA mandate, an enabled user account ({user} is disabled)",
        )
        doc = self._import_rows(bare)
        self.assertIn(
            f"Lidnr {bare['Lidnr.']}: was Quit, is Active now. Missing: an active membership, "
            "an active dues schedule, an active SEPA mandate, an enabled user account",
            doc.error_log,
        )

    def test_an_expelled_member_who_had_left_voluntarily_is_reported(self):
        voluntary, disciplinary = self._file_row("Geroyeerd"), self._file_row("Geroyeerd")
        old = self._make_stored_request(self._known_member(voluntary, "Quit").name, "Voluntary", "Executed")
        self._make_stored_request(
            self._known_member(disciplinary, "Quit").name, "Disciplinary Action", "Executed"
        )
        doc = self._import_rows(voluntary, disciplinary)
        self.assertEqual([self._member_status(r) for r in (voluntary, disciplinary)], ["Banned", "Banned"])
        self.assertEqual(len(self._termination_requests_of(voluntary)), 1)
        self.assertReported(
            doc,
            "1 termination(s) to check",
            voluntary,
            f"{old} says Voluntary, the file says Disciplinary Action",
        )
        self.assertIn(f"Lidnr {voluntary['Lidnr.']}: set to Banned without an approved", doc.error_log)
        self.assertIn(f"Lidnr {disciplinary['Lidnr.']}: set to Banned after TERM-REQ", doc.error_log)


class TestSameEmailOtherNumber4827(_LeftMembersCase):
    def test_a_row_with_the_address_of_another_member_is_refused(self):
        row = self._file_row("Opgezegd")
        other = self._make_member(member_id="K" + row["Lidnr."], email=row["E-mailadres"], status="Active")
        row["E-mailadres"] = row["E-mailadres"].upper()
        doc = self._import_rows(row)
        self.assertIsNone(self._member_status(row))
        self.assertEqual(
            frappe.db.get_value("Member", other.name, ["member_id", "status"]), (other.member_id, "Active")
        )
        self.assertReported(
            doc,
            "1 row(s) not imported",
            row,
            f"the e-mail address is that of Lidnr {other.member_id}: check which member this is",
        )

    def test_two_rows_with_one_address_are_not_merged(self):
        active = self._file_row("Lid")
        left = self._file_row("Overleden", **{"E-mailadres": active["E-mailadres"]})
        for _import in range(2):
            doc = self._import_rows(active, left)
            self.assertEqual(self._member_status(active), "Active")
            self.assertIsNone(self._member_status(left))
            self.assertIn(f"1 row(s) not imported: Lidnr {left['Lidnr.']}", doc.import_summary)

    def test_a_known_member_does_not_get_the_address_of_another(self):
        first, second = self._file_row("Lid"), self._file_row("Lid")
        self._known_member(first)
        self._known_member(second)
        own_address = second["E-mailadres"]
        second["E-mailadres"] = first["E-mailadres"]
        self._import_rows(second)
        self.assertEqual(frappe.db.get_value("Member", {"member_id": second["Lidnr."]}, "email"), own_address)

    def test_members_who_already_share_an_address_are_updated(self):
        first, second = self._file_row("Lid"), self._file_row("Opgezegd")
        second["E-mailadres"] = first["E-mailadres"]
        self._known_member(first)
        self._known_member(second)
        doc = self._import_rows(first, second)
        self.assertEqual(doc.members_updated, 2, msg=doc.error_log)
        self.assertEqual([self._member_status(r) for r in (first, second)], ["Active", "Quit"])

    def test_a_member_without_a_number_is_found_by_address(self):
        row = self._file_row("Opgezegd")
        member = self._make_member(email=row["E-mailadres"], status="Active")
        frappe.db.set_value("Member", member.name, "member_id", None)
        self._import_rows(row)
        self.assertEqual(
            frappe.db.get_value("Member", member.name, ["member_id", "status"]), (row["Lidnr."], "Quit")
        )

    def test_a_row_without_a_number_never_changes_a_member_who_has_one(self):
        row = self._file_row("Overleden")
        member = self._known_member(row)
        before = frappe.db.get_value("Member", member.name, ["last_name", "status"])
        row["Lidnr."] = ""
        doc = self._import_rows(row)
        self.assertEqual(frappe.db.get_value("Member", member.name, ["last_name", "status"]), before)
        self.assertEqual(frappe.db.count("Member", {"email": row["E-mailadres"]}), 1)
        self.assertIn("1 row(s) not imported: Row 2", doc.import_summary)
        self.assertIn(
            f"Row 2: the row has no Lidnr, and its e-mail address is that of Lidnr {member.member_id}: "
            "check which member this is",
            doc.error_log,
        )

    def test_a_row_without_a_number_and_an_address_of_two_members_is_refused(self):
        row = self._file_row("Opgezegd")
        members = [self._make_member(email=row["E-mailadres"], status="Active").name for _member in range(2)]
        frappe.db.set_value("Member", {"name": ["in", members]}, "member_id", None)
        row["Lidnr."] = ""
        doc = self._import_rows(row)
        self.assertEqual(
            frappe.get_all("Member", {"email": row["E-mailadres"]}, pluck="status"), ["Active", "Active"]
        )
        self.assertIn(
            "Row 2: the row has no Lidnr, and 2 members have its e-mail address: check which member this is",
            doc.error_log,
        )

    def test_a_row_without_a_number_finds_the_one_member_without_a_number(self):
        row = self._file_row("Opgezegd")
        member = self._make_member(email=row["E-mailadres"], status="Active")
        frappe.db.set_value("Member", member.name, "member_id", None)
        row["Lidnr."] = ""
        doc = self._import_rows(row)
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit", msg=doc.error_log)


class TestSameNumberTwice4827(_LeftMembersCase):
    def test_different_statuses_refuse_all_rows_of_that_number(self):
        fine = self._file_row("Lid")
        pairs = [("Lid", "Geroyeerd"), ("Opgezegd", "Lid"), ("", "Opgezegd"), ("Lid", "onbekend")]
        rows = []
        for texts in pairs:
            first = self._file_row(texts[0])
            self._known_member(first, "Suspended")
            rows += [first, {**first, "Lidmaatschapstype": texts[1]}]
        doc = self._import_rows(*rows, fine)
        self.assertEqual((doc.members_created, doc.members_updated, doc.members_skipped), (1, 0, 8))
        for texts, row in zip(pairs, rows[::2]):
            with self.subTest(texts):
                self.assertEqual(self._member_status(row), "Suspended")
                self.assertEqual(self._termination_requests_of(row), [])
                self.assertIn(
                    f"Lidnr {row['Lidnr.']}: the file has this Lidnr more than once, with different "
                    f"statuses ('{texts[0]}', '{texts[1]}'): correct the file",
                    doc.error_log,
                )

    def test_the_whole_file_is_checked_in_test_mode_too(self):
        first = self._file_row("Lid")
        others = [self._file_row("Lid") for _row in range(25)]
        doc = self._import_rows(first, *others, {**first, "Lidmaatschapstype": "Opgezegd"}, test_mode=1)
        self.assertEqual((doc.members_created, doc.members_skipped), (24, 1), msg=doc.error_log)
        self.assertIsNone(self._member_status(first))
        self.assertIn(f"Lidnr {first['Lidnr.']}: the file has this Lidnr more than once", doc.error_log)

    def test_the_same_status_is_imported_once(self):
        row = self._file_row("Opgezegd")
        self._known_member_with_membership(row)
        # The same number and the same meaning, written differently
        twice = {**row, "Lidnr.": row["Lidnr."].lower(), "Lidmaatschapstype": "uitgeschreven"}
        doc = self._import_rows(row, twice)
        self.assertEqual((doc.members_updated, doc.members_skipped), (1, 1), msg=doc.error_log)
        self.assertEqual(self._member_status(row), "Quit")
        self.assertEqual(len(self._termination_requests_of(row)), 1)
        self.assertIn(
            "this Lidnr is in the file more than once; only row 2 counts: correct the file", doc.error_log
        )


class TestLeftMembersWithSomethingOpen4827(_LeftMembersCase):
    def test_one_approved_request_for_an_ordinary_leaving(self):
        expected = {"Opgezegd": ("Quit", "Voluntary"), "Overleden": ("Deceased", "Deceased")}
        rows = {text: self._file_row(text) for text in expected}
        for row in rows.values():
            self._known_member_with_membership(row)
        doc = self._import_rows(*rows.values())
        for text, (status, termination_type) in expected.items():
            with self.subTest(text):
                self.assertEqual(self._member_status(rows[text]), status)
                (request,) = self._termination_requests_of(rows[text])
                self.assertEqual((request.termination_type, request.status), (termination_type, "Approved"))
                self.assertEqual(str(request.termination_date), today())
                self.assertEqual(str(request.member_request_date), today())
                self.assertIn(doc.name, request.termination_reason)
                self.assertIn(f"Lidnr {rows[text]['Lidnr.']}: {request.name} (Approved)", doc.error_log)
        self.assertIn("2 termination request(s) to finish", doc.import_summary)

        before = [self._termination_requests_of(row) for row in rows.values()]
        self._import_rows(*rows.values())
        self.assertEqual([self._termination_requests_of(row) for row in rows.values()], before)

    def test_what_counts_as_open(self):
        def membership(row, status):
            _member, doc = self._known_member_with_membership(row, status="Quit")
            frappe.db.set_value(SCHEDULE, {"member": _member.name}, "status", "Cancelled")
            frappe.db.set_value("Membership", doc.name, "status", status)

        def schedule(row, status):
            member, doc = self._known_member_with_membership(row, status="Quit")
            frappe.db.set_value("Membership", doc.name, "status", "Expired")
            if not frappe.db.exists(SCHEDULE, {"member": member.name}):
                self.create_test_dues_schedule(member.name, membership_type=doc.membership_type)
            frappe.db.set_value(SCHEDULE, {"member": member.name}, "status", status)

        def mandate(row, status):
            doc = self.create_test_sepa_mandate(self._known_member(row).name)
            frappe.db.set_value("SEPA Mandate", doc.name, "status", status)
            frappe.db.set_value("Member", doc.member, "status", "Quit")

        def volunteer(row, status):
            doc = self.create_test_volunteer(self._known_member(row).name)
            frappe.db.set_value("Volunteer", doc.name, "status", status)
            frappe.db.set_value("Member", doc.member, "status", "Quit")
            return doc

        def team_place(row, is_active):
            doc = volunteer(row, "Inactive")
            place = self._team_place_of(doc.name)
            frappe.db.set_value("Team Member", place.name, "is_active", is_active)

        def board_seat(row, is_active):
            seat = self.create_test_board_member(self.create_test_chapter().name)
            frappe.db.set_value("Chapter Board Member", {"volunteer": seat.volunteer}, "is_active", is_active)
            frappe.db.set_value("Volunteer", seat.volunteer, "status", "Inactive")
            frappe.db.set_value("User", seat.user, "enabled", 0)
            frappe.db.set_value(
                "Member",
                seat.member,
                {"member_id": row["Lidnr."], "email": row["E-mailadres"], "status": "Quit"},
            )

        def account(row, enabled):
            self._user_of(self._known_member(row, "Quit"), enabled=enabled)

        # The member is Quit already: a run that stopped halfway must be repaired by the next one
        cases = [
            (membership, "Active", 1),
            (membership, "Pending", 1),
            (membership, "Inactive", 1),
            (membership, "Expired", 0),
            (membership, "Cancelled", 0),
            (schedule, "Active", 1),
            (schedule, "Paused", 1),
            (schedule, "Grace Period", 1),
            (schedule, "Suspended", 1),
            (schedule, "Payment Plan Active", 1),
            (schedule, "Cancelled", 0),
            (mandate, "Active", 1),
            (mandate, "Suspended", 1),
            (mandate, "Draft", 1),
            (mandate, "Cancelled", 0),
            (mandate, "Expired", 0),
            (volunteer, "Active", 1),
            (volunteer, "Onboarding", 1),
            (volunteer, "New", 1),
            (volunteer, "Inactive", 0),
            (volunteer, "Retired", 0),
            (team_place, 1, 1),
            (team_place, 0, 0),
            (board_seat, 1, 1),
            (board_seat, 0, 0),
            (account, 1, 1),
            (account, 0, 0),
        ]
        rows = [self._file_row("Opgezegd") for _case in cases]
        for row, (make, status, _count) in zip(rows, cases):
            make(row, status)
        self._import_rows(*rows)
        for row, (make, status, count) in zip(rows, cases):
            with self.subTest(make.__name__, status=status):
                self.assertEqual(len(self._termination_requests_of(row)), count)

    def test_the_report_names_what_executing_does_not_end(self):
        row = self._file_row("Opgezegd")
        member, membership = self._known_member_with_membership(row)
        frappe.db.set_value(SCHEDULE, {"member": member.name}, {"status": "Paused", "membership": None})
        suspended = self.create_test_sepa_mandate(member.name).name
        frappe.db.set_value("SEPA Mandate", suspended, "status", "Suspended")
        self.create_test_sepa_mandate(member.name)
        volunteer = self.create_test_volunteer(member.name).name
        self._team_place_of(volunteer)
        user = self._user_of(member)
        kinds = {item.doctype for item in what_is_open(member.name)}
        self.assertEqual(kinds, {"Membership", SCHEDULE, "SEPA Mandate", "Volunteer", "Team Member", "User"})
        schedule = frappe.db.get_value(SCHEDULE, {"member": member.name, "status": "Paused"})

        doc = self._import_rows(row)
        (request,) = self._termination_requests_of(row)
        by_hand = f"{SCHEDULE} {schedule}, SEPA Mandate {suspended}"
        self.assertIn(
            f"Lidnr {row['Lidnr.']}: {request.name} (Approved). Execute it. "
            f"It does not end these, end them by hand: {by_hand}",
            doc.error_log,
        )

        TerminationExecutionService().execute(frappe.get_doc(MTR, request.name))
        self.assertEqual({item.name for item in what_is_open(member.name)}, {schedule, suspended})
        self.assertEqual(frappe.db.get_value("Membership", membership.name, "status"), "Cancelled")
        self.assertEqual(frappe.db.get_value("User", user, "enabled"), 0)

        doc = self._import_rows(row)
        self.assertEqual(len(self._termination_requests_of(row)), 1)
        self.assertReported(
            doc,
            "1 termination(s) to check",
            row,
            f"still open after {request.name}: {by_hand}. End these by hand",
        )

    def test_a_schedule_that_ends_with_its_membership_is_not_for_staff(self):
        row = self._file_row("Opgezegd")
        member, membership = self._known_member_with_membership(row)
        frappe.db.set_value(
            SCHEDULE, {"member": member.name}, {"status": "Paused", "membership": membership.name}
        )
        doc = self._import_rows(row)
        (request,) = self._termination_requests_of(row)
        self.assertNotIn("by hand", doc.error_log)
        TerminationExecutionService().execute(frappe.get_doc(MTR, request.name))
        self.assertEqual(what_is_open(member.name), [])

    def test_a_staff_account_is_for_staff_to_disable(self):
        row = self._file_row("Opgezegd")
        user = self._user_of(self._known_member(row), roles=("System Manager",))
        doc = self._import_rows(row)
        self.assertEqual(len(self._termination_requests_of(row)), 1)
        self.assertIn(f"end them by hand: User {user}", doc.error_log)

    def test_a_mandate_that_is_switched_off_is_for_staff_to_end(self):
        row = self._file_row("Opgezegd")
        mandate = self.create_test_sepa_mandate(self._known_member(row).name).name
        frappe.db.set_value("SEPA Mandate", mandate, {"status": "Active", "is_active": 0})
        doc = self._import_rows(row)
        (request,) = self._termination_requests_of(row)
        self.assertIn(f"end them by hand: SEPA Mandate {mandate}", doc.error_log)
        TerminationExecutionService().execute(frappe.get_doc(MTR, request.name))
        self.assertEqual([item.name for item in what_is_open(self._name_of(row))], [mandate])

    def test_a_chapter_or_employee_record_alone_is_for_staff_to_end(self):
        expected = {"Opgezegd": "Quit", "Overleden": "Deceased", "Geroyeerd": "Banned"}
        chapter = self.create_test_chapter().name
        rows, employees = {}, {}
        for text, status in expected.items():
            rows[text] = self._file_row(text)
            member = self._known_member(rows[text], "Quit" if status == "Banned" else "Active")
            self.add_member_to_test_chapter(member.name, chapter)
            employees[text] = self._employee_of(member)
        # An employee can also be known only by the account of the member
        by_account = self._name_of(rows["Overleden"])
        user = self._user_of(frappe.get_doc("Member", by_account), enabled=0)
        frappe.db.set_value("Member", by_account, "employee", None)
        frappe.db.set_value("Employee", employees["Overleden"], {"user_id": user, "status": "On Leave"})
        doc = self._import_rows(*rows.values())
        for text, status in expected.items():
            with self.subTest(text):
                self.assertEqual(self._member_status(rows[text]), status)
                self.assertEqual(self._termination_requests_of(rows[text]), [])
                self.assertIn(
                    f"Lidnr {rows[text]['Lidnr.']}: {status}, but still there: Chapter membership in "
                    f"{chapter}, Employee {employees[text]}. End these by hand",
                    doc.error_log,
                )
        self.assertIn("3 member(s) who left with a chapter membership or employee record", doc.import_summary)

    def test_a_request_that_ends_the_chapter_membership_leaves_nothing_for_staff(self):
        row = self._file_row("Opgezegd")
        member, _membership = self._known_member_with_membership(row)
        self.add_member_to_test_chapter(member.name, self.create_test_chapter().name)
        for _request in ("made now", "made before"):
            doc = self._import_rows(row)
            self.assertEqual(len(self._termination_requests_of(row)), 1)
            self.assertNotIn("Chapter membership", doc.error_log)

    def test_who_keeps_the_status_or_left_the_chapter_before_is_not_reported(self):
        expelled, suspended, left = (self._file_row(t) for t in ("Geroyeerd", "Geschorst", "Opgezegd"))
        chapter = self.create_test_chapter().name
        for row in (expelled, suspended, left):
            self.add_member_to_test_chapter(self._known_member(row, "Active").name, chapter)
        frappe.db.set_value("Chapter Member", {"member": self._name_of(left)}, "enabled", 0)
        doc = self._import_rows(expelled, suspended, left)
        self.assertNotIn("Chapter membership", doc.error_log)

    def test_who_has_left_is_not_put_in_the_chapter_of_the_file(self):
        """Otherwise they get a disabled place there, with a chapter history that is still Active."""
        chapter = self.create_test_chapter().name
        new, known, current = (self._file_row(t, Groep=chapter) for t in ("Opgezegd", "Opgezegd", "Lid"))
        self._known_member(known, "Quit")
        doc = self._import_rows(new, known, current)
        self.assertOnlyNotInvoiced(doc, current, 4)
        self.assertEqual(
            frappe.get_all("Chapter Member", {"parent": chapter}, pluck="member"), [self._name_of(current)]
        )
        self.assertEqual(
            frappe.get_all("Chapter Membership History", {"chapter_name": chapter}, pluck="parent"),
            [self._name_of(current)],
        )

    def test_a_request_that_leaves_mandates_and_board_seats_alone_says_so(self):
        row = self._file_row("Opgezegd")
        member = self._known_member(row)
        mandate = self.create_test_sepa_mandate(member.name).name
        self._make_stored_request(member.name, "Voluntary", "Approved", cancel_sepa_mandates=0)
        board_row = self._file_row("Opgezegd")
        seat = self.create_test_board_member(self.create_test_chapter().name)
        frappe.db.set_value(
            "Member", seat.member, {"member_id": board_row["Lidnr."], "email": board_row["E-mailadres"]}
        )
        self._make_stored_request(seat.member, "Voluntary", "Approved", end_board_positions=0)
        doc = self._import_rows(row, board_row)
        self.assertIn(f"end them by hand: SEPA Mandate {mandate}", doc.error_log)
        self.assertIn(f"end them by hand: Board seat in {seat.chapter}", doc.error_log)

    def test_who_has_left_but_keeps_the_status_for_now_is_not_reported_as_not_invoiced(self):
        """The termination still has to be done; a membership is not what staff has to make (#4934)."""
        row = self._file_row("Geroyeerd")
        self._user_of(self._known_member(row))
        doc = self._import_rows(row)
        self.assertEqual(self._member_status(row), "Active")
        self.assertIn("1 termination request(s) to finish", doc.import_summary)
        self.assertNotIn("no invoices", doc.error_log + doc.import_summary)

    def test_an_expulsion_waits_for_approval(self):
        row = self._file_row("Geroyeerd", Contributiebedrag="25.00", Betaalperiode="Jaarlijks")
        row["Geboortedatum"] = "1980-01-01"
        member, membership = self._known_member_with_membership(row)
        current = {**self._file_row("Lid"), "Contributiebedrag": "", "Betaalperiode": ""}
        current["Geboortedatum"] = "1980-01-01"
        doc = self._import_rows(row, current, create_volunteer_records=1)
        current_member = frappe.db.get_value("Member", {"member_id": current["Lidnr."]})
        self._created_volunteers += frappe.get_all("Volunteer", {"member": current_member}, pluck="name")
        self.assertTrue(self._created_volunteers, "the import makes volunteers of current members")
        (request,) = self._termination_requests_of(row)
        self.assertEqual((request.termination_type, request.status), ("Disciplinary Action", "Pending"))
        self.assertFalse(request.approved_by)
        self.assertReported(doc, "1 termination request(s) to finish", row, f"{request.name} (Pending)")
        # A request for somebody who is Banned already cannot be approved, so the status waits too
        self.assertEqual(self._member_status(row), "Active")
        self.assertIn("stays Active until", doc.error_log)
        self.assertFalse(frappe.db.exists("Volunteer", {"member": member.name}))

        self._import_rows(row)
        self.assertEqual(len(self._termination_requests_of(row)), 1)

        self._approve_and_execute(request.name)
        self.assertNotEqual(frappe.db.get_value("Membership", membership.name, "status"), "Active")
        doc = self._import_rows(row)
        self.assertEqual(self._member_status(row), "Banned")
        self.assertEqual(len(self._termination_requests_of(row)), 1)
        self.assertReported(doc, "1 member(s) set to Banned", row, f"set to Banned after {request.name}")
        self.assertNotIn("without an approved", doc.error_log)

        doc = self._import_rows(row)
        self.assertFalse(doc.error_log, "only an import that sets Banned reports it")

    def _approve_and_execute(self, name):
        request = frappe.get_doc(MTR, name)
        request.disciplinary_documentation = "minutes"
        request.secondary_approver = "Administrator"
        request.save()
        request.approve_request("approved")
        self.assertEqual(request.status, "Approved")
        TerminationExecutionService().execute(frappe.get_doc(MTR, name))

    def test_an_expelled_member_with_only_a_mandate_gets_no_new_membership(self):
        row = self._file_row("Geroyeerd", Contributiebedrag="25.00", Betaalperiode="Jaarlijks")
        member = self._known_member(row)
        self.create_test_sepa_mandate(member.name)
        self._import_rows(row)
        self.assertEqual([r.status for r in self._termination_requests_of(row)], ["Pending"])
        self.assertFalse(frappe.db.exists("Membership", {"member": member.name}))

    def test_a_current_member_with_nothing_open_waits_for_approval_too(self):
        rows = {status: self._file_row("Geroyeerd") for status in ("Active", "Suspended", "Pending")}
        for status, row in rows.items():
            self._known_member(row, status)
        doc = self._import_rows(*rows.values(), create_volunteer_records=1)
        for status, row in rows.items():
            with self.subTest(status):
                self.assertEqual(self._member_status(row), status)
                (request,) = self._termination_requests_of(row)
                self.assertEqual(
                    (request.status, request.termination_type), ("Pending", "Disciplinary Action")
                )
                self.assertIn(f"The member stays {status} until then", doc.error_log)

    def test_an_expulsion_with_an_unfinished_request_of_any_type(self):
        cases = [
            (kind, status, membership)
            for kind in ("Voluntary", "Disciplinary Action")
            for status in ("Draft", "Pending", "Approved")
            for membership in (True, False)
        ]
        rows, names = [], []
        for kind, status, membership in cases:
            row = self._file_row("Geroyeerd")
            member = self._known_member_with_membership(row)[0] if membership else self._known_member(row)
            rows.append(row)
            names.append(self._make_stored_request(member.name, kind, status))
        doc = self._import_rows(*rows)
        for case, row, name in zip(cases, rows, names):
            with self.subTest(case):
                self.assertEqual(self._member_status(row), "Active")
                self.assertEqual([r.name for r in self._termination_requests_of(row)], [name])
                self.assertIn(f"Lidnr {row['Lidnr.']}: {name} ({case[1]})", doc.error_log)

    def test_an_expulsion_after_an_executed_request(self):
        row = self._file_row("Geroyeerd")
        member, _membership = self._known_member_with_membership(row)
        old = self._make_stored_request(
            member.name, "Voluntary", "Executed", execution_date=add_to_date(now_datetime(), minutes=5)
        )
        doc = self._import_rows(row)
        self.assertEqual(self._member_status(row), "Active")
        self.assertEqual([r.name for r in self._termination_requests_of(row)], [old])
        self.assertIn(f"Lidnr {row['Lidnr.']}: still open after {old}: Membership", doc.error_log)
        self.assertIn("The member stays Active", doc.error_log)

    def test_an_expelled_member_who_had_left_here_keeps_the_status_while_something_is_open(self):
        rows = {status: self._file_row("Geroyeerd") for status in ("Banned", "Quit")}
        for status, row in rows.items():
            _member, membership = self._known_member_with_membership(row, status=status)
        doc = self._import_rows(*rows.values())
        for status, row in rows.items():
            self.assertEqual(self._member_status(row), status)
            # A request for somebody who has left cannot be approved, so there is none
            self.assertEqual(self._termination_requests_of(row), [])
            self.assertIn(
                f"Lidnr {row['Lidnr.']}: stays {status}, the file says 'Geroyeerd'. "
                "End these by hand, then import again: Membership",
                doc.error_log,
            )
        self.assertIn("2 termination(s) to check", doc.import_summary)

        frappe.db.set_value("Membership", membership.name, "status", "Cancelled")
        frappe.db.set_value(SCHEDULE, {"member": membership.member}, "status", "Cancelled")
        self._import_rows(rows["Quit"])
        self.assertEqual(self._member_status(rows["Quit"]), "Banned")

    def test_a_request_for_who_has_left_can_be_closed_but_not_approved(self):
        """Why the import makes no expulsion request for them, and what its report tells staff to do."""
        member = self._known_member(self._file_row("Geroyeerd"), "Quit")
        for status in ("Draft", "Pending"):
            with self.subTest(status):
                names = [
                    self._make_stored_request(member.name, "Disciplinary Action", status) for _i in range(2)
                ]
                request = frappe.get_doc(MTR, names[0])
                request.disciplinary_documentation = "minutes"
                request.secondary_approver = "Administrator"
                with self.assertRaisesRegex(
                    frappe.ValidationError, "Cannot terminate member with status: Quit"
                ):
                    request.approve_request("approved")
                request.reload()
                request.approve_request("rejected", notes="left already")
                cancelled = frappe.get_doc(MTR, names[1])
                cancelled.status = "Cancelled"
                cancelled.save()
                self.assertEqual(
                    [frappe.db.get_value(MTR, name, "status") for name in names], ["Rejected", "Cancelled"]
                )
        self.assertEqual(frappe.db.get_value("Member", member.name, "status"), "Quit")

    def test_only_an_administrator_can_set_such_a_request_to_cancelled(self):
        """The others may run this import too, so the report must not tell them to do it themselves."""
        member = self._known_member(self._file_row("Opgezegd"), "Quit")
        may = {
            "Verenigingen Staff": False,
            "Verenigingen Treasurer": False,
            "Verenigingen National Board Member": False,
            "Verenigingen Administrator": True,
        }
        for profile, allowed in may.items():
            user = self.create_test_user(
                f"cancel-4827-{frappe.generate_hash(length=6)}@example.org", roles=[profile]
            )
            grant_matching_role_profiles(user.name, profile)
            for status in ("Draft", "Pending"):
                with self.subTest(profile=profile, status=status):
                    request = frappe.get_doc(MTR, self._make_stored_request(member.name, "Voluntary", status))
                    request.status = "Cancelled"
                    with self.as_user(user.name):
                        self.assertTrue(frappe.has_permission("Mijnrood CSV Import", "write"))
                        if allowed:
                            request.save()
                        else:
                            with self.assertRaisesRegex(
                                frappe.PermissionError, "changes only by approving or rejecting it"
                            ):
                                request.save()
                    self.assertEqual(
                        frappe.db.get_value(MTR, request.name, "status"), "Cancelled" if allowed else status
                    )

    def test_a_pending_death_of_who_has_left_can_be_finished(self):
        """#5051: this is the one request that can still be approved after somebody has left."""
        for here, stays in (("Quit", ". The member stays Quit until then"), ("Deceased", "")):
            with self.subTest(here):
                row = self._file_row("Overleden")
                member, _membership = self._known_member_with_membership(row, status=here)
                name = self._make_stored_request(member.name, "Deceased", "Pending")
                doc = self._import_rows(row)
                line = next(line for line in doc.error_log.splitlines() if name in line)
                self.assertIn(f"{name} (Pending). Fill in what is missing, approve it and execute it", line)
                self.assertNotIn("cannot be approved", line)
                self.assertEqual("The member stays" in line, bool(stays), line)
                self.assertIn(stays, line)
                self.assertEqual([r.name for r in self._termination_requests_of(row)], [name])
                request = frappe.get_doc(MTR, name)
                request.approve_request("approved")
                self.assertEqual(frappe.db.get_value(MTR, name, "status"), "Approved")

    def test_a_pending_request_of_who_has_left_is_for_an_administrator(self):
        rows = {
            ("Quit", "Opgezegd"): "Voluntary",
            ("Quit", "Overleden"): "Voluntary",  # this import makes them Deceased
        }
        files = {case: self._file_row(case[1]) for case in rows}
        names = {}
        for case, row in files.items():
            member, _membership = self._known_member_with_membership(row, status=case[0])
            names[case] = self._make_stored_request(member.name, rows[case], "Pending")
        doc = self._import_rows(*files.values())
        for case, row in files.items():
            with self.subTest(case):
                status = "Deceased" if case[1] == "Overleden" else "Quit"
                self.assertEqual(self._member_status(row), status)
                self.assertEqual([r.name for r in self._termination_requests_of(row)], [names[case]])
                self.assertIn(
                    f"Lidnr {row['Lidnr.']}: {names[case]} (Pending) cannot be approved, because the member "
                    f"is {status}. An administrator has to set it to Cancelled. End these by hand: Membership",
                    doc.error_log,
                )
                self.assertNotIn("approve it", doc.error_log)

    def test_an_active_text_with_an_unfinished_request_changes_no_status(self):
        cases = [
            (member_status, request_status)
            for member_status in ("Active", "Quit", "Suspended")
            for request_status in ("Draft", "Pending", "Approved")
        ]
        rows, names = [], []
        for member_status, request_status in cases:
            row = self._file_row("Lid", Contributiebedrag="25.00", Betaalperiode="Jaarlijks")
            rows.append(row)
            names.append(
                self._make_stored_request(
                    self._known_member(row, member_status).name, "Voluntary", request_status
                )
            )
        doc = self._import_rows(*rows)
        for case, row, name in zip(cases, rows, names):
            with self.subTest(case):
                self.assertEqual(self._member_status(row), case[0])
                self.assertEqual([r.name for r in self._termination_requests_of(row)], [name])
                self.assertIn(
                    f"Lidnr {row['Lidnr.']}: stays {case[0]}, the file says 'Lid', but {name} ({case[1]}) "
                    "is not finished. Executing it ends the membership",
                    doc.error_log,
                )
        self.assertIn(f"{len(cases)} member(s) whose status was not changed", doc.import_summary)

        # A finished request does not hold back the file
        row, name = rows[cases.index(("Quit", "Approved"))], names[cases.index(("Quit", "Approved"))]
        frappe.db.set_value(MTR, name, "status", "Cancelled")
        self._import_rows(row)
        self.assertEqual(self._member_status(row), "Active")

    def test_a_leaver_with_nothing_open_and_an_unfinished_request(self):
        row = self._file_row("Opgezegd")
        name = self._make_stored_request(self._known_member(row).name, "Voluntary", "Draft")
        doc = self._import_rows(row)
        self.assertEqual(self._member_status(row), "Quit")
        self.assertEqual(len(self._termination_requests_of(row)), 1)
        self.assertReported(
            doc,
            "1 termination(s) to check",
            row,
            f"Quit and nothing is open, but {name} (Draft) is not finished",
        )

    def test_a_suspended_member_gets_no_request(self):
        row = self._file_row("Geschorst")
        self._known_member_with_membership(row)
        doc = self._import_rows(row)
        self.assertEqual(self._member_status(row), "Suspended")
        self.assertEqual(self._termination_requests_of(row), [])
        self.assertReported(doc, "1 termination(s) to check", row, "Suspended, but still open: Membership")

    def test_a_stricter_status_with_something_open_gets_no_request(self):
        row = self._file_row("Opgezegd")
        self._known_member_with_membership(row, status="Banned")
        doc = self._import_rows(row)
        self.assertEqual((self._member_status(row), self._termination_requests_of(row)), ("Banned", []))
        self.assertIn("stays Banned, the file says 'Opgezegd'. Still open: Membership", doc.error_log)

    def test_an_open_request_of_another_kind_is_kept_and_reported(self):
        rows = {
            ("Geroyeerd", "Voluntary"): "Disciplinary Action",
            ("Overleden", "Administrative"): "Deceased",
            ("Opgezegd", "Deceased"): "Voluntary",
        }
        files = {case: self._file_row(case[0]) for case in rows}
        names = {}
        for case, row in files.items():
            member, _membership = self._known_member_with_membership(row)
            names[case] = self._make_stored_request(member.name, case[1], "Draft")
        doc = self._import_rows(*files.values())
        for case, row in files.items():
            with self.subTest(case):
                self.assertEqual([r.name for r in self._termination_requests_of(row)], [names[case]])
                self.assertIn(
                    f"Lidnr {row['Lidnr.']}: {names[case]} says {case[1]}, the file says {rows[case]}",
                    doc.error_log,
                )

    def test_only_what_is_newer_than_the_last_termination_gets_a_request(self):
        joined_again, not_closed = self._file_row("Opgezegd"), self._file_row("Opgezegd")
        requests = {}
        # Joined again on the day of the termination, and a termination that did not close everything
        for row, minutes in ((joined_again, -5), (not_closed, 5)):
            member, _membership = self._known_member_with_membership(row)
            requests[row["Lidnr."]] = self._make_stored_request(
                member.name,
                "Voluntary",
                "Executed",
                termination_date=today(),
                execution_date=add_to_date(now_datetime(), minutes=minutes),
            )
        doc = self._import_rows(joined_again, not_closed)
        self.assertEqual(
            [r.status for r in self._termination_requests_of(joined_again)], ["Executed", "Approved"]
        )
        self.assertEqual([r.status for r in self._termination_requests_of(not_closed)], ["Executed"])
        self.assertIn(
            f"Lidnr {not_closed['Lidnr.']}: still open after {requests[not_closed['Lidnr.']]}: Membership",
            doc.error_log,
        )

    def test_who_joined_again_gets_a_request_also_with_an_older_mandate_open(self):
        row = self._file_row("Opgezegd")
        member, _membership = self._known_member_with_membership(row)
        mandate = self.create_test_sepa_mandate(member.name).name
        minutes_ago = lambda minutes: add_to_date(now_datetime(), minutes=-minutes)  # noqa: E731
        frappe.db.set_value("SEPA Mandate", mandate, {"status": "Suspended", "creation": minutes_ago(10)})
        self._make_stored_request(member.name, "Voluntary", "Executed", execution_date=minutes_ago(5))
        doc = self._import_rows(row)
        self.assertEqual([r.status for r in self._termination_requests_of(row)], ["Executed", "Approved"])
        self.assertIn(f"end them by hand: SEPA Mandate {mandate}", doc.error_log)


class TestAFailedTerminationRequestIsReported4827(_LeftMembersCase):
    def _termination_fault(self, code, **kwargs):
        return driver_fault(
            code, frames={"_create_termination_record"}, match=f"INTO `tab{MTR}`", write_only=True, **kwargs
        )

    def test_the_member_is_imported_and_named(self):
        self.expectErrorLog("CSV Import - Termination Error")
        self.expectErrorLog("CSV Import Unexpected Error")
        rows = [self._file_row("Opgezegd"), self._file_row("Overleden"), self._file_row("Lid")]
        failed, made, broken = rows
        self._known_member_with_membership(failed)
        self._known_member_with_membership(made)
        # The errors of other rows are written to the same field and may not replace the report
        related = MijnroodCSVImport._create_related_records_via_services

        def break_last_row(doc, member_name, row_data, run):
            if row_data["member_id"] == broken["Lidnr."]:
                raise ValueError("broken row")
            return related(doc, member_name, row_data, run)

        with (
            patch.object(MijnroodCSVImport, "_create_related_records_via_services", break_last_row),
            self._termination_fault(1064) as fired,
        ):
            doc = self._import_rows(*rows)
        self.assertTrue(fired, "the fault never fired")
        self.assertIn("broken row", doc.error_log)
        self.assertEqual(doc.import_status, "Completed")
        self.assertEqual(self._member_status(failed), "Active")
        self.assertEqual(self._termination_requests_of(failed), [])
        self.assertEqual(len(self._termination_requests_of(made)), 1)
        self.assertReported(doc, "1 termination(s) to check", failed, "termination request not created")

        self.assertIn("The member stays Active", doc.error_log)

        self._import_rows(failed)
        self.assertEqual(self._member_status(failed), "Quit")
        self.assertEqual(len(self._termination_requests_of(failed)), 1, "a new import must repair it")

    def test_a_member_who_cannot_be_saved_gets_no_request(self):
        self.expectErrorLog("CSV Import Update Error Row 2")
        row = self._file_row("Opgezegd")
        self._known_member_with_membership(row)
        with driver_fault(1064, frames={"_update_existing_member"}, match="UPDATE `tabMember`") as fired:
            doc = self._import_rows(row)
        self.assertTrue(fired, "the fault never fired")
        self.assertEqual((self._member_status(row), self._termination_requests_of(row)), ("Active", []))
        self.assertNotIn("termination request", doc.import_summary)

    def test_a_stop_leaves_no_status_without_a_request_and_names_no_request_that_is_gone(self):
        steps = {
            "request": ("_create_termination_record", f"INTO `tab{MTR}`"),
            "member": ("_update_existing_member", "UPDATE `tabMember`"),
        }
        stops = [
            (1213, {"rollback_sql": "ROLLBACK"}),
            (1205, {}),
            (1, {"error_class": JobTimeoutException}),
        ]
        for step, (function, statement) in steps.items():
            for code, options in stops:
                row = self._file_row("Opgezegd")
                self._known_member_with_membership(row)
                fault = driver_fault(code, frames={function}, match=statement, write_only=True, **options)
                with self.subTest(step, code=code), fault as fired:
                    doc = self._import_rows(row)
                    self.assertTrue(fired, "the fault never fired")
                    self.assertEqual(doc.import_status, "Failed")
                    self.assertEqual(
                        (self._member_status(row), self._termination_requests_of(row)), ("Active", [])
                    )
                    self.assertNotIn("=== 1 termination", doc.error_log)

    def test_a_stop_after_the_request_keeps_both(self):
        # The rest of the row is not stored, but the status and the request belong together
        row = self._file_row("Opgezegd", **self._address_cells())
        row["Achternaam"] = f"Vertrokken{frappe.generate_hash(length=6)}"
        self._known_member_with_membership(row)
        with driver_fault(
            1213, rollback_sql="ROLLBACK", frames={"create_or_update_address"}, match="INTO `tabAddress`"
        ) as fired:
            doc = self._import_rows(row)
        self.assertTrue(fired, "the fault never fired")
        self.assertEqual(doc.import_status, "Failed")
        self.assertEqual(self._member_status(row), "Quit")
        (request,) = self._termination_requests_of(row)
        self.assertIn(f"{request.name} (Approved)", doc.error_log)

    def test_a_request_that_fails_halfway_is_not_stored(self):
        self.expectErrorLog("CSV Import - Termination Error")
        row = self._file_row("Opgezegd")
        self._known_member_with_membership(row)
        with patch.object(
            TerminationAuditService, "log_request_created", side_effect=ValueError("after the insert")
        ) as halfway:
            doc = self._import_rows(row)
        self.assertTrue(halfway.called)
        self.assertEqual(self._termination_requests_of(row), [])
        self.assertReported(doc, "1 termination(s) to check", row, "termination request not created")

    def test_a_lock_error_or_a_timeout_stops_the_import(self):
        faults = [
            (1213, {"rollback_sql": "ROLLBACK"}),
            (1205, {}),
            (1, {"error_class": JobTimeoutException}),
        ]
        for code, options in faults:
            rows = [self._file_row("<b>x</b>"), self._file_row("Opgezegd"), self._file_row("Lid")]
            self._known_member_with_membership(rows[1])
            with self.subTest(code), self._termination_fault(code, **options) as fired:
                doc = self._import_rows(*rows)
                self.assertTrue(fired, "the fault never fired")
                self.assertEqual(doc.import_status, "Failed")
                self.assertIsNone(self._member_status(rows[2]))
                # What was found before the stop is kept; the text comes from the file, so it is escaped
                self.assertIn(
                    f"Lidnr {rows[0]['Lidnr.']}: Lidmaatschapstype '&lt;b&gt;x&lt;/b&gt;' is not known",
                    doc.error_log,
                )

    def test_a_timeout_in_another_step_stops_the_import(self):
        steps = {
            "saving a known member": ("_update_existing_member", "UPDATE `tabMember`"),
            "saving a new member": ("_create_new_member", "INTO `tabMember`"),
            "address": ("create_or_update_address", "INTO `tabAddress`"),
            "chapter": ("_assign_member_to_chapter", "`tabChapter`"),
        }
        chapter = self.create_test_chapter().name
        for step, (function, statement) in steps.items():
            # The Address is named after the member, so two members with one name share it
            unique = {"Achternaam": f"Vertrokken{frappe.generate_hash(length=6)}"}
            cells = {
                **self._address_cells(),
                "Groep": chapter,
                **unique,
            }
            row, after = self._file_row("Lid", **cells), self._file_row("Lid")
            if step == "saving a known member":
                self._known_member(row)
            fault = driver_fault(1, error_class=JobTimeoutException, frames={function}, match=statement)
            with self.subTest(step), fault as fired:
                doc = self._import_rows(row, after)
                self.assertTrue(fired, "the timeout never came")
                self.assertEqual(doc.import_status, "Failed")
                self.assertIsNone(self._member_status(after))


class TestWhatStaffSees4827(_LeftMembersCase):
    def test_text_from_the_file_is_escaped_in_a_finished_import(self):
        number = f"<b>{frappe.generate_hash(length=6)}</b>"
        email = f"{frappe.generate_hash(length=9)}@integrationtest.invalid"
        row = self._file_row("<i>x</i>", number, **{"E-mailadres": email})
        doc = self._import_rows(row)
        self.assertEqual(doc.import_status, "Completed")
        escaped = frappe.utils.escape_html(number).replace("&#x2F;", "/")
        self.assertIn(f"1 row(s) not imported: Lidnr {escaped}", doc.import_summary)
        self.assertIn(
            f"Lidnr {escaped}: Lidmaatschapstype '&lt;i&gt;x&lt;/i&gt;' is not known", doc.error_log
        )
        self.assertIn("&lt;i&gt;x&lt;/i&gt;", doc.notes)
        for text in (doc.import_summary, doc.error_log, doc.notes):
            self.assertNotIn("<b>", text)
            self.assertNotIn("<i>", text)

    def test_what_a_client_puts_on_the_import_document_has_no_effect(self):
        """A request can set any key on a document, so the import keeps its own notes elsewhere (#4915)."""
        refused, current = self._file_row("<unknown>"), self._file_row("Lid")
        member = self._known_member(current)
        left = self._known_member(self._file_row("Opgezegd"), "Quit")
        self.add_member_to_test_chapter(left.name, self.create_test_chapter().name)
        supplied = {
            "_staff_report": {"{0} planted problem(s)": [("Lidnr PLANTED1", "planted text")]},
            "_joined_again": [({"member_id": "PLANTED2"}, member.name)],
            "_left_members": [({"member_id": "PLANTED3"}, left.name)],
            "_awaiting_termination": {member.name},
        }
        doc = self._make_import_doc([refused, current], create_volunteer_records=1, create_user_accounts=0)
        doc.__dict__.update(supplied)  # what the frappe.get_doc(dict) of a request does
        # The steps of the job, on this document: the job itself loads its own copy
        rows, errors = doc._validate_and_map_data(doc._read_csv_file())
        self.assertEqual(errors, [])
        run, results = ImportRun(), []
        for row in rows:
            results.append(doc._process_single_member(row, [], run))
        self.assertEqual([result for result, _info in results], ["skipped", "updated"])
        doc._finalize_import_results(0, 1, 1, [], [], [member.name], [results[0][1]], run)

        self.assertEqual(doc.import_status, "Completed", msg=doc.error_log)
        for text in (doc.import_summary, doc.error_log):
            self.assertNotIn("planted", text.lower())
        self.assertIn(f"1 row(s) not imported: Lidnr {refused['Lidnr.']}", doc.import_summary)
        # Who waits for a termination gets no volunteer record; this member does
        volunteers = frappe.get_all("Volunteer", {"member": member.name}, pluck="name")
        self._created_volunteers += volunteers
        self.assertTrue(volunteers, msg=doc.import_summary)

    def test_text_from_the_file_is_escaped_in_a_refused_file(self):
        row = self._file_row("Lid", IBAN="<b>NL1</b>")
        doc = self._import_rows(row)
        self.assertEqual(doc.import_status, "Failed")
        self.assertIn("Invalid IBAN format: &lt;B&gt;NL1&lt;/B&gt;", doc.error_log)

    def test_a_cell_that_cannot_be_read_is_escaped_once(self):
        cells = ("=<b>x</b> & y", "@<b>x</b> & y", "<b>x</b> & y" + "x" * 2000)
        doc = self._import_rows(*(self._file_row("Lid", Plaats=cell) for cell in cells))
        self.assertEqual(doc.import_status, "Failed")
        self.assertEqual(doc.error_log.count("Error processing row"), len(cells))
        for start in ("=", "@", " "):
            self.assertIn(f"{start}&lt;b&gt;x&lt;/b&gt; &amp; y", doc.error_log)
        self.assertNotIn("<b>", doc.error_log)

    def test_the_form_shows_the_error_log_without_user_accounts(self):
        # The file, not the meta: this must hold after a migrate, whatever this site has now
        form = json.loads(Path(__file__).with_name("mijnrood_csv_import.json").read_text())
        fields = {field["fieldname"]: field for field in form["fields"]}
        section = None
        for name in form["field_order"]:
            if fields[name]["fieldtype"] == "Section Break":
                section = fields[name]
            if name == "error_log":
                break
        self.assertFalse(section.get("depends_on"))
        self.assertFalse(fields["error_log"].get("depends_on") or fields["error_log"].get("hidden"))
