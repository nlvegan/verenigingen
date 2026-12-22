"""#4392: ``vacate_board_seats_of_chapters`` must not fail silently.

A seat whose delete throws was rolled back by ``savepoint(catch=Exception)`` with no log and no
re-raise, so the seat stayed and only a caller followed by a drain ever heard about it.

The throwing delete is built through the REAL flow, no fault injection: a Volunteer seated through a
Chapter save gets a Board Position assignment; the assignment's start date is then moved into the
FUTURE (a direct ``db.set_value``, the one probe shortcut, standing in for a seat that was dated ahead).
Deleting the seat runs ``after_delete -> _complete_assignment_history``, which ends the assignment
today, so the Volunteer re-save refuses ("Assignment start date cannot be after end date").
"""

import contextlib
import io
import logging
import unittest
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.harness_logger import LOGGER_NAME
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.force_delete import vacate_board_seats_of_chapters


class TestVacateBoardSeatsSurfacesFailures4392(VereningingenTestCase):
    def _create_future_dated_seat_4392(self):
        chapter = self.create_test_chapter(chapter_name=f"Vac4392 Chapter {frappe.generate_hash(length=6)}")
        member = self.create_test_member(email=f"vac4392.{frappe.generate_hash(length=6)}@test.invalid")
        volunteer = self.create_test_volunteer(member_name=member.name)
        role_name = f"Vac4392Role{frappe.generate_hash(length=6)}"
        self.create_test_chapter_role(role_name=role_name)
        self.add_board_member_to_chapter(chapter, volunteer, role_name, email=member.email)
        seat = frappe.db.get_value("Chapter Board Member", {"parent": chapter.name, "volunteer": volunteer.name})
        entries = frappe.get_all(
            "Volunteer Assignment",
            filters={"parent": volunteer.name, "reference_name": chapter.name, "status": "Active"},
            pluck="name",
        )
        self.assertTrue(entries, "precondition: the seat wrote an Active Board Position entry")
        for entry in entries:
            frappe.db.set_value("Volunteer Assignment", entry, "start_date", add_days(today(), 30))
        # Committed: production code under test commits, and the teardown's rollback must not take the seat.
        frappe.db.commit()
        return chapter.name, volunteer.name, seat

    def _cleanup_future_start_4392(self, volunteer_name):
        """Date the entries back to today so the teardown can vacate the seat: the stuck seat is this
        test's own doing and must not show up as a leak of the module (the leak ratchet counts them)."""
        for entry in frappe.get_all("Volunteer Assignment", filters={"parent": volunteer_name}, pluck="name"):
            frappe.db.set_value("Volunteer Assignment", entry, "start_date", today())
        frappe.db.commit()  # the teardown rolls back first, which would undo an uncommitted repair

    def _capture_harness_log_4392(self):
        buffer = io.StringIO()
        handler = logging.StreamHandler(buffer)
        logger = logging.getLogger(LOGGER_NAME)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        return buffer

    def test_a_seat_whose_delete_throws_is_returned_and_logged_not_swallowed(self):
        chapter_name, volunteer_name, seat = self._create_future_dated_seat_4392()
        log = self._capture_harness_log_4392()

        failures = vacate_board_seats_of_chapters([chapter_name])

        self.assertTrue(frappe.db.exists("Chapter Board Member", seat), "the delete was refused: seat stays")
        self.assertEqual([f["name"] for f in failures], [seat])
        self.assertEqual(failures[0]["doctype"], "Chapter Board Member")
        self.assertIn("start date cannot be after end date", failures[0]["error"])
        self.assertIn(seat, log.getvalue())
        self.assertIn("start date cannot be after end date", log.getvalue())
        self._cleanup_future_start_4392(volunteer_name)

    def test_failures_are_reported_for_a_volunteer_named_seat_too(self):
        chapter_name, volunteer_name, seat = self._create_future_dated_seat_4392()
        failures = vacate_board_seats_of_chapters([], [volunteer_name])
        self.assertEqual([f["name"] for f in failures], [seat])
        self._cleanup_future_start_4392(volunteer_name)

    def test_control_a_seat_that_deletes_cleanly_reports_nothing(self):
        chapter = self.create_test_chapter(chapter_name=f"Vac4392 Chapter {frappe.generate_hash(length=6)}")
        member = self.create_test_member(email=f"vac4392.{frappe.generate_hash(length=6)}@test.invalid")
        volunteer = self.create_test_volunteer(member_name=member.name)
        role_name = f"Vac4392Role{frappe.generate_hash(length=6)}"
        self.create_test_chapter_role(role_name=role_name)
        self.add_board_member_to_chapter(chapter, volunteer, role_name, email=member.email)
        seat = frappe.db.get_value("Chapter Board Member", {"parent": chapter.name, "volunteer": volunteer.name})
        log = self._capture_harness_log_4392()

        failures = vacate_board_seats_of_chapters([chapter.name])

        self.assertEqual(failures, [])
        self.assertFalse(frappe.db.exists("Chapter Board Member", seat))
        self.assertNotIn(seat, log.getvalue())


