"""
#1814: a Guest ING/Ponto webhook delivery must leave a Webhook Processing Log row (written as the
webhook service user, not by a blanket ignore_permissions), and dedup must count only
status="success" rows, so a FAILED delivery can still be retried.

Driven through the REAL WSGI app (``werkzeug.test.Client(frappe.app.application)``, README rule
21) in a SUBPROCESS; every state is read back on a FRESH connection. Stubbed, and recording:
the ING signature check and rate limiter, ``_process_payment_webhook`` (raises on its first call,
that is the injected fault) and ``frappe.enqueue`` for Ponto. Everything about the log is real.

Usage:
    scripts/testing/run_without_credentials.sh test_site_7 \
        verenigingen.tests.payment.test_guest_webhook_log_persists_1814
"""

import json
import os
import subprocess
import sys
import textwrap

import frappe
from frappe.utils import get_bench_path

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

SCRIPT = textwrap.dedent(
    """
    import json
    from unittest import mock
    import frappe

    SITE = {site!r}
    frappe.init(site=SITE)
    frappe.connect()

    SETTINGS = "Verenigingen Payments Settings"
    API = "/api/method/verenigingen.verenigingen_payments."
    ING = API + "ing_checkout.api.webhook.handle_payment"
    PONTO = API + "ponto.api.webhook.handle_ponto_webhook"
    IDS = ["EX-1814-a", "EX-1814-b", "ev-sync-1814"]
    out, calls = {{}}, {{"process": [], "enqueue": []}}

    def fresh():
        frappe.destroy(); frappe.init(site=SITE); frappe.connect()

    def row(webhook_id):
        fresh()
        return frappe.db.get_value("Webhook Processing Log", {{"webhook_id": webhook_id}},
                                   ["status", "owner"], as_dict=True)

    def reset_buckets():
        for op in ("handle_ponto_webhook", "handle_payment"):
            for key in frappe.cache.keys(f"cor_rate_limit:{{SITE}}:*{{op}}*"):
                frappe.cache.delete(key)

    previous = frappe.db.get_single_value(SETTINGS, "webhook_user")
    ponto_prev = {{k: frappe.db.get_single_value("Ponto Settings", k) for k in ("enable_webhooks", "require_webhook_signature")}}
    try:
        frappe.set_user("Administrator")
        if not previous:
            from verenigingen.setup.webhook_user_setup import setup_webhook_user
            assert setup_webhook_user()["success"]
            previous = frappe.db.get_single_value(SETTINGS, "webhook_user")
        frappe.db.set_value("User", previous, "enabled", 1)
        frappe.db.set_single_value("Ponto Settings", "enable_webhooks", 1)
        frappe.db.set_single_value("Ponto Settings", "require_webhook_signature", 0)
        frappe.db.delete("Webhook Processing Log", {{"webhook_id": ["in", IDS]}})
        frappe.db.commit()
        out["webhook_user"] = previous
        frappe.destroy()

        import frappe.app
        from werkzeug.test import Client
        from verenigingen.verenigingen_payments.ing_checkout.api import webhook as ingwh
        client = Client(frappe.app.application)
        H = {{"X-Frappe-Site-Name": SITE}}
        limiter = mock.MagicMock(); limiter.check_rate_limit.return_value = (True, None)

        def process(order_id, payload):
            calls["process"].append(order_id)
            if order_id == "EX-1814-a" and calls["process"].count(order_id) == 1:
                raise RuntimeError("injected first-delivery failure")
            return {{"processed": order_id}}

        def enqueue(*a, **k):
            calls["enqueue"].append(a[0] if a else k.get("method"))

        def post(path, body):
            reset_buckets()
            with mock.patch.object(ingwh, "verify_ing_checkout_webhook", return_value=True), \\
                 mock.patch.object(ingwh, "get_webhook_rate_limiter", return_value=limiter), \\
                 mock.patch.object(ingwh, "_process_payment_webhook", process), \\
                 mock.patch("verenigingen.verenigingen_payments.utils.webhook_security._validate_test_mode_safety"), \\
                 mock.patch("frappe.enqueue", enqueue):
                return client.post(path, headers=H, data=body, content_type="application/json").status_code

        def ing(i):
            return json.dumps({{"id": i, "object": {{"reference": "NOPLAN-1814-" + i,
                "status": {{"code": 100}}, "amount": {{"value": 4000, "currency": "EUR"}}}}}})

        # A: first delivery fails (injected) -> an error row must persist
        out["a_code"] = post(ING, ing("EX-1814-a"))
        out["a_row"] = row("EX-1814-a")
        # B: identical redelivery of the FAILED one must be processed again, and become success
        out["b_code"] = post(ING, ing("EX-1814-a"))
        out["b_row"] = row("EX-1814-a")
        # C: a third identical delivery is now a duplicate
        out["c_code"] = post(ING, ing("EX-1814-a"))
        out["a_process_calls"] = calls["process"].count("EX-1814-a")
        # D: a clean delivery persists a success row, its redelivery is a duplicate
        post(ING, ing("EX-1814-b")); post(ING, ing("EX-1814-b"))
        out["d_row"] = row("EX-1814-b")
        out["d_process_calls"] = calls["process"].count("EX-1814-b")
        # E: Ponto, a guest delivery persists a success row too
        sync = json.dumps({{"data": {{"type": "pontoConnect.synchronization.succeeded", "id": "ev-sync-1814",
            "relationships": {{"account": {{"data": {{"id": "acc-1814"}}}}}}}}}})
        out["e_code"] = post(PONTO, sync)
        out["e_row"] = row("ev-sync-1814")
        # F: CONTROL, a Guest that is not on the webhook path cannot write a log row
        fresh()
        before = frappe.db.count("Webhook Processing Log")
        frappe.destroy(); frappe.init(site=SITE); frappe.connect()
        resp = client.post("/api/resource/Webhook Processing Log", headers=H,
            data=json.dumps({{"webhook_id": "EX-1814-guest", "webhook_type": "payment",
                              "webhook_hash": "x" * 64, "status": "success"}}),
            content_type="application/json")
        out["f_code"] = resp.status_code
        fresh()
        out["f_rows"] = frappe.db.count("Webhook Processing Log", {{"webhook_id": "EX-1814-guest"}})
        out["f_delta"] = frappe.db.count("Webhook Processing Log") - before
    finally:
        fresh(); frappe.set_user("Administrator")
        frappe.db.set_single_value("Ponto Settings", "enable_webhooks", ponto_prev["enable_webhooks"])
        frappe.db.set_single_value("Ponto Settings", "require_webhook_signature", ponto_prev["require_webhook_signature"])
        frappe.db.delete("Webhook Processing Log", {{"webhook_id": ["in", IDS + ["EX-1814-guest"]]}})
        frappe.db.commit()
    print("RESULT" + json.dumps(out))
    """
)


