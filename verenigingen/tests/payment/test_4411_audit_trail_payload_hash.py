"""
#4411: the audit trail's entry hash must cover the payload.

`ImmutableAuditTrail._calculate_entry_hash` hashed only the envelope (event_type, severity,
description, timestamp, sequence, previous_hash, user), so rewriting a stored row's `details`,
`entity_type`, `entity_id` or `context` still verified as `(True, [])`. Version 2 of the hash also
commits to the payload; a row without `hash_version` in its event_data is version 1 and keeps the old
formula, so chains written before the fix still verify.

Real flows: the real `ImmutableAuditTrail` writing real Mollie Audit Log rows and `verify_integrity`
reading them back. Stated shortcuts:
- tampering is a direct `frappe.db.set_value` on `event_data` (what an attacker with DB access does);
- legacy rows are written by a trail whose HASH_VERSION is forced to 1 and whose stored `hash_version`
  key is then removed from event_data, which is exactly the shape of a row written before the fix;
- the tombstone tests INJECT a fault: `Document.insert` raises for one entry's non-tombstone insert.

Run: scripts/testing/run_without_credentials.sh test_site_8 verenigingen.tests.payment.test_4411_audit_trail_payload_hash
"""

import hashlib
import json
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.core.compliance.audit_trail import (
    AuditEventType,
    AuditSeverity,
    ImmutableAuditTrail,
)


class UnserialisablePayload4411:
    def __repr__(self):
        return "<UnserialisablePayload4411 SENTINEL-4411>"


