"""#4201 slice 2: identity / dedupe keys are sha256, not md5 (CodeQL py/weak-sensitive-data-hashing).

Each test drives the real function and compares with a digest derived here from hashlib, cut the way
the site cuts it, plus the contract the key has to keep (dedupe still dedupes, the name still fits).
"""

import hashlib
import json
from datetime import datetime
from unittest.mock import patch

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.address_matching.dutch_address_normalizer import AddressFingerprintCollisionHandler
from verenigingen.verenigingen_payments.core.response_cache import ResponseCache
from verenigingen.verenigingen_payments.utils import payment_gateways as pg
from verenigingen.verenigingen_payments.utils.sepa_race_condition_manager import (
    SEPABatchRaceConditionManager,
    SEPADistributedLock,
)


def _hex_4201b(algo, text):
    return getattr(hashlib, algo)(text.encode()).hexdigest()


class _StopAfterLockName4201b(Exception):
    pass


class TestSha256IdentityKeys4201b(EnhancedTestCase):
    def test_donor_sync_hash_is_sha256_and_tracks_field_changes(self):
        from verenigingen.verenigingen.doctype.donor.donor import Donor

        donor = frappe.new_doc("Donor")
        donor.donor_name = "Hash Tester"
        donor.donor_email = "a@example.org"
        first = Donor._calculate_sync_hash(donor)
        self.assertEqual(first, _hex_4201b("sha256", "Hash Tester|a@example.org|"))
        donor.donor_email = "b@example.org"
        self.assertNotEqual(first, Donor._calculate_sync_hash(donor))

    def test_response_cache_set_get_and_invalidate_agree_on_the_params_hash(self):
        cache = ResponseCache()
        params = {"limit": 10, "from": "2026-01-01"}
        other = {"limit": 20}
        cache.set("settlements", params, "Settlement", "v1")
        cache.set("settlements", other, "Settlement", "v2")
        key = cache._generate_cache_key("settlements", params, "Settlement")
        params_json = json.dumps(params, sort_keys=True)
        self.assertEqual(key, f"settlements:{_hex_4201b('sha256', params_json)[:8]}:Settlement")
        self.assertEqual(cache.get("settlements", params, "Settlement"), "v1")
        # invalidate() and _generate_cache_key() share _params_hash (#4216), so they agree by construction
        self.assertEqual(cache.invalidate("settlements", params), 1)
        self.assertIsNone(cache.get("settlements", params, "Settlement"))
        self.assertEqual(cache.get("settlements", other, "Settlement"), "v2")

    def test_member_create_lock_name_is_sha256_stable_per_identifier_and_fits_64(self):
        from verenigingen.services.csv_import.member_import_service import MemberImportService

        service = MemberImportService()
        seen = []

        def spy(lock_name, row_num):
            seen.append(lock_name)
            return False  # fail-safe branch: no lock, no existing member -> "failed", nothing is created

        for email in ("Someone@Example.org", "  someone@example.org ", "other@example.org"):
            with patch.object(service, "_acquire_advisory_lock", side_effect=spy):
                outcome, _name = service._create_new_member({"email": email}, "IMP-4201B", False, 1)
            self.assertTrue(outcome.startswith("failed"), outcome)
        self.assertEqual(seen[0], seen[1])  # same person, same lock: concurrent imports still serialise
        self.assertEqual(seen[0], "member_create_" + _hex_4201b("sha256", "someone@example.org")[:16])
        self.assertLessEqual(len(seen[0]), 64)  # GET_LOCK name cap
        self.assertNotEqual(seen[2], seen[0])

    def test_sepa_session_id_is_sha256_16(self):
        lock = SEPADistributedLock()
        with patch(
            "verenigingen.verenigingen_payments.utils.sepa_race_condition_manager.time.time",
            return_value=1234.5,
        ), patch(
            "verenigingen.verenigingen_payments.utils.sepa_race_condition_manager.random.randint",
            return_value=4242,
        ):
            session_id = lock._generate_session_id()
        data = f"{frappe.session.user}:{frappe.local.site}:1234500:4242"
        self.assertEqual(session_id, _hex_4201b("sha256", data)[:16])

    def test_sepa_batch_resource_is_sha256_order_independent_and_fits_column(self):
        manager = SEPABatchRaceConditionManager()
        seen = []

        def spy(**kwargs):
            seen.append(kwargs["resource"])
            raise _StopAfterLockName4201b

        for names in (["SINV-2", "SINV-1"], ["SINV-1", "SINV-2"], ["SINV-1", "SINV-3"]):
            batch = {"invoice_list": [{"invoice": n} for n in names]}
            with patch.object(manager.lock_manager, "acquire_lock", side_effect=spy):
                with self.assertRaises(_StopAfterLockName4201b):
                    manager.create_batch_with_race_protection(batch)
        self.assertEqual(seen[0], seen[1])  # the same invoice set must collide on one lock
        self.assertNotEqual(seen[0], seen[2])
        self.assertEqual(seen[0], "batch_creation_" + _hex_4201b("sha256", str(["SINV-1", "SINV-2"]))[:16])
        self.assertLessEqual(len(seen[0]), 255)  # tabSEPA_Distributed_Lock.resource varchar(255)

    def test_fingerprint_fallback_suffix_is_sha256_two_hex_chars(self):
        base = "ab" * 8 + "00"
        with patch.object(
            AddressFingerprintCollisionHandler, "detect_collision", return_value=True
        ), patch("time.time", return_value=1700000000.123):
            resolved = AddressFingerprintCollisionHandler.resolve_collision(base, "Straat 1", "Utrecht")
        expected = _hex_4201b("sha256", str(1700000000.123))[:2]
        self.assertEqual(resolved, f"{base[:-2]}{expected}")
        self.assertEqual(len(resolved), len(base))

    def test_webhook_processing_log_hash_is_sha256_and_unique_per_call(self):
        fixed = datetime(2026, 12, 11, 10, 0, 0)
        payload = {"id": "tr_4201b"}
        with patch("frappe.utils.now_datetime", return_value=fixed):
            pg._create_webhook_processing_log(
                webhook_id="tr_4201b", webhook_type="payment", status="success", payload=payload
            )
        rows = frappe.get_all(
            "Webhook Processing Log",
            filters={"webhook_id": "tr_4201b"},
            fields=["name", "webhook_hash"],
        )
        self.assertEqual(len(rows), 1)
        self.track_doc("Webhook Processing Log", rows[0]["name"])
        self.assertEqual(rows[0]["webhook_hash"], _hex_4201b("sha256", f"tr_4201b_{payload}_{fixed}"))
        # unique-indexed column: a second log for the same webhook at a later time must still insert
        pg._create_webhook_processing_log(
            webhook_id="tr_4201b", webhook_type="payment", status="success", payload=payload
        )
        rows = frappe.get_all("Webhook Processing Log", filters={"webhook_id": "tr_4201b"}, pluck="name")
        for name in rows:
            self.track_doc("Webhook Processing Log", name)
        self.assertEqual(len(rows), 2)