class TestGuestWebhookLogPersists1814(EnhancedTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        result = subprocess.run(
            [sys.executable, "-c", SCRIPT.format(site=frappe.local.site)],
            cwd=os.path.join(get_bench_path(), "sites"),
            capture_output=True,
            text=True,
            timeout=300,
        )
        lines = [line for line in result.stdout.splitlines() if line.startswith("RESULT")]
        assert lines, result.stdout[-3000:] + "\n" + result.stderr[-3000:]
        cls.out = json.loads(lines[-1][len("RESULT") :])

    def test_a_failed_guest_delivery_persists_an_error_row_as_the_webhook_user(self):
        self.assertGreaterEqual(self.out["a_code"], 500)
        row = self.out["a_row"]
        self.assertIsNotNone(row, "no Webhook Processing Log row persisted for the guest delivery")
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["owner"], self.out["webhook_user"])

    def test_a_failed_delivery_is_retried_and_then_recorded_as_success(self):
        self.assertEqual(self.out["b_code"], 200)
        self.assertEqual(self.out["b_row"]["status"], "success")

    def test_only_a_success_row_makes_a_redelivery_a_duplicate(self):
        # delivery A (failed), B (retry, processed); C is deduped -> exactly two process calls
        self.assertEqual(self.out["a_process_calls"], 2)
        self.assertEqual(self.out["d_process_calls"], 1)
        self.assertEqual(self.out["d_row"]["status"], "success")

    def test_a_guest_ponto_delivery_persists_a_success_row(self):
        self.assertEqual(self.out["e_code"], 200)
        self.assertIsNotNone(self.out["e_row"])
        self.assertEqual(self.out["e_row"]["status"], "success")
        self.assertEqual(self.out["e_row"]["owner"], self.out["webhook_user"])

    def test_a_guest_off_the_webhook_path_still_cannot_write_a_log_row(self):
        self.assertGreaterEqual(self.out["f_code"], 400)
        self.assertEqual(self.out["f_rows"], 0)
        self.assertEqual(self.out["f_delta"], 0)


