"""A migrate must not leave a stale cached Verenigingen Email Configuration behind (#4306).

Patches rewrite ``tabEmail Notification Type`` rows with raw SQL, which does not invalidate the
parent's ``frappe.get_cached_doc`` entry (#4258), and frappe's migrate clears the cache BEFORE
patches, never after. So a worker that re-caches the config mid-migrate serves the pre-patch
routing/cooldowns for up to the 3600 s document-cache TTL. The ``after_migrate`` hook is the one
place that runs after every patch.

Real flow: a raw child-row UPDATE (what the patches do), then the hook exactly as
registered in hooks (resolved through ``frappe.get_hooks``), then the service's own read.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from verenigingen.services.communication.email_configuration_service import (
    get_email_configuration_service,
)

DOCTYPE = "Verenigingen Email Configuration"
HOOK_4306 = "verenigingen.setup.migrate_cache_setup.clear_patched_config_caches"


class TestAfterMigrateClearsConfigCache4306(FrappeTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(frappe.clear_document_cache, DOCTYPE, DOCTYPE)

    def _seed_row(self):
        config = frappe.get_single(DOCTYPE)
        if not config.notification_types:
            config.append(
                "notification_types", {"notification_key": "t4306", "label": "t4306", "category": "Admin"}
            )
            config.save()
        return frappe.get_single(DOCTYPE).notification_types[0]

    def test_hook_is_registered_for_after_migrate(self):
        self.assertIn(HOOK_4306, frappe.get_hooks("after_migrate"))

    def test_raw_patch_write_is_visible_after_the_hook_runs(self):
        row = self._seed_row()
        key, was = row.notification_key, int(row.enabled or 0)
        service = get_email_configuration_service()
        frappe.clear_document_cache(DOCTYPE, DOCTYPE)
        service._get_config()  # a worker re-caching the config mid-migrate

        # What the patches do: a raw UPDATE of the child row (no cache invalidation). Left uncommitted
        # (no bare commit in tests); the 4258 suite shows the cache is equally blind to it either way.
        frappe.db.sql("UPDATE `tabEmail Notification Type` SET enabled = %s WHERE name = %s", (1 - was, row.name))

        def cached_value():
            return int(service._get_config().get("notification_types", {"notification_key": key})[0].enabled or 0)

        self.assertEqual(cached_value(), was, "control: the raw write is invisible to the cache before the hook")
        for path in frappe.get_hooks("after_migrate"):
            if path == HOOK_4306:
                frappe.get_attr(path)()
        self.assertEqual(cached_value(), 1 - was, "the stale config survived the after_migrate hooks")

    def test_payments_settings_raw_singles_write_is_visible_after_the_hook_runs(self):
        """Same shape for the other cached Single patches write raw (tabSingles)."""
        payments = "Verenigingen Payments Settings"
        self.addCleanup(frappe.clear_document_cache, payments, payments)
        frappe.clear_document_cache(payments, payments)
        marker = "t4306-marker"
        frappe.get_cached_doc(payments)
        frappe.db.sql(
            "INSERT INTO tabSingles (doctype, field, value) VALUES (%s, 'dues_keywords', %s) "
            "ON DUPLICATE KEY UPDATE value = %s",
            (payments, marker, marker),
        )
        self.assertNotEqual(frappe.get_cached_doc(payments).dues_keywords, marker, "control: cache is blind")
        frappe.get_attr(HOOK_4306)()
        self.assertEqual(frappe.get_cached_doc(payments).dues_keywords, marker)
