"""
#4378 (defects 1 and 2): the audit trail flush.

1. BalanceMonitor's private ImmutableAuditTrail was never flushed, so the monitoring_check and
   automated_action events of a scheduled cycle never reached `Mollie Audit Log`.
2. `_flush_buffer` cleared the buffer only when every insert succeeded, so one failing entry made every
   later flush re-insert the already written prefix (duplicate chain rows, one Error Log row per retry).

Real flows: the scheduler entry point `run_balance_monitoring` and the real `ImmutableAuditTrail`.
Stated stubs: the Mollie clients (`BalancesClient`, `SettlementsClient`) and `get_mollie_config`, at the
gateway boundary only; the balances are SimpleNamespace stand-ins. The transient-failure tests INJECT a
fault: `Document.insert` raises for chosen entry hashes. Everything else is real.

Run: scripts/testing/run_without_credentials.sh test_site_2 verenigingen.tests.payment.test_4378_audit_trail_flush
"""

import re
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import frappe
import MySQLdb
import MySQLdb.cursors
from frappe.model.document import Document
from frappe.utils import now_datetime

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.core.compliance.audit_trail import (
    AuditEventType,
    AuditSeverity,
    ImmutableAuditTrail,
)
from verenigingen.verenigingen_payments.monitoring import balance_monitor

# Error Log titles written by the flush: the old code's swapped call put the message in `method`.
_FLUSH_ERROR_LOG_METHODS_4378 = ("Audit Trail%", "Failed to flush audit buffer%")


def _count_flush_error_logs_4378():
    return frappe.db.sql(
        "SELECT COUNT(*) FROM `tabError Log` WHERE method LIKE %s OR method LIKE %s",
        _FLUSH_ERROR_LOG_METHODS_4378,
    )[0][0]


_AUDIT_INSERT_4378 = re.compile(r"^\s*insert\s+into\s+`tabMollie Audit Log`", re.I)


@contextmanager
def _driver_error_on_nth_audit_insert_4378(nth, code):
    """DRIVER-LEVEL FAULT: raise MariaDB error ``code`` from MySQLdb's Cursor.execute on the ``nth``
    INSERT into `tabMollie Audit Log`, once, and do NOT roll anything back: a 1205 undoes only the
    failing statement, so the rows inserted earlier in the same transaction stay live. Injected below
    frappe.db.sql, which maps 1205/1213 to QueryTimeoutError/QueryDeadlockError itself."""
    seen = []
    real = MySQLdb.cursors.BaseCursor.execute

    def execute(self, query, args=None):
        text = query.decode() if isinstance(query, bytes) else str(query)
        if _AUDIT_INSERT_4378.match(text):
            seen.append(text)
            if len(seen) == nth:
                raise MySQLdb.OperationalError(code, "Lock wait timeout exceeded")
        return real(self, query, args)

    with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
        yield seen


@contextmanager
def _driver_error_on_truncated_tombstone_4378(code):
    """DRIVER-LEVEL FAULT: raise MariaDB error ``code`` from MySQLdb's Cursor.execute for every INSERT
    into `tabMollie Audit Log` whose values carry a truncated tombstone (`truncated_fields`), so the
    second-stage tombstone fails while every other insert is real."""
    seen = []
    real = MySQLdb.cursors.BaseCursor.execute

    def execute(self, query, args=None):
        text = query.decode() if isinstance(query, bytes) else str(query)
        if _AUDIT_INSERT_4378.match(text) and "truncated_fields" in f"{text} {args}":
            seen.append(text)
            raise MySQLdb.OperationalError(code, "injected 4378 truncated tombstone")
        return real(self, query, args)

    with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
        yield seen