class TestGuestWebhookLogHelperContract1814(EnhancedTestCase):
    """In-process contract of ``create_webhook_log`` / ``check_duplicate`` as Guest (1814 round 2).

    Probe shortcut, stated: the session is switched to Guest with ``frappe.set_user`` instead of a
    real request; the WSGI class above covers the real flow.
    """

    def setUp(self):
        super().setUp()
        from verenigingen.setup.webhook_user_setup import setup_webhook_user

        if not frappe.db.get_single_value("Verenigingen Payments Settings", "webhook_user"):
            self.assertTrue(setup_webhook_user()["success"])
        self.webhook_user = frappe.db.get_single_value("Verenigingen Payments Settings", "webhook_user")
        frappe.db.set_value("User", self.webhook_user, "enabled", 1)
        self.tag = frappe.generate_hash(length=8)
        self.addCleanup(self._restore_1814)

    def _restore_1814(self):
        frappe.set_user("Guest")
        frappe.db.set_single_value("Verenigingen Payments Settings", "webhook_user", self.webhook_user)
        frappe.db.delete("Webhook Processing Log", {"webhook_id": ["like", f"%{self.tag}%"]})

    def _log_1814(self, suffix, status="success", payload=None):
        from verenigingen.utils.webhook.logging import create_webhook_log

        return create_webhook_log(
            webhook_id=f"t1814-{self.tag}-{suffix}",
            webhook_type="payment",
            raw_payload=payload or f"payload-{self.tag}-{suffix}",
            status=status,
            error_details="boom" if status == "error" else None,
            auto_commit=False,
        )

    def _row_1814(self, suffix):
        return frappe.db.get_value(
            "Webhook Processing Log",
            {"webhook_id": f"t1814-{self.tag}-{suffix}"},
            ["name", "status", "owner", "modified_by", "error_details"],
            as_dict=True,
        )

    def _assert_still_guest(self, form_dict):
        self.assertEqual(frappe.session.user, "Guest")
        self.assertEqual(frappe.local.session.user, "Guest")
        self.assertEqual(frappe.get_roles(), ["Guest"])
        self.assertEqual(dict(frappe.local.form_dict), form_dict)

    def test_the_guest_session_is_restored_after_a_normal_and_a_refused_write(self):
        from unittest.mock import patch

        from frappe.model.document import Document

        frappe.set_user("Guest")
        frappe.local.form_dict = frappe._dict({"cmd": "x", "k": "v"})
        form_dict = dict(frappe.local.form_dict)
        self.assertTrue(self._log_1814("ok"))
        self._assert_still_guest(form_dict)
        with patch.object(Document, "insert", side_effect=RuntimeError("boom")):
            self.assertIsNone(self._log_1814("refused"))
        self._assert_still_guest(form_dict)

    def test_check_duplicate_counts_only_success_rows(self):
        from verenigingen.verenigingen_payments.core.idempotency import get_idempotency_manager

        manager = get_idempotency_manager("ponto")
        frappe.set_user("Guest")
        self._log_1814("err", status="error")
        self._log_1814("ok", status="success")
        err = manager.check_duplicate(f"t1814-{self.tag}-err", f"payload-{self.tag}-err")
        ok = manager.check_duplicate(f"t1814-{self.tag}-ok", f"payload-{self.tag}-ok")
        self.assertFalse(err.is_duplicate)
        self.assertTrue(ok.is_duplicate)

    def test_a_second_failure_keeps_the_first_row_untouched(self):
        frappe.set_user("Guest")
        first = self._log_1814("twice", status="error")
        self.assertTrue(first)
        self.assertIsNone(self._log_1814("twice", status="error"))  # no new row, no overwrite
        row = self._row_1814("twice")
        self.assertEqual((row.name, row.status, row.error_details), (first, "error", "boom"))
        self.assertEqual(
            frappe.db.count("Webhook Processing Log", {"webhook_id": f"t1814-{self.tag}-twice"}), 1
        )

    def test_a_retry_success_updates_the_row_as_the_webhook_user(self):
        frappe.set_user("Guest")
        first = self._log_1814("retry", status="error")
        self.assertEqual(self._log_1814("retry", status="success"), first)
        row = self._row_1814("retry")
        self.assertEqual(row.status, "success")
        self.assertEqual(row.modified_by, self.webhook_user)

    def test_with_no_usable_webhook_user_a_guest_insert_writes_nothing(self):
        frappe.db.set_single_value("Verenigingen Payments Settings", "webhook_user", None)
        frappe.set_user("Guest")
        self.assertIsNone(self._log_1814("nouser"))
        self.assertIsNone(self._row_1814("nouser"))
