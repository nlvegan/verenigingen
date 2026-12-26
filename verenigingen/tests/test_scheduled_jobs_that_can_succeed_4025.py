"""
#4025: three scheduled jobs that could never succeed. Each test calls the REAL scheduled entry point
and asserts its effect. The only injected inputs are the clock (module-level `today`) and, for
pain.002, the site config; `frappe.db.commit` is neutered so the test transaction can roll back what
the job writes.
"""

import os
import tempfile
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from verenigingen.services.payment import pain002_ingestion_service as pain002
from verenigingen.utils.session_cleanup_enhanced import scheduled_session_cleanup
from verenigingen.verenigingen.doctype.membership_analytics_snapshot import (
    membership_analytics_snapshot as snap,
)

SNAP = "Membership Analytics Snapshot"


class TestScheduledSnapshots(FrappeTestCase):
    # FrappeTestCase rolls back per CLASS, so every test here owns a DISTINCT date (a row left by
    # one test must not satisfy another) and also rolls back after itself.
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.db.rollback)

    def _run_snapshots_on_4025(self, iso_date):
        with patch.object(snap, "today", return_value=iso_date), patch.object(frappe.db, "commit"):
            snap.create_scheduled_snapshots()

    def _snapshot_types_4025(self, year):
        """Type and date of the snapshots from November before that year up to its end."""
        between = ["between", [f"{year - 1}-11-01", f"{year}-12-31"]]
        rows = frappe.get_all(SNAP, filters={"snapshot_date": between}, fields=["snapshot_type", "snapshot_date"])
        return sorted((row.snapshot_type, str(row.snapshot_date)) for row in rows)

    def _all_ended_4025(self, day_before, last_day, sunday):
        """A snapshot is of the period that has ended, dated on its last day (#4960)."""
        ended = [("Daily", day_before), ("Daily", last_day), ("Weekly", sunday)]
        return sorted(ended + [(name, last_day) for name in ("Monthly", "Quarterly", "Yearly")])

    def test_sunday_first_of_january_creates_every_snapshot_type(self):
        # 2023-01-01 is a Sunday (its week is not over), a month start, a quarter start and a year start.
        self._run_snapshots_on_4025("2023-01-01")
        self.assertEqual(
            self._snapshot_types_4025(2023), self._all_ended_4025("2022-12-30", "2022-12-31", "2022-12-25")
        )

    def test_the_next_day_creates_only_what_has_ended_since(self):
        # control: a type of which no period ended must NOT be created again
        self._run_snapshots_on_4025("2023-01-01")
        first = self._snapshot_types_4025(2023)
        self._run_snapshots_on_4025("2023-01-02")  # Monday
        second = self._snapshot_types_4025(2023)
        self.assertEqual(sorted(set(second) - set(first)), [("Daily", "2023-01-01"), ("Weekly", "2023-01-01")])
        self._run_snapshots_on_4025("2023-01-03")
        third = self._snapshot_types_4025(2023)
        self.assertEqual(sorted(set(third) - set(second)), [("Daily", "2023-01-02")])

    def test_running_twice_is_idempotent(self):
        self._run_snapshots_on_4025("2017-01-01")
        self._run_snapshots_on_4025("2017-01-01")
        self.assertEqual(
            self._snapshot_types_4025(2017), self._all_ended_4025("2016-12-30", "2016-12-31", "2016-12-25")
        )

    def test_existing_daily_does_not_block_the_other_types(self):
        with patch.object(frappe.db, "commit"):
            snap.create_snapshot("Daily", "2019-12-31")
        self._run_snapshots_on_4025("2020-01-01")
        self.assertEqual(
            self._snapshot_types_4025(2020), self._all_ended_4025("2019-12-30", "2019-12-31", "2019-12-29")
        )


class TestScheduledSessionCleanup(FrappeTestCase):
    def _insert_session_4025(self, sid, user, lastupdate=None):
        frappe.db.sql(
            "INSERT INTO tabSessions (sid, user, sessiondata, lastupdate, status) VALUES (%s, %s, '{}', %s, 'Active')",
            (sid, user, lastupdate or now_datetime()),
        )

    def _sessions_4025(self):
        return set(frappe.db.sql_list("SELECT sid FROM tabSessions WHERE sid LIKE 'T4025-%%'"))

    def test_corrupted_sessions_are_deleted_and_valid_ones_kept(self):
        self._insert_session_4025("T4025-empty", "")
        self._insert_session_4025("T4025-none", "None")
        self._insert_session_4025("T4025-undef", "undefined")
        self._insert_session_4025("T4025-ok", "Administrator")
        # a valid session older than 7 days is core's to expire (System Settings.session_expiry),
        # not this job's: deleting it would log the user out early
        self._insert_session_4025("T4025-old-ok", "Administrator", add_to_date(now_datetime(), days=-9))
        with patch.object(frappe.db, "commit"):
            result = scheduled_session_cleanup()
        self.assertTrue(result["success"], result)
        self.assertEqual(result["invalid_sessions_deleted"], 3)
        self.assertEqual(self._sessions_4025(), {"T4025-ok", "T4025-old-ok"})

    def test_running_twice_is_idempotent(self):
        self._insert_session_4025("T4025-empty", "")
        with patch.object(frappe.db, "commit"):
            first = scheduled_session_cleanup()
            second = scheduled_session_cleanup()
        self.assertEqual((first["success"], first["total_deleted"]), (True, 1))
        self.assertEqual((second["success"], second["total_deleted"]), (True, 0))


class TestScheduledPain002Ingestion(FrappeTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, pain002, "_pain002_ingestion_service_instance", None)
        pain002._pain002_ingestion_service_instance = None

    def _patched_site_conf_4025(self, **values):
        # Mock justified: site config is the input that decides configured vs unconfigured
        return patch.dict(frappe.local.conf, values)

    def test_unconfigured_site_skips_instead_of_raising(self):
        keys = ("sepa_pain002_inbox", "sepa_pain002_archive", "sepa_pain002_error")
        with self._patched_site_conf_4025():
            for key in keys:
                frappe.local.conf.pop(key, None)
            first = pain002.run_pain002_ingestion()
            pain002._pain002_ingestion_service_instance = None
            second = pain002.run_pain002_ingestion()
        for result in (first, second):
            self.assertTrue(result["skipped"], result)
            self.assertEqual((result["total_files"], result["failed"]), (0, 0))

    def test_configured_site_still_ingests(self):
        # control: a configured site must not be skipped, and the dirs are created
        with tempfile.TemporaryDirectory() as root:
            conf = {f"sepa_pain002_{k}": os.path.join(root, k) for k in ("inbox", "archive", "error")}
            with self._patched_site_conf_4025(**conf):
                result = pain002.run_pain002_ingestion()
            self.assertFalse(result.get("skipped"), result)
            self.assertEqual(result["total_files"], 0)
            self.assertTrue(os.path.isdir(conf["sepa_pain002_inbox"]))
