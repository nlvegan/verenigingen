"""
#3660: BalanceMonitor.run_monitoring_cycle used AuditEventType members that do not exist
(MONITORING_CHECK, AUTOMATED_ACTION), so every cycle that did its work ended status "failed" and the
automated payout-hold path raised. Also: the settlement-delay check subtracted a naive ``datetime.now()``
from an aware ``created_at`` inside ``except Exception: pass``, so that alert could never fire.

Real flow: a real ``BalanceMonitor`` with its real ``ImmutableAuditTrail``. Stated stubs, both at the Mollie
client boundary only: ``balances_client.list_balances`` and ``settlements_client.get_next_settlement``.
The balance objects are SimpleNamespace stand-ins for the Mollie response (probe shortcut).

Run (no gateway credentials, like CI):
    scripts/testing/run_without_credentials.sh test_site_12 \
        verenigingen.tests.payment.test_3660_balance_monitor_audit_events
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.monitoring.balance_monitor import BalanceMonitor


def _balance_3660(available, pending="0.00", balance_id="bal_3660"):
    return SimpleNamespace(
        id=balance_id,
        currency="EUR",
        available_amount=SimpleNamespace(decimal_value=str(available), currency="EUR"),
        pending_amount=SimpleNamespace(decimal_value=str(pending), currency="EUR"),
    )


class TestBalanceMonitorAuditEvents3660(VereningingenTestCase):
    def _monitor_3660(self, balances, next_settlement=None):
        monitor = BalanceMonitor()
        monitor.audit_trail.buffer = []  # only this test's events
        monitor.balances_client = SimpleNamespace(list_balances=lambda: balances)
        monitor.settlements_client = SimpleNamespace(get_next_settlement=lambda: next_settlement)
        monitor.config["predictive_enabled"] = False
        return monitor

    def _event_types_3660(self, monitor):
        return [entry["event_type"] for entry in monitor.audit_trail.buffer]

    def test_a_cycle_that_does_its_work_returns_success_and_audits_it(self):
        monitor = self._monitor_3660([_balance_3660("5000.00")])

        result = monitor.run_monitoring_cycle()

        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(result["balances_checked"], 1)
        self.assertEqual(self._event_types_3660(monitor), ["monitoring_check"])

    def test_the_automated_action_records_its_audit_event(self):
        monitor = self._monitor_3660([_balance_3660("50.00")])  # below critical_balance_eur

        result = monitor.run_monitoring_cycle()

        self.assertEqual([a["type"] for a in result["actions_taken"]], ["payout_hold"])
        self.assertEqual(result["status"], "success", result.get("error"))
        self.assertEqual(
            self._event_types_3660(monitor),
            ["automated_action", "monitoring_check"],
        )

    def test_the_cycle_audit_events_survive_a_flush_to_the_audit_log(self):
        """The details carry datetimes (cycle timestamp, action executed_at): the flush must store them.

        Rows are matched by the buffered entries' own hashes, so rows left by other runs cannot satisfy it.
        The rows are removed again by hash: they are the newest chain links, so deleting exactly them
        leaves the chain as it was.
        """
        monitor = self._monitor_3660([_balance_3660("50.00")])
        monitor.run_monitoring_cycle()
        expected = {entry["hash"]: entry["event_type"] for entry in monitor.audit_trail.buffer}
        self.assertEqual(sorted(expected.values()), ["automated_action", "monitoring_check"])
        self.addCleanup(self._remove_audit_rows_3660, list(expected))

        monitor.audit_trail._flush_buffer()

        self.assertEqual(monitor.audit_trail.buffer, [], "flush left the events unstored")
        stored = frappe.get_all(
            "Mollie Audit Log",
            filters={"integrity_hash": ["in", list(expected)]},
            fields=["integrity_hash", "event_type"],
        )
        self.assertEqual({r.integrity_hash: r.event_type for r in stored}, expected)

    def _remove_audit_rows_3660(self, hashes):
        frappe.db.delete("Mollie Audit Log", {"integrity_hash": ["in", hashes]})

    def test_a_cycle_that_really_fails_is_still_failed(self):
        """Control with a real row: a balances client that raises is still reported as failed."""
        monitor = self._monitor_3660([])

        def boom():
            raise ValueError("mollie down 3660")

        monitor.balances_client = SimpleNamespace(list_balances=boom)
        result = monitor.run_monitoring_cycle()

        self.assertEqual(result["status"], "failed")
        self.assertIn("mollie down 3660", result["error"])
        self.assertEqual(self._event_types_3660(monitor), ["error_occurred"])

    def test_an_overdue_settlement_raises_the_delay_alert(self):
        created = (datetime.now(timezone.utc) - timedelta(days=9)).strftime("%Y-%m-%dT%H:%M:%SZ")
        settlement = SimpleNamespace(id="stl_3660", created_at=created)
        monitor = self._monitor_3660([_balance_3660("5000.00")], next_settlement=settlement)

        result = monitor.run_monitoring_cycle()

        delays = [a for a in result["alerts_generated"] if a["type"] == "settlement_delay"]
        self.assertEqual(len(delays), 1)
        self.assertGreaterEqual(delays[0]["days_delayed"], 9)

    def test_a_recent_settlement_raises_no_delay_alert(self):
        """Control with a real row: a settlement created an hour ago is not delayed."""
        created = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        settlement = SimpleNamespace(id="stl_3660", created_at=created)
        monitor = self._monitor_3660([_balance_3660("5000.00")], next_settlement=settlement)

        result = monitor.run_monitoring_cycle()

        self.assertEqual([a for a in result["alerts_generated"] if a["type"] == "settlement_delay"], [])
