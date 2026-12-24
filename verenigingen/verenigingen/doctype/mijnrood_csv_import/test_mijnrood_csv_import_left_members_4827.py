# Copyright (c) 2026, Verenigingen and Contributors
# See license.txt
"""Members who have left, according to the Lidmaatschapstype column of a MijnRood file (#4827).

Every test runs the real import job on a real file, unless it says otherwise.
"""

from unittest.mock import patch

import frappe
from frappe.utils import add_to_date, now_datetime, today
from rq.timeouts import JobTimeoutException

from verenigingen.services.termination import TerminationAuditService, TerminationExecutionService
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.verenigingen.doctype.mijnrood_csv_import.mijnrood_csv_import import (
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

    def tearDown(self):
        frappe.db.rollback()
        for name in self._created_members:
            self._created_terminations += frappe.get_all(MTR, {"member": name}, pluck="name")
        super().tearDown()

    def _use_status_table(self, table):
        patcher = patch("verenigingen.mijnrood_sync.field_mapping._get_cached_mapping", return_value=table)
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

    def _import_rows(self, *rows, **options):
        doc = self._make_import_doc(
            rows, **{"create_volunteer_records": 0, "create_user_accounts": 0, **options}
        )
        process_import_background(doc.name)
        doc.reload()
        for row in rows:
            name = frappe.db.get_value("Member", {"member_id": row["Lidnr."]})
            if name and name not in self._created_members:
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

    def assertReported(self, doc, title, row, text):
        self.assertIn(f"{title}: Lidnr {row['Lidnr.']}", doc.import_summary)
        self.assertIn(f"Lidnr {row['Lidnr.']}: {text}", doc.error_log)


class TestStatusOfLeftMembers4827(_LeftMembersCase):
    def test_who_has_nothing_open_gets_the_status_and_no_request(self):
        for known_before in (False, True):
            rows = {text: self._file_row(text) for text in STATUS_OF_TEXT}
            if known_before:
                for row in rows.values():
                    self._known_member(row)
            doc = self._import_rows(*rows.values())
            self.assertEqual(doc.import_status, "Completed", msg=doc.error_log)
            self.assertFalse(doc.error_log)
            for text, status in STATUS_OF_TEXT.items():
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
                        f"Lidnr {row['Lidnr.']}: Lidmaatschapstype '{text}' is not known", doc.error_log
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
        self.assertFalse(doc.error_log)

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

    def test_a_stricter_or_a_new_status_from_the_file_is_used(self):
        cases = [
            ("Quit", "Lid", "Active"),  # joined again
            ("Quit", "Geroyeerd", "Banned"),
            ("Suspended", "Opgezegd", "Quit"),
            ("Banned", "Overleden", "Deceased"),
        ]
        rows = [self._file_row(text) for _old, text, _new in cases]
        for row, (old, _text, _new) in zip(rows, cases):
            self._known_member(row, status=old)
        doc = self._import_rows(*rows)
        self.assertEqual([self._member_status(row) for row in rows], [new for _old, _text, new in cases])
        self.assertFalse(doc.error_log)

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
            f"the e-mail address is that of Lidnr {other.member_id}",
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

        # The member is Quit already: a run that stopped halfway must be repaired by the next one
        cases = [
            (membership, "Active", 1),
            (membership, "Cancelled", 0),
            (schedule, "Active", 1),
            (schedule, "Cancelled", 0),
            (mandate, "Active", 1),
            (mandate, "Suspended", 1),
            (mandate, "Cancelled", 0),
        ]
        rows = [self._file_row("Opgezegd") for _case in cases]
        for row, (make, status, _count) in zip(rows, cases):
            make(row, status)
        self._import_rows(*rows)
        for row, (make, status, count) in zip(rows, cases):
            with self.subTest(make.__name__, status=status):
                self.assertEqual(len(self._termination_requests_of(row)), count)

    def test_an_expulsion_waits_for_approval(self):
        row = self._file_row("Geroyeerd", Contributiebedrag="25.00", Betaalperiode="Jaarlijks")
        member, membership = self._known_member_with_membership(row)
        doc = self._import_rows(row, create_volunteer_records=1)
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
        self.assertFalse(doc.error_log)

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

    def test_an_expelled_member_who_had_left_here_is_reported(self):
        rows = [self._file_row("Geroyeerd"), self._file_row("Geroyeerd")]
        for row, status in zip(rows, ("Banned", "Quit")):
            self._known_member_with_membership(row, status=status)
        doc = self._import_rows(*rows)
        for row in rows:
            self.assertEqual(self._member_status(row), "Banned")
            self.assertEqual(self._termination_requests_of(row), [])
            self.assertIn(f"Lidnr {row['Lidnr.']}: Banned, but still open: Membership", doc.error_log)
        self.assertIn("2 termination(s) to check", doc.import_summary)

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

        def break_last_row(doc, member_name, row_data):
            if row_data["member_id"] == broken["Lidnr."]:
                raise ValueError("broken row")
            return related(doc, member_name, row_data)

        with (
            patch.object(MijnroodCSVImport, "_create_related_records_via_services", break_last_row),
            self._termination_fault(1064) as fired,
        ):
            doc = self._import_rows(*rows)
        self.assertTrue(fired, "the fault never fired")
        self.assertIn("broken row", doc.error_log)
        self.assertEqual(doc.import_status, "Completed")
        self.assertEqual(self._member_status(failed), "Quit")
        self.assertEqual(self._termination_requests_of(failed), [])
        self.assertEqual(len(self._termination_requests_of(made)), 1)
        self.assertReported(doc, "1 termination(s) to check", failed, "termination request not created")

        self._import_rows(failed)
        self.assertEqual(len(self._termination_requests_of(failed)), 1, "a new import must repair it")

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
            cells = {"Adres": "Straat 1", "Plaats": "Utrecht", "Postcode": "1234 AB", "Groep": chapter}
            row, after = self._file_row("Lid", **cells), self._file_row("Lid")
            if step == "saving a known member":
                self._known_member(row)
            fault = driver_fault(1, error_class=JobTimeoutException, frames={function}, match=statement)
            with self.subTest(step), fault as fired:
                doc = self._import_rows(row, after)
                self.assertTrue(fired, "the timeout never came")
                self.assertEqual(doc.import_status, "Failed")
                self.assertIsNone(self._member_status(after))
