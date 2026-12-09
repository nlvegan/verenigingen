"""
A key-first audience whose notification row is disabled resolves to nobody (#3717).

Maintainer ruling 2026-12-03: for a key-first audience ``enabled=0`` means nobody; an ENABLED row with an
empty recipient list still falls back to the defaults. Real Verenigingen Email Configuration rows and real
Users throughout; the key is a registry key (``chapter_join_request_national`` is not on develop yet).
Row state is written with ``_put_key_row`` (a direct row write, not the Desk form), which is the same row
the form saves.

Run:
    bench --site test_site_21 run-tests --app verenigingen \
        --module verenigingen.tests.payment.test_key_first_disabled_audience_3717
"""

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_sepa_literal_recipients import (
    _put_key_row,
    _restore_rows,
    _snapshot_rows,
)
from verenigingen.utils.notification_helpers import resolve_admin_recipients

CONFIG_DOCTYPE = "Verenigingen Email Configuration"
KEY = "sepa_batch_error"
ROLES = ["Verenigingen Administrator"]


class TestKeyFirstDisabledAudience3717(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        rows = _snapshot_rows()
        self.addCleanup(_restore_rows, rows)
        frappe.db.set_single_value(CONFIG_DOCTYPE, "admin_notification_emails", "")
        self.holder = f"holder-3717-{frappe.generate_hash(length=5)}@example.org"
        self.create_test_user(self.holder, roles=ROLES)
        self.a, self.b = "a-3717@example.org", "b-3717@example.org"

    def _resolve(self, **kwargs):
        return resolve_admin_recipients(
            notification_key=KEY, default_roles=ROLES, exclude_users=("Administrator",), **kwargs
        )

    def test_disabled_fixed_row_resolves_to_nobody(self):
        _put_key_row(KEY, "Fixed", fixed_recipients=f"{self.a}, {self.b}", enabled=0)
        self.assertEqual(self._resolve(key_first=True), [])

    def test_disabled_row_ignores_configured_admin_emails_and_extras(self):
        frappe.db.set_single_value(CONFIG_DOCTYPE, "admin_notification_emails", "cfg-3717@example.org")
        _put_key_row(KEY, "Fixed", fixed_recipients=self.a, enabled=0)
        self.assertEqual(self._resolve(key_first=True, extra_emails=["extra-3717@example.org"]), [])

    def test_disabled_empty_row_is_nobody_not_the_defaults(self):
        _put_key_row(KEY, "Fixed", fixed_recipients="", enabled=0)
        self.assertEqual(self._resolve(key_first=True), [])

    def test_control_enabled_fixed_row_resolves_to_its_recipients(self):
        _put_key_row(KEY, "Fixed", fixed_recipients=f"{self.a}, {self.b}", enabled=1)
        self.assertEqual(self._resolve(key_first=True), [self.a, self.b])

    def test_control_enabled_empty_row_still_falls_back_to_the_defaults(self):
        _put_key_row(KEY, "Fixed", fixed_recipients="", enabled=1)
        recipients = self._resolve(key_first=True)
        self.assertIn(self.holder, recipients)

    def test_control_key_without_a_row_still_falls_back_to_the_defaults(self):
        config = frappe.get_single(CONFIG_DOCTYPE)
        config.set("notification_types", [r for r in config.notification_types if r.notification_key != KEY])
        config.save()
        self.assertIn(self.holder, self._resolve(key_first=True))

    def test_control_non_key_first_call_is_unaffected_by_a_disabled_row(self):
        _put_key_row(KEY, "Fixed", fixed_recipients=f"{self.a}, {self.b}", enabled=0)
        self.assertEqual(self._resolve(key_first=False), [self.a, self.b])

    def test_send_keys_own_gate_is_unchanged(self):
        """The row's ``enabled`` still gates the send itself, as before."""
        from verenigingen.services.communication.email_configuration_service import (
            get_email_configuration_service,
        )

        _put_key_row(KEY, "Fixed", fixed_recipients=self.a, enabled=0)
        self.assertFalse(get_email_configuration_service().is_notification_enabled(KEY))
        _put_key_row(KEY, "Fixed", fixed_recipients=self.a, enabled=1)
        self.assertTrue(get_email_configuration_service().is_notification_enabled(KEY))
