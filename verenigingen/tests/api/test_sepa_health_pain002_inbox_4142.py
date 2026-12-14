"""
#4142: the SEPA health check reports the pain.002 inbox state, because the hourly
ingestion job stays silent when the inbox is not configured (#4055 ruling).

Probe shortcuts, stated: Direct Debit Batch and SEPA Batch Upload Log rows are seeded
with raw INSERTs (the batch validate() needs real invoice lines; the same shortcut
test_sepa_health.py uses), and the inbox is configured by patching frappe.conf, not by
editing site_config. Everything else runs through get_sepa_health().
"""

import os
import shutil
import tempfile
from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from verenigingen.services.payment.pain002_ingestion_service import DEFAULT_INBOX_DIR

SAVEPOINT_4142 = "sepa_health_pain002_4142"


class TestSepaHealthPain002Inbox4142(FrappeTestCase):
    def setUp(self):
        super().setUp()
        frappe.db.savepoint(SAVEPOINT_4142)
        # Neutralise rows already on the site so each test controls the window itself.
        frappe.db.sql("UPDATE `tabSEPA Batch Upload Log` SET bank_acknowledgement_time = NULL")
        frappe.db.sql("UPDATE `tabDirect Debit Batch` SET submitted_on = NULL")
        self.inbox_4142 = tempfile.mkdtemp(prefix="pain002_inbox_4142_")
        self.addCleanup(shutil.rmtree, self.inbox_4142, True)
        self.addCleanup(frappe.db.rollback, save_point=SAVEPOINT_4142)

    def _configure_inbox_4142(self, **extra):
        conf = patch.dict(frappe.conf, {"sepa_pain002_inbox": self.inbox_4142, **extra})
        conf.start()
        self.addCleanup(conf.stop)

    def _seed_batch_4142(self, submitted_days_ago, status="Submitted"):
        now = now_datetime()
        frappe.db.sql(
            """
            INSERT INTO `tabDirect Debit Batch`
                (name, creation, modified, modified_by, owner, docstatus,
                 batch_date, batch_description, currency, status, batch_type,
                 total_amount, entry_count, submitted_on)
            VALUES
                (%(name)s, %(now)s, %(now)s, %(user)s, %(user)s, 0,
                 %(today)s, 'pain002 inbox health 4142', 'EUR', %(status)s, 'CORE',
                 0, 0, %(submitted_on)s)
            """,
            {
                "name": frappe.generate_hash(length=10),
                "now": now,
                "user": frappe.session.user,
                "today": frappe.utils.today(),
                "status": status,
                "submitted_on": now - timedelta(days=submitted_days_ago),
            },
        )

    def _seed_ack_4142(self, days_ago):
        now = now_datetime()
        frappe.db.sql(
            """
            INSERT INTO `tabSEPA Batch Upload Log`
                (name, creation, modified, modified_by, owner, docstatus,
                 batch_name, batch_status, bank_acknowledgement_time)
            VALUES
                (%(name)s, %(now)s, %(now)s, %(user)s, %(user)s, 0,
                 'pain002-inbox-4142', 'Acknowledged', %(ack)s)
            """,
            {
                "name": "SEPA-UPL-" + frappe.generate_hash(length=8),
                "now": now,
                "user": frappe.session.user,
                "ack": now - timedelta(days=days_ago),
            },
        )

    def _inbox_check_4142(self):
        from verenigingen.api.sepa_health import get_sepa_health

        result = get_sepa_health()
        return result, result["checks"]["pain002_inbox"]

    def test_not_configured_is_informational_and_does_not_degrade_health(self):
        if os.path.isdir(DEFAULT_INBOX_DIR):
            self.skipTest(f"{DEFAULT_INBOX_DIR} exists on this host, so the inbox counts as configured")
        # A submitted batch with no file at all would warn IF the inbox were configured.
        self._seed_batch_4142(submitted_days_ago=1)
        with patch.dict(frappe.conf):
            frappe.conf.pop("sepa_pain002_inbox", None)
            result, check = self._inbox_check_4142()

        self.assertFalse(check["configured"])
        self.assertIn("not configured", check["message"])
        self.assertTrue(check["healthy"])
        self.assertFalse(check["warning"])
        others_unhealthy = any(
            not c.get("healthy", True) for name, c in result["checks"].items() if name != "pain002_inbox"
        )
        self.assertEqual(result["status"], "degraded" if others_unhealthy else "healthy")

    def test_overdue_batch_with_no_file_since_warns_without_degrading_status(self):
        """Case B: a batch submitted 10 days ago and never acknowledged since."""
        self._configure_inbox_4142()
        self._seed_ack_4142(days_ago=30)
        self._seed_batch_4142(submitted_days_ago=10)

        result, check = self._inbox_check_4142()

        self.assertTrue(check["configured"])
        self.assertTrue(check["warning"])
        self.assertTrue(check["healthy"])
        self.assertEqual(check["inbox_dir"], self.inbox_4142)
        self.assertIn("1 batch(es) submitted more than 7 days ago, no file since", check["message"])
        # Visibility, not an alarm: the overall status ignores this warning.
        others_unhealthy = any(
            not c.get("healthy", True) for name, c in result["checks"].items() if name != "pain002_inbox"
        )
        self.assertEqual(result["status"], "degraded" if others_unhealthy else "healthy")

    def test_overdue_batch_warns_when_no_file_was_ever_processed(self):
        self._configure_inbox_4142()
        self._seed_batch_4142(submitted_days_ago=10)

        _result, check = self._inbox_check_4142()

        self.assertTrue(check["warning"])
        self.assertIsNone(check["last_processed"])

    def test_batch_submitted_an_hour_ago_does_not_warn_despite_an_old_file(self):
        """Case A: the ack is not due yet, so an old last file is no alarm."""
        self._configure_inbox_4142()
        self._seed_ack_4142(days_ago=8)
        self._seed_batch_4142(submitted_days_ago=1 / 24)

        _result, check = self._inbox_check_4142()

        self.assertFalse(check["warning"])

    def test_configured_with_recent_file_is_ok(self):
        self._configure_inbox_4142()
        self._seed_batch_4142(submitted_days_ago=10)
        self._seed_ack_4142(days_ago=1)

        _result, check = self._inbox_check_4142()

        self.assertTrue(check["configured"])
        self.assertFalse(check["warning"])
        self.assertIn("last file processed", check["message"])
        self.assertIsNotNone(check["last_processed"])

    def test_batch_followed_by_a_processed_file_does_not_warn(self):
        """Control: the old batch HAS a file since (ack after submission), so no warning."""
        self._configure_inbox_4142()
        self._seed_batch_4142(submitted_days_ago=30)
        self._seed_ack_4142(days_ago=20)

        _result, check = self._inbox_check_4142()

        self.assertFalse(check["warning"])

    def test_unsubmitted_batch_in_the_window_does_not_warn(self):
        """Control: an old Draft batch has a stray submitted_on but was never submitted."""
        self._configure_inbox_4142()
        self._seed_batch_4142(submitted_days_ago=10, status="Draft")

        _result, check = self._inbox_check_4142()

        self.assertFalse(check["warning"])

    def test_stale_days_is_read_from_site_config(self):
        self._seed_ack_4142(days_ago=30)
        self._seed_batch_4142(submitted_days_ago=8)

        self._configure_inbox_4142(sepa_pain002_stale_days=14)
        _result, lenient = self._inbox_check_4142()
        self._configure_inbox_4142(sepa_pain002_stale_days=5)
        _result, strict = self._inbox_check_4142()

        self.assertFalse(lenient["warning"])
        self.assertTrue(strict["warning"])

    def test_inbox_path_is_shown_to_staff_only(self):
        from verenigingen.api.sepa_health import _check_pain002_inbox

        self._configure_inbox_4142()
        staff = _check_pain002_inbox()
        self.addCleanup(frappe.set_user, frappe.session.user)
        frappe.set_user("Guest")
        guest = _check_pain002_inbox()

        self.assertEqual(staff["inbox_dir"], self.inbox_4142)
        self.assertNotIn("inbox_dir", guest)
        self.assertNotIn(self.inbox_4142, str(guest))
