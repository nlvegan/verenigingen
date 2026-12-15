"""EmailConfigurationService._get_config really caches the configuration (#4258).

The method's docstring claimed caching while it reloaded the Single (DocType exists + tabSingles +
Email Notification Type child rows) on every call, 2-3 times per mail. These tests count the real
SQL the config tables receive through the real service, and then drive every writer that exists
(doc.save, set_single_value, db.set_value on the Single, rollback) to show the cache never serves a
value older than the write.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.services.communication.email_configuration_service import (
    get_email_configuration_service,
)
from verenigingen.tests.utils.query_counter import count_queries

DOCTYPE = "Verenigingen Email Configuration"
CONFIG_TABLES = ("tabSingles", "tabEmail Notification Type", "tabDocType")


def _config_queries_4258(counter):
    """Queries that load the Single: tabSingles rows for the config, its child table, or the DocType probe."""
    return [
        q
        for q in counter.queries
        if any(t in q for t in CONFIG_TABLES) and ("Email Configuration" in q or "Email Notification Type" in q)
    ]


def _warm_4258(service):
    frappe.clear_document_cache(DOCTYPE, DOCTYPE)
    service.is_email_enabled()


class TestEmailConfigRequestCache4258(FrappeTestCase):
    def setUp(self):
        super().setUp()
        self.service = get_email_configuration_service()
        self.addCleanup(frappe.clear_document_cache, DOCTYPE, DOCTYPE)
        original = frappe.get_single(DOCTYPE).master_email_enabled
        self.addCleanup(frappe.db.set_single_value, DOCTYPE, "master_email_enabled", original)

    def test_repeated_reads_in_one_request_do_not_reload_the_config(self):
        """The three reads one mandate mail makes (#4258 comment) cost zero config queries once warm."""
        _warm_4258(self.service)
        with count_queries() as counter:
            self.service._is_suppressed()
            self.service.is_email_enabled()
            self.service.filter_recipients_by_preferences([])  # empty input returns early: no config read
            self.service.filter_recipients_by_preferences(["a@example.com"])
            self.service.get_notification_config("payment_reminder_friendly")
        self.assertEqual(
            _config_queries_4258(counter), [], "the config was reloaded although nothing wrote it"
        )

    def test_set_single_value_is_seen_by_the_next_read(self):
        """Writer: db.set_single_value (no controller hook runs)."""
        frappe.db.set_single_value(DOCTYPE, "master_email_enabled", 1)
        _warm_4258(self.service)
        self.assertTrue(self.service.is_email_enabled(), "control: warm read sees the enabled state")
        frappe.db.set_single_value(DOCTYPE, "master_email_enabled", 0)
        self.assertFalse(self.service.is_email_enabled(), "a stale cached config survived set_single_value")
        frappe.db.set_single_value(DOCTYPE, "master_email_enabled", 1)
        self.assertTrue(self.service.is_email_enabled())

    def test_doc_save_is_seen_by_the_next_read(self):
        """Writer: doc.save() through the controller."""
        frappe.db.set_single_value(DOCTYPE, "master_email_enabled", 1)
        _warm_4258(self.service)
        self.assertTrue(self.service.is_email_enabled())
        config = frappe.get_single(DOCTYPE)
        config.master_email_enabled = 0
        config.save()
        self.assertFalse(self.service.is_email_enabled(), "a stale cached config survived doc.save()")

    def test_db_set_value_is_seen_by_the_next_read(self):
        """Writer: frappe.db.set_value on the Single."""
        frappe.db.set_single_value(DOCTYPE, "master_email_enabled", 1)
        _warm_4258(self.service)
        self.assertTrue(self.service.is_email_enabled())
        frappe.db.set_value(DOCTYPE, DOCTYPE, "master_email_enabled", 0)
        self.assertFalse(self.service.is_email_enabled(), "a stale cached config survived db.set_value")

    def test_a_rollback_does_not_leave_the_rolled_back_value_cached(self):
        """A write read back inside the transaction (so cached) must not outlive the rollback."""
        committed = int(frappe.db.get_single_value(DOCTYPE, "master_email_enabled") or 0)
        frappe.db.set_single_value(DOCTYPE, "master_email_enabled", 1 - committed)
        self.assertEqual(
            int(self.service._get_config().master_email_enabled),
            1 - committed,
            "control: the uncommitted write is read",
        )
        frappe.db.rollback()
        self.assertEqual(
            int(self.service._get_config().master_email_enabled),
            committed,
            "the rolled-back value stayed cached",
        )
