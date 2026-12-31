"""The record of a board seat ended by a termination exists exactly when the seat was ended.

A termination ends the leaver's board seats, and every seat change is recorded in the API Audit Log, in
the same transaction as the change. So a termination that is carried out leaves one record per ended
seat, and a termination that is undone leaves none: the log must not tell of a change that did not happen.

Real terminations of the member of the #4846 sweep (one live board seat, everything else open). The
undone ones meet a real driver deadlock (1213) with a real ROLLBACK, injected at a named statement; the
fixture is committed for that reason and each run is rolled back.
"""

import json

import frappe

from verenigingen.tests.unit.test_termination_sweep_4846 import (
    CALL_ROW_4846,
    FAULTS_4846,
    NEVER_4846,
    SEAT_ROW_4846,
    TerminationSweep4846Base,
)


class TestBoardSeatRecordOnTermination(TerminationSweep4846Base):
    def _seat_end_records_5031(self):
        """{name: details} of the stored records that say this volunteer's seat went from active to ended."""
        rows = frappe.get_all(
            "API Audit Log",
            filters={"details": ["like", f"%{self.volunteer.name}%"], "event_type": "data_modification"},
            fields=["name", "details"],
        )
        found = {}
        for row in rows:
            details = json.loads(row.details)
            old, new = details.get("old") or {}, details.get("new") or {}
            if details.get("operation") == "board_seat_change" and old.get("is_active") and not new.get("is_active"):
                found[row.name] = details
        return found

    def _deadlock_at_record_5031(self, records):
        control = self._run_4846(NEVER_4846)
        self.assertEqual(control.request.status, "Executed", control.error)
        self._undo_4846()
        number = next(
            i for i, text in enumerate(control.written) if "`tabAPI Audit Log`" in text and records in text
        )
        return self._run_4846(number, **FAULTS_4846["deadlock"])

    def test_a_termination_that_is_carried_out_leaves_one_record_for_the_ended_seat(self):
        self.assertEqual(self._seat_end_records_5031(), {}, "control: nothing recorded before")
        self.assertTrue(self._seat_is_live(self.chapter), "control: the seat is live before")

        run = self._run_4846(NEVER_4846)

        self.assertEqual(run.request.status, "Executed", run.error)
        self.assertFalse(self._seat_is_live(self.chapter))
        records = list(self._seat_end_records_5031().values())
        self.assertEqual(len(records), 1, records)
        self.assertEqual(records[0]["chapter"], self.chapter)
        self.assertEqual(records[0]["volunteer"], self.volunteer.name)
        self.assertEqual(records[0]["new"]["to_date"], frappe.utils.today())
        self._undo_4846()

    def test_a_termination_undone_after_the_seat_was_ended_leaves_no_record(self):
        """The deadlock comes at the last audit row of the call, after the seat and its record were written."""
        run = self._deadlock_at_record_5031(CALL_ROW_4846)

        self.assertIsInstance(run.error, frappe.QueryDeadlockError)
        self.assertEqual(run.request.status, "Approved")
        self.assertTrue(self._seat_is_live(self.chapter), "the seat is as it was")
        self.assertEqual(self._seat_end_records_5031(), {})
        self._undo_4846()
        self.assertEqual(self._seat_end_records_5031(), {})

    def test_a_termination_undone_at_the_record_itself_leaves_the_seat_and_no_record(self):
        run = self._deadlock_at_record_5031(SEAT_ROW_4846)

        self.assertIsInstance(run.error, frappe.QueryDeadlockError)
        self.assertEqual(run.request.status, "Approved")
        self.assertIn("The termination was not carried out", run.told)
        self.assertTrue(self._seat_is_live(self.chapter), "the seat is as it was")
        self.assertEqual(self._seat_end_records_5031(), {})
        self._undo_4846()
        self.assertEqual(self._seat_end_records_5031(), {})
        self.assertEqual(frappe.db.count("Error Log", {"method": "Board seat change could not be recorded", "error": ["like", f"%{self.volunteer.name}%"]}), 0)
