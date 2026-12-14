"""#4201: identity keys are sha256, not sha1/md5 (CodeQL py/weak-sensitive-data-hashing).

Each test calls the real key function and compares with a digest derived here from hashlib, truncated
the way the site truncates. The csv import lock name is also kept within the documented 64-character
GET_LOCK limit (a MySQL 5.7+ rule; MariaDB 10.11 accepts longer names, so the length assertion is
what holds the limit, and the acquisition only shows the real lock path works).
"""

import hashlib
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from verenigingen.mijnrood_sync.services.event_application import config_fault_alerts, member_step_alerts
from verenigingen.services.communication.email_configuration_service import EmailConfigurationService
from verenigingen.utils import csv_import_processor
from verenigingen.utils.db_advisory_lock import get_lock, is_lock_held, release_lock
from verenigingen.verenigingen_payments.utils.sepa_race_condition_manager import SEPADistributedLock


def _hex(algo, text):
    return getattr(hashlib, algo)(text.encode()).hexdigest()


class TestSha256IdentityKeys4201(IntegrationTestCase):
    def test_step_failed_claim_uses_sha256_16(self):
        step = "volunteer"
        key = member_step_alerts.step_failed_claim(step, "Assoc-Member-1", " boom ")
        parts = (member_step_alerts.key_for(step), step, "Assoc-Member-1", "boom")
        expected = frappe.cache.make_key(
            f"{member_step_alerts.key_for(step)}:{_hex('sha256', chr(31).join(parts))[:16]}"
        )
        self.assertEqual(key, expected)
        self.assertNotEqual(key, frappe.cache.make_key(
            f"{member_step_alerts.key_for(step)}:{_hex('sha1', chr(31).join(parts))[:16]}"))

    def test_config_fault_claim_uses_sha256_16(self):
        key = config_fault_alerts.division_unmapped_claim(42, "no chapter")
        digest = _hex("sha256", chr(31).join(("42", "no chapter")))[:16]
        self.assertEqual(
            key, frappe.cache.make_key(f"{config_fault_alerts.DIVISION_UNMAPPED_KEY}:{digest}")
        )

    def test_email_cooldown_key_uses_sha256_12(self):
        key = EmailConfigurationService()._get_cooldown_cache_key("k", "Some.One@Example.org")
        self.assertEqual(key, f"email_cooldown:k:{_hex('sha256', 'some.one@example.org')[:12]}")

    def test_sepa_lock_id_uses_sha256_and_fits_column(self):
        lock = SEPADistributedLock()
        with patch(
            "verenigingen.verenigingen_payments.utils.sepa_race_condition_manager.time.time",
            return_value=1234.5,
        ):
            lock_id = lock._generate_lock_id("res", "exclusive")
        self.assertEqual(lock_id, _hex("sha256", f"res:exclusive:{lock.session_id}:1234500"))
        self.assertLessEqual(len(lock_id), 255)  # tabSEPA_Distributed_Lock.lock_id varchar(255)

    def test_csv_import_lock_name_is_sha256_within_64_and_acquirable(self):
        name = csv_import_processor.import_run_lock_name("Member CSV Import", "IMP-0001")
        key = f"{frappe.local.site}|Member CSV Import|IMP-0001"
        self.assertLessEqual(len(name), 64)
        self.assertTrue(get_lock(name, 0))  # the real lock path acquires it (MariaDB would also take >64)
        try:
            self.assertTrue(is_lock_held(name))
        finally:
            release_lock(name)
        self.assertEqual(name, "csvimport:" + _hex("sha256", key)[:54])