class TestAuditTrailPayloadHash4411(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        # the unserialisable and tombstone tests provoke the trail's own Error Log rows
        self.expectErrorLog("Audit Trail")
        self._rows_before_4411 = self._audit_row_names_4411()
        self._started_4411 = now_datetime()
        self.addCleanup(self._remove_rows_4411)

    def _audit_row_names_4411(self):
        return set(frappe.get_all("Mollie Audit Log", pluck="name"))

    def _remove_rows_4411(self):
        new = self._audit_row_names_4411() - self._rows_before_4411
        if new:
            frappe.db.delete("Mollie Audit Log", {"name": ["in", list(new)]})

    def _log_4411(self, trail, description, details=None, **kwargs):
        return trail.log_event(
            AuditEventType.PAYMENT_CREATED, AuditSeverity.INFO, description, details=details, **kwargs
        )

    def _row_4411(self, entry_hash):
        return frappe.get_all(
            "Mollie Audit Log", filters={"integrity_hash": entry_hash}, fields=["name", "event_data"]
        )[0]

    def _rewrite_event_data_4411(self, entry_hash, mutate):
        """Direct DB write, bypassing the DocType's immutability guard."""
        row = self._row_4411(entry_hash)
        data = json.loads(row.event_data)
        mutate(data)
        frappe.db.set_value("Mollie Audit Log", row.name, "event_data", json.dumps(data), update_modified=False)

    def _verify_4411(self, trail):
        return trail.verify_integrity(start_date=self._started_4411)

    def _write_chain_4411(self, trail, count=3):
        """A flushed chain whose entries carry a payload of every hashed kind."""
        hashes = [
            self._log_4411(
                trail,
                f"payload chain {i} 4411",
                {"amount": 10 + i, "nested": {"k": [1, 2, {"z": "a"}]}},
                entity_type="Payment",
                entity_id=f"tr_4411_{i}",
            )
            for i in range(count)
        ]
        trail._flush_buffer()
        return hashes

    # ---- tampering with a version-2 payload is detected

    def test_an_untampered_payload_chain_verifies(self):
        trail = ImmutableAuditTrail()
        self._log_4411(
            trail,
            "rich payload 4411",
            {"when": now_datetime(), "amount": Decimal("12.50"), "items": [{"a": 1}, {"b": None}]},
            entity_type="Payment",
            entity_id="tr_rich_4411",
        )
        self._write_chain_4411(trail)

        valid, errors = self._verify_4411(trail)

        self.assertEqual(errors, [])
        self.assertTrue(valid)

    def test_the_stored_row_is_a_version_2_row(self):
        """Control for the others: the rows really carry the version the tests rely on."""
        trail = ImmutableAuditTrail()
        hashes = self._write_chain_4411(trail, 1)

        self.assertEqual(json.loads(self._row_4411(hashes[0]).event_data)["hash_version"], 2)

    def _assert_tamper_detected_4411(self, mutate):
        trail = ImmutableAuditTrail()
        hashes = self._write_chain_4411(trail)
        self.assertEqual(self._verify_4411(trail), (True, []), "the chain must verify before tampering")

        self._rewrite_event_data_4411(hashes[1], mutate)

        valid, errors = self._verify_4411(trail)
        self.assertFalse(valid)
        name = self._row_4411(hashes[1]).name
        self.assertEqual([e for e in errors if name in e], [f"Integrity check failed for entry {name}"])

    def test_rewriting_details_is_detected(self):
        self._assert_tamper_detected_4411(lambda d: d["details"].update({"amount": 1, "extra": "TAMPERED"}))

    def test_rewriting_a_deeply_nested_detail_is_detected(self):
        self._assert_tamper_detected_4411(lambda d: d["details"]["nested"]["k"][2].update({"z": "b"}))

    def test_rewriting_entity_id_is_detected(self):
        self._assert_tamper_detected_4411(lambda d: d.update({"entity_id": "X"}))

    def test_rewriting_entity_type_is_detected(self):
        self._assert_tamper_detected_4411(lambda d: d.update({"entity_type": "Other"}))

    def test_rewriting_context_is_detected(self):
        self._assert_tamper_detected_4411(lambda d: d["context"].update({"site": "elsewhere"}))

    def test_clearing_the_payload_is_detected(self):
        self._assert_tamper_detected_4411(lambda d: d.update({"details": {}, "entity_id": None}))

    def test_downgrading_the_version_to_hide_a_payload_edit_is_detected(self):
        """Dropping `hash_version` makes the row look like version 1, whose formula ignores the payload.
        The stored hash was computed under version 2, so the old formula does not reproduce it."""

        def downgrade(data):
            data["details"]["amount"] = 1
            del data["hash_version"]

        self._assert_tamper_detected_4411(downgrade)

    def test_an_unknown_version_is_reported(self):
        trail = ImmutableAuditTrail()
        hashes = self._write_chain_4411(trail)

        self._rewrite_event_data_4411(hashes[1], lambda d: d.update({"hash_version": 99}))

        valid, errors = self._verify_4411(trail)
        self.assertFalse(valid)
        self.assertTrue(any("unknown hash_version 99" in e for e in errors), errors)

    # ---- chains written before the fix keep verifying

    def _write_legacy_chain_4411(self, trail, count=2):
        """Rows exactly as the pre-fix code wrote them: version-1 formula, no `hash_version` key."""
        legacy_hashes = []
        with patch.object(ImmutableAuditTrail, "HASH_VERSION", 1):
            for i in range(count):
                legacy_hashes.append(
                    self._log_4411(trail, f"legacy {i} 4411", {"amount": i}, entity_id=f"old_{i}")
                )
            trail._flush_buffer()
        for entry_hash in legacy_hashes:
            self._rewrite_event_data_4411(entry_hash, lambda d: d.pop("hash_version"))
        return legacy_hashes

    def test_the_legacy_formula_is_pinned_independently_of_the_code(self):
        """A version-1 hash is the sha256 of the sorted-key envelope JSON, nothing more."""
        trail = ImmutableAuditTrail()
        envelope = {
            "event_type": "payment_created",
            "severity": "info",
            "description": "pinned",
            "timestamp": "2026-01-02T03:04:05.000006",
            "sequence": 7,
            "previous_hash": None,
            "user": "Administrator",
        }
        expected = hashlib.sha256(json.dumps(envelope, sort_keys=True).encode("utf-8")).hexdigest()

        entry = dict(envelope, details={"a": 1}, entity_type="x", entity_id="y", context={"c": 1})
        self.assertEqual(trail._calculate_entry_hash(entry), expected)

    def test_a_legacy_chain_still_verifies(self):
        trail = ImmutableAuditTrail()
        self._write_legacy_chain_4411(trail)

        self.assertEqual(self._verify_4411(trail), (True, []))

    def test_a_mixed_chain_of_legacy_then_new_rows_verifies(self):
        trail = ImmutableAuditTrail()
        legacy = self._write_legacy_chain_4411(trail)
        new = self._write_chain_4411(trail)

        self.assertNotIn("hash_version", json.loads(self._row_4411(legacy[0]).event_data))
        self.assertEqual(json.loads(self._row_4411(new[0]).event_data)["hash_version"], 2)
        self.assertEqual(self._verify_4411(trail), (True, []))

    def test_the_envelope_of_a_legacy_row_is_still_protected_in_a_mixed_chain(self):
        trail = ImmutableAuditTrail()
        legacy = self._write_legacy_chain_4411(trail)
        self._write_chain_4411(trail)

        frappe.db.set_value(
            "Mollie Audit Log", self._row_4411(legacy[0]).name, "description", "TAMPERED", update_modified=False
        )

        valid, errors = self._verify_4411(trail)
        self.assertFalse(valid)
        self.assertTrue(errors)

    def test_a_new_row_after_a_legacy_row_links_to_it(self):
        """The version-2 row's previous_hash is the legacy row's hash, and breaking that link is caught."""
        trail = ImmutableAuditTrail()
        legacy = self._write_legacy_chain_4411(trail, 1)
        new = self._write_chain_4411(trail, 1)

        self.assertEqual(json.loads(self._row_4411(new[0]).event_data)["previous_hash"], legacy[0])
        self._rewrite_event_data_4411(new[0], lambda d: d.update({"previous_hash": "0" * 64}))
        self.assertFalse(self._verify_4411(trail)[0])

    # ---- #4378's markers stay verifiable

    def test_an_unserialisable_marker_in_a_chain_verifies(self):
        trail = ImmutableAuditTrail()
        self._log_4411(trail, "before 4411", {"amount": 1})
        poison = self._log_4411(trail, "poison 4411", {"payload": UnserialisablePayload4411()})
        self._log_4411(trail, "after 4411", {"amount": 2})
        trail._flush_buffer()

        stored = json.loads(self._row_4411(poison).event_data)
        self.assertEqual(stored["details"], {"details_unserialisable": True})
        self.assertNotIn("SENTINEL-4411", json.dumps(stored))
        self.assertEqual(self._verify_4411(trail), (True, []))

    def test_the_unserialisable_marker_cannot_be_swapped_for_other_details(self):
        trail = ImmutableAuditTrail()
        poison = self._log_4411(trail, "poison 4411", {"payload": UnserialisablePayload4411()})
        self._log_4411(trail, "after 4411", {"amount": 2})
        trail._flush_buffer()

        self._rewrite_event_data_4411(poison, lambda d: d.update({"details": {"amount": 999}}))

        self.assertFalse(self._verify_4411(trail)[0])

    def _insert_failing_4411(self, failing_hash):
        original = Document.insert

        def insert(doc, *args, **kwargs):
            if (
                doc.doctype == "Mollie Audit Log"
                and doc.integrity_hash == failing_hash
                and "tombstone" not in (doc.event_data or "")
            ):
                raise frappe.ValidationError("injected insert failure 4411")
            return original(doc, *args, **kwargs)

        return patch.object(Document, "insert", insert)

    def _write_chain_with_tombstone_4411(self, trail):
        """FAULT INJECTED: the second of three entries never inserts (only its tombstone does)."""
        hashes = [
            self._log_4411(trail, f"tomb chain {i} 4411", {"amount": i}, entity_id=f"tr_{i}") for i in range(3)
        ]
        with self._insert_failing_4411(hashes[1]):
            for _ in range(ImmutableAuditTrail.MAX_FLUSH_ATTEMPTS + 1):
                trail._flush_buffer()
        self.assertEqual(trail.buffer, [])
        return hashes

    def test_a_tombstone_in_a_chain_verifies(self):
        trail = ImmutableAuditTrail()
        hashes = self._write_chain_with_tombstone_4411(trail)

        stored = json.loads(self._row_4411(hashes[1]).event_data)
        self.assertIs(stored["details"]["tombstone"], True)
        self.assertEqual(self._verify_4411(trail), (True, []))

    def test_a_tombstone_cannot_be_given_another_payload(self):
        """The digest in a tombstone stands in for the payload it replaced; it must not let a different
        payload ride along."""
        for mutate in (
            lambda d: d.update({"entity_id": "SMUGGLED"}),
            lambda d: d["details"].update({"note": "SMUGGLED"}),
            lambda d: d["context"].update({"site": "SMUGGLED"}),
            lambda d: d["details"].update({"payload_digest": "0" * 64}),
        ):
            with self.subTest(mutate=mutate):
                self._remove_rows_4411()
                trail = ImmutableAuditTrail()
                hashes = self._write_chain_with_tombstone_4411(trail)
                self.assertEqual(self._verify_4411(trail), (True, []))

                self._rewrite_event_data_4411(hashes[1], mutate)

                self.assertFalse(self._verify_4411(trail)[0])

    def test_a_row_cannot_be_replaced_by_a_forged_tombstone_of_another_payload(self):
        """Turning an intact row into a tombstone with a digest of other content is detected."""
        trail = ImmutableAuditTrail()
        hashes = self._write_chain_4411(trail)

        self._rewrite_event_data_4411(
            hashes[1],
            lambda d: d.update(
                {
                    "details": {"tombstone": True, "reason": "x", "payload_digest": "1" * 64},
                    "entity_type": None,
                    "entity_id": None,
                    "context": {},
                }
            ),
        )

        self.assertFalse(self._verify_4411(trail)[0])

    # ---- nits round: Error Log behaviour, tombstone listing, reserved key, non-finite floats

    def _unserialisable_error_logs_4411(self):
        return frappe.db.sql(
            "SELECT name, method, error FROM `tabError Log` WHERE method LIKE %s ORDER BY name",
            ("Audit Trail details unserialisable%",),
            as_dict=True,
        )

    def test_an_unserialisable_value_writes_one_error_log_row_naming_only_the_class(self):
        before = {r.name for r in self._unserialisable_error_logs_4411()}

        self._log_4411(ImmutableAuditTrail(), "log row 4411", {"payload": UnserialisablePayload4411()})

        new = [r for r in self._unserialisable_error_logs_4411() if r.name not in before]
        self.assertEqual(len(new), 1, new)
        self.assertIn("TypeError", new[0].error)
        self.assertNotIn("SENTINEL-4411", f"{new[0].method} {new[0].error}")

    def test_a_clean_entry_writes_no_unserialisable_error_log_row(self):
        before = len(self._unserialisable_error_logs_4411())

        self._log_4411(ImmutableAuditTrail(), "clean 4411", {"amount": 1})

        self.assertEqual(len(self._unserialisable_error_logs_4411()), before)

    def test_tombstones_are_listed_without_being_errors(self):
        trail = ImmutableAuditTrail()
        hashes = self._write_chain_with_tombstone_4411(trail)
        name = self._row_4411(hashes[1]).name

        valid, errors, tombstones = trail.verify_integrity_with_tombstones(start_date=self._started_4411)

        self.assertTrue(valid)
        self.assertEqual(errors, [])
        self.assertEqual([t["name"] for t in tombstones], [name])
        self.assertEqual(self._verify_4411(trail), (True, []), "the two-value contract is unchanged")

    def test_a_chain_without_tombstones_lists_none(self):
        trail = ImmutableAuditTrail()
        self._write_chain_4411(trail)

        self.assertEqual(trail.verify_integrity_with_tombstones(start_date=self._started_4411), (True, [], []))

    def test_a_caller_detail_named_tombstone_verifies_clean_and_is_not_listed(self):
        trail = ImmutableAuditTrail()
        hashes = [
            self._log_4411(trail, "caller tomb 4411", {"tombstone": True, "note": "mine"}, entity_id="e"),
            self._log_4411(trail, "after 4411", {"amount": 1}),
        ]
        trail._flush_buffer()

        valid, errors, tombstones = trail.verify_integrity_with_tombstones(start_date=self._started_4411)

        self.assertEqual((valid, errors, tombstones), (True, [], []))
        stored = json.loads(self._row_4411(hashes[0]).event_data)["details"]
        self.assertEqual(stored, {"caller_tombstone": True, "note": "mine"})

    def test_a_non_finite_float_is_stored_on_the_first_flush_and_verifies(self):
        trail = ImmutableAuditTrail()
        nan_hash = self._log_4411(trail, "nan 4411", {"ratio": float("nan"), "big": float("inf")})
        self._log_4411(trail, "after nan 4411", {"amount": 1})

        trail._flush_buffer()

        self.assertEqual(trail.buffer, [])
        self.assertEqual(
            json.loads(self._row_4411(nan_hash).event_data)["details"], {"details_unserialisable": True}
        )
        self.assertEqual(trail.verify_integrity_with_tombstones(start_date=self._started_4411), (True, [], []))