class TestAuditTrailFlush4378(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        frappe.set_user("Administrator")
        # these tests provoke the flush's own Error Log rows (MyISAM; the guard removes them afterwards)
        self.expectErrorLog("Audit Trail", "Failed to flush audit buffer")
        self._rows_before_4378 = self._audit_row_names_4378()
        self._error_logs_before_4378 = _count_flush_error_logs_4378()
        self._started_4378 = now_datetime()
        self.addCleanup(self._remove_rows_4378)

    def _audit_row_names_4378(self):
        return set(frappe.get_all("Mollie Audit Log", pluck="name"))

    def _remove_rows_4378(self):
        new = self._audit_row_names_4378() - self._rows_before_4378
        if new:
            frappe.db.delete("Mollie Audit Log", {"name": ["in", list(new)]})

    def _new_flush_error_logs_4378(self):
        return _count_flush_error_logs_4378() - self._error_logs_before_4378

    def _rows_for_4378(self, *hashes):
        return frappe.get_all(
            "Mollie Audit Log",
            filters={"integrity_hash": ["in", list(hashes)]},
            fields=["name", "integrity_hash", "event_type", "event_data"],
        )

    # ---- defect 1: the scheduler entry point persists the monitor's events

    def _run_scheduled_cycle_4378(self, available):
        balance = SimpleNamespace(
            id="bal_4378",
            currency="EUR",
            available_amount=SimpleNamespace(decimal_value=str(available), currency="EUR"),
            pending_amount=SimpleNamespace(decimal_value="0.00", currency="EUR"),
        )
        original_config = balance_monitor.BalanceMonitor._load_monitoring_config

        def config_without_predictions(monitor):
            config = original_config(monitor)
            config["predictive_enabled"] = False
            return config

        with (
            patch.object(balance_monitor, "get_mollie_config") as config,
            patch.object(balance_monitor, "BalancesClient") as balances,
            patch.object(balance_monitor, "SettlementsClient") as settlements,
            patch.object(
                balance_monitor.BalanceMonitor, "_load_monitoring_config", config_without_predictions
            ),
        ):
            config.return_value.is_backend_api_enabled.return_value = True
            balances.return_value.list_balances.return_value = [balance]
            settlements.return_value.get_next_settlement.return_value = None
            return balance_monitor.run_balance_monitoring()

    def _new_monitor_rows_4378(self):
        rows = frappe.get_all(
            "Mollie Audit Log",
            filters={"event_type": ["in", ["monitoring_check", "automated_action"]]},
            fields=["name", "event_type", "integrity_hash", "event_data"],
        )
        return [r for r in rows if r.name not in self._rows_before_4378]

    def test_a_scheduled_cycle_persists_its_audit_events(self):
        result = self._run_scheduled_cycle_4378("50.00")  # below critical_balance_eur: payout hold

        self.assertEqual(result["status"], "success", result.get("error"))
        rows = self._new_monitor_rows_4378()
        self.assertEqual(sorted(r.event_type for r in rows), ["automated_action", "monitoring_check"])

    def test_a_scheduled_cycle_chain_verifies(self):
        self._run_scheduled_cycle_4378("50.00")

        valid, errors = ImmutableAuditTrail().verify_integrity(start_date=self._started_4378)

        self.assertEqual(errors, [])
        self.assertTrue(valid)

    def test_a_cycle_with_nothing_to_report_still_persists_the_monitoring_check(self):
        """Control: a healthy balance takes no action, so exactly one event (not two) is stored."""
        self._run_scheduled_cycle_4378("5000.00")

        self.assertEqual([r.event_type for r in self._new_monitor_rows_4378()], ["monitoring_check"])

    # ---- defect 2: a flush never re-inserts what it already wrote

    def _log_4378(self, trail, description, details=None):
        return trail.log_event(
            AuditEventType.PAYMENT_CREATED, AuditSeverity.INFO, description, details=details
        )

    def test_an_unserialisable_entry_is_stored_once_and_does_not_block_later_flushes(self):
        trail = ImmutableAuditTrail()
        good = self._log_4378(trail, "good 4378", {"amount": 5})
        poison_secret = "POISON-SENTINEL-4378"

        class Unserialisable:
            def __repr__(self):
                return f"<Unserialisable {poison_secret}>"

        poison = self._log_4378(trail, "poison 4378", {"payload": Unserialisable()})
        after = self._log_4378(trail, "after 4378", {"amount": 6})

        for _ in range(3):
            trail._flush_buffer()

        rows = {r.integrity_hash: r for r in self._rows_for_4378(good, poison, after)}
        self.assertEqual(len(self._rows_for_4378(good)), 1, "the entry written before the poison was re-inserted")
        self.assertEqual(len(self._rows_for_4378(poison)), 1)
        self.assertEqual(len(self._rows_for_4378(after)), 1)
        self.assertEqual(trail.buffer, [])
        self.assertLessEqual(self._new_flush_error_logs_4378(), 1)
        self.assertIn("details_unserialisable", rows[poison].event_data)
        self.assertNotIn(poison_secret, rows[poison].event_data)

    def test_an_unserialisable_entry_leaves_no_raw_repr_in_error_log(self):
        trail = ImmutableAuditTrail()
        self._log_4378(trail, "poison 4378 b", {"payload": SimpleNamespaceRepr("SENTINEL-REPR-4378")})

        trail._flush_buffer()

        leaked = frappe.db.sql(
            "SELECT COUNT(*) FROM `tabError Log` WHERE error LIKE %s OR method LIKE %s",
            ("%SENTINEL-REPR-4378%",) * 2,
        )[0][0]
        self.assertEqual(leaked, 0)

    def test_the_chain_stays_valid_across_an_unserialisable_entry(self):
        trail = ImmutableAuditTrail()
        self._log_4378(trail, "chain a 4378", {"amount": 1})
        self._log_4378(trail, "chain poison 4378", {"payload": SimpleNamespaceRepr("x")})
        self._log_4378(trail, "chain b 4378", {"amount": 2})

        for _ in range(3):
            trail._flush_buffer()

        valid, errors = trail.verify_integrity(start_date=self._started_4378)
        self.assertEqual(errors, [])
        self.assertTrue(valid)

    def _insert_failing_for_4378(self, failing_hashes):
        original = Document.insert

        def insert(doc, *args, **kwargs):
            if (
                doc.doctype == "Mollie Audit Log"
                and doc.integrity_hash in failing_hashes
                and "tombstone" not in (doc.event_data or "")
            ):
                raise frappe.ValidationError("injected insert failure 4378")
            return original(doc, *args, **kwargs)

        return patch.object(Document, "insert", insert)

    def test_a_transient_insert_failure_never_reinserts_the_written_prefix(self):
        """FAULT INJECTED: Document.insert raises for the second entry, once."""
        trail = ImmutableAuditTrail()
        first = self._log_4378(trail, "transient first 4378")
        second = self._log_4378(trail, "transient second 4378")
        third = self._log_4378(trail, "transient third 4378")

        with self._insert_failing_for_4378({second}):
            trail._flush_buffer()
            trail._flush_buffer()
        trail._flush_buffer()  # the fault is gone

        for entry_hash in (first, second, third):
            self.assertEqual(len(self._rows_for_4378(entry_hash)), 1, entry_hash)
        self.assertEqual(trail.buffer, [])
        valid, errors = trail.verify_integrity(start_date=self._started_4378)
        self.assertEqual(errors, [])

    def test_an_entry_that_always_fails_becomes_a_tombstone_and_the_chain_verifies(self):
        """FAULT INJECTED: Document.insert always raises for the second of four entries (not for its
        tombstone). It must not block the rest, and it must not break the chain."""
        trail = ImmutableAuditTrail()
        hashes = [self._log_4378(trail, f"stuck chain {i} 4378") for i in range(4)]
        stuck = hashes[1]

        with self._insert_failing_for_4378({stuck}):
            for _ in range(ImmutableAuditTrail.MAX_FLUSH_ATTEMPTS + 1):
                trail._flush_buffer()

        for entry_hash in hashes:
            self.assertEqual(len(self._rows_for_4378(entry_hash)), 1, entry_hash)
        self.assertIn('"tombstone": true', self._rows_for_4378(stuck)[0].event_data)
        self.assertEqual(trail.buffer, [])
        self.assertEqual(self._new_flush_error_logs_4378(), ImmutableAuditTrail.MAX_FLUSH_ATTEMPTS)
        valid, errors = trail.verify_integrity(start_date=self._started_4378)
        self.assertEqual(errors, [])
        self.assertTrue(valid)

    def test_an_entry_whose_tombstone_also_fails_stays_at_the_head_and_logs_once_per_flush(self):
        """FAULT INJECTED: every insert of the entry raises, tombstone included."""
        trail = ImmutableAuditTrail()
        stuck = self._log_4378(trail, "unwritable 4378")
        later = self._log_4378(trail, "behind unwritable 4378")

        def always_fail(doc, *args, **kwargs):
            if doc.doctype == "Mollie Audit Log" and doc.integrity_hash == stuck:
                raise frappe.ValidationError("injected 4378")
            return original(doc, *args, **kwargs)

        original = Document.insert
        with patch.object(Document, "insert", always_fail):
            for _ in range(6):
                trail._flush_buffer()
            logged_during_faults = self._new_flush_error_logs_4378()

        self.assertEqual([e["hash"] for e in trail.buffer], [stuck, later])
        self.assertEqual(self._rows_for_4378(stuck), [])
        # 3 failed attempts, then one row per later flush (tombstone failed): 3 + 1 + 3
        self.assertLessEqual(logged_during_faults, 3 + 1 + 3)
        trail._flush_buffer()  # the fault is gone: the tombstone is stored, the chain closes
        self.assertEqual(trail.buffer, [])
        self.assertEqual(len(self._rows_for_4378(stuck)), 1)

    def test_a_deadlock_mid_flush_restores_the_written_prefix_and_propagates(self):
        """FAULT INJECTED at Document.insert: the 3rd entry's insert rolls the transaction back, as a
        1213 does (the first two rows are undone), then raises QueryDeadlockError."""
        trail = ImmutableAuditTrail()
        hashes = [self._log_4378(trail, f"deadlock {i} 4378") for i in range(4)]
        original = Document.insert
        fired = []

        def insert(doc, *args, **kwargs):
            if doc.doctype == "Mollie Audit Log" and doc.integrity_hash == hashes[2] and not fired:
                fired.append(1)
                frappe.db.rollback()
                raise frappe.QueryDeadlockError("injected 1213 4378")
            return original(doc, *args, **kwargs)

        with patch.object(Document, "insert", insert):
            with self.assertRaises(frappe.QueryDeadlockError):
                trail._flush_buffer()

        self.assertEqual([e["hash"] for e in trail.buffer], hashes)
        self.assertEqual(self._rows_for_4378(*hashes), [])
        self.assertEqual(self._new_flush_error_logs_4378(), 0, "a lock error must not count as an attempt")
        self.assertTrue(all("_flush_failures" not in e for e in trail.buffer))

        trail._flush_buffer()  # clean retry
        self.assertEqual(trail.buffer, [])
        self.assertEqual(len(self._rows_for_4378(*hashes)), 4)
        valid, errors = trail.verify_integrity(start_date=self._started_4378)
        self.assertEqual(errors, [])
        self.assertTrue(valid)

    def test_a_lock_wait_timeout_mid_flush_does_not_duplicate_rows_the_caller_keeps(self):
        """DRIVER-LEVEL FAULT (no server-side rollback): a 1205 on the 3rd of 4 inserts leaves the first
        two rows live in the open transaction. The caller swallows the error and carries on, as
        data_retention_policy does around `get_audit_trail()._flush_buffer()` (its commit follows; it
        is not needed to show the duplicates, which are in the same transaction), then the next flush
        runs. The restored entries must not be inserted a second time."""
        trail = ImmutableAuditTrail()
        hashes = [self._log_4378(trail, f"timeout {i} 4378") for i in range(4)]

        with _driver_error_on_nth_audit_insert_4378(3, 1205) as inserts:
            try:
                trail._flush_buffer()
            except Exception:  # noqa: BLE001 - the caller under test swallows it
                pass
        self.assertEqual(len(inserts), 3, "the fault did not fire on the 3rd insert")
        trail._flush_buffer()

        rows = self._rows_for_4378(*hashes)
        self.assertEqual(len(rows), 4)
        self.assertEqual(sorted(r.integrity_hash for r in rows), sorted(hashes))
        self.assertEqual(trail.buffer, [])
        valid, errors = trail.verify_integrity(start_date=self._started_4378)
        self.assertEqual(errors, [])
        self.assertTrue(valid)

    # ---- part C: a tombstone the column refuses is retried truncated (maintainer ruling 2026-12-17)

    # `description` is a Small Text column (MariaDB TEXT, 65535 bytes). A longer one is refused FOR REAL
    # (error 1406), by the entry and by its bare tombstone alike: both keep the hashed description.
    _TEXT_COLUMN_BYTES_4378 = 65535

    def _log_overlong_4378(self, trail, tag):
        return self._log_4378(trail, f"{tag} " + "x" * (self._TEXT_COLUMN_BYTES_4378 + 5000))

    def _flush_until_stable_4378(self, trail, times=None):
        for _ in range(times or ImmutableAuditTrail.MAX_FLUSH_ATTEMPTS + 1):
            trail._flush_buffer()

    def test_a_tombstone_the_column_refuses_is_stored_truncated_and_the_chain_verifies(self):
        """REAL REFUSAL, no injection: an over-long description fails the insert 3 times and its bare
        tombstone once more (same column). The truncated retry lands, the entry behind it flushes."""
        trail = ImmutableAuditTrail()
        before = self._log_4378(trail, "before overlong 4378")
        stuck = self._log_overlong_4378(trail, "overlong")
        after = self._log_4378(trail, "after overlong 4378")

        self._flush_until_stable_4378(trail)

        self.assertEqual(trail.buffer, [])
        for entry_hash in (before, stuck, after):
            self.assertEqual(len(self._rows_for_4378(entry_hash)), 1, entry_hash)
        row = frappe.get_doc("Mollie Audit Log", self._rows_for_4378(stuck)[0].name)
        self.assertLessEqual(len(row.description.encode()), self._TEXT_COLUMN_BYTES_4378)
        data = frappe.parse_json(row.event_data)
        self.assertIs(data["details"]["tombstone"], True)
        self.assertEqual(data["details"]["truncated_fields"]["description"].split()[0], "overlong")
        valid, errors, tombstones = trail.verify_integrity_with_tombstones(start_date=self._started_4378)
        self.assertEqual(errors, [])
        self.assertTrue(valid)
        self.assertEqual([t["name"] for t in tombstones], [row.name])
        self.assertEqual(self._new_flush_error_logs_4378(), ImmutableAuditTrail.MAX_FLUSH_ATTEMPTS + 1)

    def test_the_truncated_tombstone_keeps_the_identifying_and_chain_fields(self):
        trail = ImmutableAuditTrail()
        stuck = self._log_overlong_4378(trail, "identity")
        entry = dict(trail.buffer[0])

        self._flush_until_stable_4378(trail)

        row = frappe.get_doc("Mollie Audit Log", self._rows_for_4378(stuck)[0].name)
        data = frappe.parse_json(row.event_data)
        self.assertEqual(row.integrity_hash, stuck)
        self.assertEqual(row.event_type, entry["event_type"])
        self.assertEqual(row.severity, entry["severity"])
        self.assertEqual(row.user, entry["user"])
        self.assertEqual(data["sequence"], entry["sequence"])
        self.assertEqual(data["previous_hash"], entry["previous_hash"])
        self.assertEqual(data["details"]["payload_digest"], trail._payload_digest(entry))
        self.assertTrue(entry["description"].startswith(row.description))

    def test_a_truncated_tombstone_cannot_be_given_another_description(self):
        """The full description is hashed: rewriting what the tombstone claims it was is detected."""
        trail = ImmutableAuditTrail()
        stuck = self._log_overlong_4378(trail, "tamper")
        self._flush_until_stable_4378(trail)
        name = self._rows_for_4378(stuck)[0].name
        data = frappe.parse_json(frappe.db.get_value("Mollie Audit Log", name, "event_data"))
        data["details"]["truncated_fields"]["description"] = "something else entirely"
        frappe.db.set_value("Mollie Audit Log", name, "event_data", frappe.as_json(data))

        valid, errors = trail.verify_integrity(start_date=self._started_4378)

        self.assertFalse(valid)
        self.assertTrue(any(name in e for e in errors), errors)

    def test_a_truncated_tombstone_whose_column_was_rewritten_is_detected(self):
        """Probe A: the column of a genuine truncated tombstone is replaced by other text."""
        trail = ImmutableAuditTrail()
        stuck = self._log_overlong_4378(trail, "probe-a")
        self._flush_until_stable_4378(trail)
        name = self._rows_for_4378(stuck)[0].name
        frappe.db.set_value("Mollie Audit Log", name, "description", "forged text")

        valid, errors = trail.verify_integrity(start_date=self._started_4378)

        self.assertFalse(valid)
        self.assertTrue(any(name in e for e in errors), errors)

    def test_a_lock_error_on_the_column_limits_read_puts_the_written_prefix_back(self):
        """A 1213 raised on the failure path (the column-limits read) must re-raise AND put back the
        rows this flush already wrote: a real 1213 rolls them back, so dropping them from the buffer
        would lose them from both buffer and database (#3002)."""
        trail = ImmutableAuditTrail()
        good = self._log_4378(trail, "lock good")
        stuck = self._log_overlong_4378(trail, "lock")
        trail.buffer[1]["_flush_failures"] = ImmutableAuditTrail.MAX_FLUSH_ATTEMPTS - 1
        real = MySQLdb.cursors.BaseCursor.execute

        def execute(cursor, query, args=None):
            text = query.decode() if isinstance(query, bytes) else str(query)
            if "information_schema" in text and "tabMollie Audit Log" in text:
                raise MySQLdb.OperationalError(1213, "Deadlock found when trying to get lock")
            return real(cursor, query, args)

        with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
            with self.assertRaises(frappe.QueryDeadlockError):
                trail._flush_buffer()
        self.assertEqual([e["hash"] for e in trail.buffer], [good, stuck])

    def test_an_ordinary_row_turned_into_a_truncated_tombstone_is_detected(self):
        """Probe B: a row that never overflowed is rewritten as a tombstone whose `truncated_fields`
        holds its originals, with the description column changed. (Caught by the column-equals-cut
        half of the check; the overflow half is harmless to drop for a value that never overflowed.)"""
        trail = ImmutableAuditTrail()
        entry_hash = self._log_4378(trail, "probe-b original 4378")
        entry = dict(trail.buffer[0])
        trail._flush_buffer()
        row = self._rows_for_4378(entry_hash)[0]
        data = frappe.parse_json(row.event_data)
        data["details"] = {
            "tombstone": True,
            "reason": "x",
            "payload_digest": trail._payload_digest(entry),
            "truncated_fields": {"description": entry["description"]},
        }
        data.update({"entity_type": None, "entity_id": None, "context": {}})
        frappe.db.set_value(
            "Mollie Audit Log",
            row.name,
            {"event_data": frappe.as_json(data), "description": "forged text"},
        )

        valid, errors = trail.verify_integrity(start_date=self._started_4378)

        self.assertFalse(valid)
        self.assertTrue(any(row.name in e for e in errors), errors)

    def test_a_lost_connection_while_reading_the_column_limits_leaves_the_entry_at_the_head(self):
        """FAULT INJECTED at the MySQLdb driver: the failure path's information_schema read raises a
        2006 (server gone). The flush must still log and leave the entry at the head, not raise."""
        trail = ImmutableAuditTrail()
        stuck = self._log_overlong_4378(trail, "gone")
        real = MySQLdb.cursors.BaseCursor.execute

        def execute(self, query, args=None):
            text = query.decode() if isinstance(query, bytes) else str(query)
            if "information_schema" in text and "tabMollie Audit Log" in text:
                raise MySQLdb.OperationalError(2006, "injected 4378 server gone")
            return real(self, query, args)

        with patch.object(MySQLdb.cursors.BaseCursor, "execute", execute):
            self._flush_until_stable_4378(trail)

        self.assertEqual([e["hash"] for e in trail.buffer], [stuck])
        self.assertEqual(self._rows_for_4378(stuck), [])

    def test_when_the_truncated_tombstone_also_fails_the_entry_stays_at_the_head(self):
        """FAULT INJECTED at the MySQLdb driver: every truncated-tombstone insert raises."""
        trail = ImmutableAuditTrail()
        stuck = self._log_overlong_4378(trail, "doomed")
        later = self._log_4378(trail, "behind doomed 4378")

        with _driver_error_on_truncated_tombstone_4378(1406) as fired:
            self._flush_until_stable_4378(trail, 6)

        self.assertTrue(fired, "the truncated tombstone was never attempted")
        self.assertEqual([e["hash"] for e in trail.buffer], [stuck, later])
        self.assertEqual(self._rows_for_4378(stuck, later), [])
        self.assertGreaterEqual(self._new_flush_error_logs_4378(), ImmutableAuditTrail.MAX_FLUSH_ATTEMPTS + 1)
        trail._flush_buffer()  # the fault is gone
        self.assertEqual(trail.buffer, [])
        valid, errors = trail.verify_integrity(start_date=self._started_4378)
        self.assertEqual(errors, [])
        self.assertTrue(valid)

    def test_a_deadlock_on_the_truncated_tombstone_is_reraised_not_counted(self):
        trail = ImmutableAuditTrail()
        stuck = self._log_overlong_4378(trail, "deadlock-trunc")
        self._flush_until_stable_4378(trail, ImmutableAuditTrail.MAX_FLUSH_ATTEMPTS - 1)

        with _driver_error_on_truncated_tombstone_4378(1213):
            with self.assertRaises(frappe.QueryDeadlockError):
                trail._flush_buffer()
                trail._flush_buffer()

        self.assertEqual([e["hash"] for e in trail.buffer], [stuck])
        self.assertEqual(self._rows_for_4378(stuck), [])

    def test_a_tombstone_failing_for_a_reason_other_than_length_is_not_retried_truncated(self):
        """CONTROL: nothing in this entry exceeds a column, so there is nothing to cut and no second
        stage (a truncated retry would be the identical insert)."""
        trail = ImmutableAuditTrail()
        stuck = self._log_4378(trail, "short but doomed 4378")

        def always_fail(doc, *args, **kwargs):
            if doc.doctype == "Mollie Audit Log" and doc.integrity_hash == stuck:
                attempts.append("tombstone" in (doc.event_data or ""))
                raise frappe.ValidationError("injected 4378")
            return original(doc, *args, **kwargs)

        original, attempts = Document.insert, []
        with patch.object(Document, "insert", always_fail):
            self._flush_until_stable_4378(trail, 3)

        self.assertEqual(attempts, [False] * 3 + [True])
        self.assertEqual([e["hash"] for e in trail.buffer], [stuck])
        self.assertNotIn("_truncated", trail.buffer[0])


class SimpleNamespaceRepr:
    """A plain object json cannot serialise, with a recognisable repr."""

    def __init__(self, marker):
        self.marker = marker

    def __repr__(self):
        return f"<SimpleNamespaceRepr {self.marker}>"
