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

    def _snapshot_types_on_4025(self, iso_date):
        return sorted(frappe.get_all(SNAP, filters={"snapshot_date": iso_date}, pluck="snapshot_type"))

    def test_sunday_first_of_january_creates_every_snapshot_type(self):
        # 2023-01-01 is a Sunday, a month start, a quarter start and a year start.
        self._run_snapshots_on_4025("2023-01-01")
        self.assertEqual(self._snapshot_types_on_4025("2023-01-01"), ["Daily", "Monthly", "Quarterly", "Weekly", "Yearly"])

    def test_sunday_mid_month_creates_daily_and_weekly_only(self):
        # control: types whose date gate is closed must NOT be created
        self._run_snapshots_on_4025("2023-01-08")
        self.assertEqual(self._snapshot_types_on_4025("2023-01-08"), ["Daily", "Weekly"])

    def test_weekday_creates_daily_only(self):
        self._run_snapshots_on_4025("2023-01-10")
        self.assertEqual(self._snapshot_types_on_4025("2023-01-10"), ["Daily"])

    def test_running_twice_is_idempotent(self):
        self._run_snapshots_on_4025("2017-01-01")
        self._run_snapshots_on_4025("2017-01-01")
        self.assertEqual(self._snapshot_types_on_4025("2017-01-01"), ["Daily", "Monthly", "Quarterly", "Weekly", "Yearly"])

    def test_existing_daily_does_not_block_the_other_types(self):
        with patch.object(frappe.db, "commit"):
            snap.create_snapshot("Daily", "2023-01-15")
        self._run_snapshots_on_4025("2023-01-15")
        self.assertEqual(self._snapshot_types_on_4025("2023-01-15"), ["Daily", "Weekly"])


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