def _probe_base_4392(created):
    """A throwaway VereningingenTestCase whose tearDown has a tracked Chapter with a stuck seat."""

    class VacateProbeBase4392(VereningingenTestCase):
        def test_stuck_seat(self):
            created.append(TestVacateBoardSeatsSurfacesFailures4392._create_future_dated_seat_4392(self))

    return VacateProbeBase4392


def _probe_enhanced_4392(created):
    """A throwaway EnhancedTestCase whose drain meets a tracked Chapter with a stuck seat."""

    class VacateProbeEnhanced4392(EnhancedTestCase):
        def _create_stuck_seat_4392(self):
            from verenigingen.verenigingen.doctype.volunteer.volunteer import create_volunteer_from_member

            chapter = self.factory.create_chapter()
            member = self.factory.create_member(
                first_name="Vac4392", last_name="Enh", email=f"vac4392.e.{frappe.generate_hash(length=8)}@example.org"
            )
            result = create_volunteer_from_member(member_name=member.name, create_user_account=False)
            volunteer = result.get("volunteer_name") or result.get("volunteer")
            role_name = f"Vac4392EnhRole{frappe.generate_hash(length=6)}"
            frappe.get_doc(
                {"doctype": "Chapter Role", "role_name": role_name, "permissions_level": "Basic", "is_active": 1}
            ).insert(ignore_permissions=True)
            self.track_doc("Chapter Role", role_name)
            chapter_doc = frappe.get_doc("Chapter", chapter.name)
            chapter_doc.append(
                "board_members",
                {"volunteer": volunteer, "chapter_role": role_name, "from_date": today(), "is_active": 1},
            )
            chapter_doc.save()
            seat = frappe.db.get_value("Chapter Board Member", {"parent": chapter.name, "volunteer": volunteer})
            for entry in frappe.get_all(
                "Volunteer Assignment", filters={"parent": volunteer, "status": "Active"}, pluck="name"
            ):
                frappe.db.set_value("Volunteer Assignment", entry, "start_date", add_days(today(), 30))
            frappe.db.commit()
            return seat

        def test_stuck_seat(self):
            created.append(self._create_stuck_seat_4392())
            self._drain_tracked_documents()
            created.append([dict(row) for row in self.leaked_records])

    return VacateProbeEnhanced4392


class TestCallersReactToStuckSeats4392(unittest.TestCase):
    """Each drain caller must surface the stuck seat, not discard the helper's answer."""

    def _run_probe(self, probe_cls):
        stream = io.StringIO()
        out = io.StringIO()
        # Mock justified: CI has no RQ workers, this bench does; see test_chapter_volunteer_side_rows_leak_2209.
        with patch("frappe.enqueue"), contextlib.redirect_stdout(out):
            result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
                unittest.defaultTestLoader.loadTestsFromTestCase(probe_cls)
            )
        self.assertTrue(result.wasSuccessful(), stream.getvalue())
        return out.getvalue()

    def test_the_per_test_base_teardown_prints_a_leak_line_for_the_stuck_seat(self):
        created = []
        printed = self._run_probe(_probe_base_4392(created))
        _chapter, _volunteer, seat = created[0]
        self.assertRegex(printed, rf"TEST-LEAK .*Chapter Board Member::{seat} .*start date cannot be after end date")

    def test_the_enhanced_drain_records_the_stuck_seat_as_a_leak(self):
        created = []
        self._run_probe(_probe_enhanced_4392(created))
        seat, leaks = created
        self.assertIn(
            seat, [row["name"] for row in leaks if row["doctype"] == "Chapter Board Member"], leaks
        )
