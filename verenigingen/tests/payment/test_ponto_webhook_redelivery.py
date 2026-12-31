"""A Ponto webhook event that is delivered again does its work once.

What is guaranteed, through the real entry point ``handle_ponto_webhook``:

* a delivery that was processed is acknowledged again with the same answer and nothing else
  happens: no handler runs, so no job is queued, no row changes, no Error Log row, no mail;
* a delivery that failed, wholly or for some of its rows, is processed again when it comes back;
* while one delivery of an event is being handled, a second delivery of it does no work;
* the signature check still comes first.

Probe shortcut, stated: the deliveries are made in process. The session is switched to Guest
with ``frappe.set_user`` and ``frappe.local.request`` is a real werkzeug request, in place of
an HTTP round trip. The signature verifier and the rate limiter are replaced (the first would
fetch keys from the provider). The bank account mapping row is inserted directly.
"""

import json
from threading import Event, Lock, Thread
from unittest.mock import MagicMock, patch

import frappe
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.fixtures.ponto_test_data_factory import PontoEventType
from verenigingen.tests.fixtures.singleton_backup import CommittingSingletonBackup
from verenigingen.utils.db_advisory_lock import database_lock_name
from verenigingen.verenigingen_payments.ponto.api import (
    webhook as webhook_module,
    webhook_handlers as handlers_module,
)
from verenigingen.verenigingen_payments.ponto.exceptions import PontoWebhookError
from verenigingen.verenigingen_payments.utils.webhook.logging import compute_webhook_hash

LOG = "Webhook Processing Log"
MAPPING = "Ponto Bank Account Mapping"
SIGNED = "signed.jwt.token"

DISPATCHED_EVENT_TYPES = (
    PontoEventType.SYNC_SUCCEEDED,
    PontoEventType.SYNC_FAILED,
    PontoEventType.SYNC_NO_CHANGE,
    PontoEventType.ACCOUNT_TRANSACTIONS_CREATED,
    PontoEventType.ACCOUNT_TRANSACTIONS_UPDATED,
    PontoEventType.ACCOUNT_DETAILS_UPDATED,
    PontoEventType.INTEGRATION_ACCOUNT_ADDED,
    PontoEventType.INTEGRATION_ACCOUNT_REVOKED,
    PontoEventType.PAYMENT_REQUEST_CLOSED,
    PontoEventType.PAYMENT_INITIATION_STATUS_UPDATED,
    PontoEventType.PAYMENT_INITIATION_CLOSED,
    PontoEventType.PERIODIC_PAYMENT_STATUS_UPDATED,
    PontoEventType.PERIODIC_PAYMENT_CLOSED,
    PontoEventType.PERIODIC_PAYMENT_EXECUTION,
)
ERROR_LOG_TITLES = ("Ponto Sync Failed", "Ponto Account Revoked")


class PontoRedeliveryCase(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        from verenigingen.setup.webhook_user_setup import setup_webhook_user

        if not frappe.db.get_single_value("Verenigingen Payments Settings", "webhook_user"):
            self.assertTrue(setup_webhook_user()["success"])
        self.tag = frappe.generate_hash(length=10)
        self.account_id = f"acct-{self.tag}"
        self.settings_backup = CommittingSingletonBackup("Ponto Settings")
        self.settings_backup.backup()
        self.addCleanup(self._cleanup_redelivery_rows)
        self._create_enabled_webhook_setting()
        self.request_state = {
            key: getattr(frappe.local, key, None)
            for key in ("request", "response", "message_log", "form_dict")
        }
        self.sequence = 0

    def _create_enabled_webhook_setting(self):
        """Committed, as on a real site: a delivery ends its own transaction before it looks for a repeat."""
        frappe.db.set_single_value("Ponto Settings", "enable_webhooks", 1)
        frappe.db.commit()

    def _cleanup_redelivery_rows(self):
        """The entry point commits (the log row, the sync status), so a rollback cannot undo it."""
        frappe.set_user("Administrator")
        for key, value in self.request_state.items():
            setattr(frappe.local, key, value)
        frappe.db.rollback()
        frappe.db.delete(LOG, {"webhook_id": ["like", f"%{self.tag}%"]})
        frappe.db.delete(MAPPING, {"ponto_account_id": self.account_id})
        self.settings_backup.restore()
        frappe.db.commit()

    # --- building and sending ---------------------------------------------------------------
    def _redelivery_event(self, event_type, event_id=None, **attributes):
        self.sequence += 1
        return {
            "data": {
                "type": event_type.value,
                "id": event_id or f"ev-{self.tag}-{self.sequence}",
                "attributes": attributes,
                "relationships": {"account": {"data": {"type": "account", "id": self.account_id}}},
            }
        }

    def _deliver_as_guest_redelivery(self, event, verify=None, queue_error=None):
        """One delivery as the anonymous caller. Returns everything the caller and the site can see."""
        raw = json.dumps(event).encode()
        builder = EnvironBuilder(
            method="POST",
            path="/api/method/ponto",
            data=raw,
            content_type="application/json",
            headers={"Signature": SIGNED},
        )
        frappe.set_user("Guest")
        frappe.local.request = Request(builder.get_environ())
        frappe.local.response = frappe._dict()
        frappe.local.message_log = []
        limiter = MagicMock()
        limiter.check_rate_limit.return_value = (True, None)
        errors_before = frappe.db.count("Error Log")
        try:
            # Mock justified: the verifier fetches the provider's keys over the network.
            with patch.object(webhook_module, "verify_ponto_webhook", verify or MagicMock(return_value={})):
                # Mock justified: the limiter counts per address in the shared cache.
                with patch.object(webhook_module, "get_webhook_rate_limiter", return_value=limiter):
                    # Mock justified: External Service - queue and mail are recorded, not sent.
                    with patch("frappe.enqueue", side_effect=queue_error) as enqueue, patch(
                        "frappe.sendmail"
                    ) as sendmail:
                        body = webhook_module.handle_ponto_webhook()
            return frappe._dict(
                body=body,
                http=frappe.local.response.get("http_status_code") or 200,
                response=dict(frappe.local.response),
                messages=list(frappe.local.message_log or []),
                queued=[call.args[0] if call.args else call.kwargs.get("method") for call in enqueue.call_args_list],
                mails=sendmail.call_count,
                error_logs=frappe.db.count("Error Log") - errors_before,
            )
        finally:
            frappe.set_user("Administrator")

    def _redelivery_handled(self):
        """Counts the deliveries that reach a handler: the dispatch asks for the service user once,
        directly before it calls the handler of an event it knows."""
        # Mock justified: call-through spy, the real function still runs.
        return patch.object(handlers_module, "_get_webhook_user", wraps=handlers_module._get_webhook_user)

    def _redelivery_log_rows(self, event):
        return frappe.get_all(
            LOG, filters={"webhook_id": event["data"]["id"]}, fields=["name", "status", "modified"]
        )

    def _assert_redelivery_did_no_work(self, answer, first):
        self.assertEqual((answer.http, answer.body), (first.http, first.body))
        self.assertEqual((answer.http, answer.body), (200, {"status": "ok"}))
        self.assertEqual(answer.queued, [])
        self.assertEqual(answer.mails, 0)
        self.assertEqual(answer.error_logs, 0)


class TestPontoWebhookRedelivery(PontoRedeliveryCase):
    def test_a_second_delivery_of_any_dispatched_event_runs_nothing(self):
        self.expectErrorLog(*ERROR_LOG_TITLES)
        for event_type in DISPATCHED_EVENT_TYPES:
            with self.subTest(event=event_type.value), self._redelivery_handled() as handled:
                event = self._redelivery_event(event_type, status="executed")
                first = self._deliver_as_guest_redelivery(event)
                self.assertEqual(handled.call_count, 1)
                rows = self._redelivery_log_rows(event)
                self.assertEqual([row.status for row in rows], ["success"])

                second = self._deliver_as_guest_redelivery(event)

                self.assertEqual(handled.call_count, 1, "the second delivery reached the handlers")
                self._assert_redelivery_did_no_work(second, first)
                self.assertEqual(self._redelivery_log_rows(event), rows)

    def test_a_second_sync_delivery_queues_no_import_and_leaves_the_mapping(self):
        mapping = frappe.get_doc(
            {
                "doctype": MAPPING,
                "parent": "Ponto Settings",
                "parenttype": "Ponto Settings",
                "parentfield": "bank_account_mappings",
                "ponto_account_id": self.account_id,
                "enabled": 1,
                "sync_status": "Failed",
            }
        )
        mapping.db_insert()
        event = self._redelivery_event(PontoEventType.SYNC_SUCCEEDED)

        first = self._deliver_as_guest_redelivery(event)

        self.assertEqual(len(first.queued), 1, first.queued)
        self.assertTrue(first.queued[0].endswith("import_transactions_job"), first.queued)
        after_first = frappe.db.get_value(MAPPING, mapping.name, "*", as_dict=True)
        self.assertEqual(after_first.sync_status, "OK")
        self.assertIsNotNone(after_first.last_sync_time)

        second = self._deliver_as_guest_redelivery(event)

        self._assert_redelivery_did_no_work(second, first)
        frappe.db.rollback()  # a new read view
        self.assertEqual(frappe.db.get_value(MAPPING, mapping.name, "*", as_dict=True), after_first)

    def test_a_problem_that_is_delivered_twice_is_reported_once(self):
        self.expectErrorLog(*ERROR_LOG_TITLES)
        for event_type in (PontoEventType.SYNC_FAILED, PontoEventType.INTEGRATION_ACCOUNT_REVOKED):
            with self.subTest(event=event_type.value):
                event = self._redelivery_event(event_type, errorCode="bankUnavailable")
                first = self._deliver_as_guest_redelivery(event)
                self.assertEqual(first.error_logs, 1)

                second = self._deliver_as_guest_redelivery(event)

                self._assert_redelivery_did_no_work(second, first)

    def test_another_event_and_a_changed_event_are_processed(self):
        """The record is the event id together with the body: only an identical delivery is a repeat."""
        with self._redelivery_handled() as handled:
            event = self._redelivery_event(PontoEventType.ACCOUNT_TRANSACTIONS_CREATED)
            self._deliver_as_guest_redelivery(event)

            other = self._deliver_as_guest_redelivery(self._redelivery_event(PontoEventType.ACCOUNT_TRANSACTIONS_CREATED))
            self.assertEqual(handled.call_count, 2)
            self.assertEqual(len(other.queued), 1)

            changed = dict(event, data=dict(event["data"], attributes={"status": "later"}))
            self.assertEqual(len(self._deliver_as_guest_redelivery(changed).queued), 1)
            self.assertEqual(handled.call_count, 3)

    def test_a_delivery_that_failed_is_processed_when_it_comes_back(self):
        self.expectErrorLog("Ponto", "ponto", "queue is down")
        event = self._redelivery_event(PontoEventType.ACCOUNT_TRANSACTIONS_CREATED)
        failed = self._deliver_as_guest_redelivery(event, queue_error=RuntimeError("queue is down"))
        self.assertEqual(failed.http, 500)
        self.assertEqual([row.status for row in self._redelivery_log_rows(event)], ["error"])

        with self._redelivery_handled() as handled:
            again = self._deliver_as_guest_redelivery(event)
            self.assertEqual((again.http, handled.call_count), (200, 1))
            self.assertEqual(len(again.queued), 1)
            self.assertEqual([row.status for row in self._redelivery_log_rows(event)], ["success"])

            third = self._deliver_as_guest_redelivery(event)
            self.assertEqual(handled.call_count, 1)
            self._assert_redelivery_did_no_work(third, again)

    def test_a_delivery_that_failed_for_some_rows_is_processed_when_it_comes_back(self):
        """Stand-in, stated: the handler's answer is given here; the real one lists the rows it rolled back."""
        for key in ("failed_links", "failed_requests"):
            with self.subTest(key=key):
                event = self._redelivery_event(PontoEventType.PAYMENT_INITIATION_CLOSED, status="executed")
                partly = {"handled": True, "action": "status_updated", key: ["ROW-1"]}
                with patch.object(
                    webhook_module, "handle_payment_initiation_closed", return_value=partly
                ) as handler:
                    first = self._deliver_as_guest_redelivery(event)
                    self.assertEqual(first.http, 200)
                    self.assertEqual([row.status for row in self._redelivery_log_rows(event)], ["error"])
                    self._deliver_as_guest_redelivery(event)
                    self.assertEqual(handler.call_count, 2)

                done = {"handled": True, "action": "status_updated", key: None}
                with patch.object(
                    webhook_module, "handle_payment_initiation_closed", return_value=done
                ) as handler:
                    self._deliver_as_guest_redelivery(event)
                    self._deliver_as_guest_redelivery(event)
                    self.assertEqual(handler.call_count, 1)
                self.assertEqual([row.status for row in self._redelivery_log_rows(event)], ["success"])

    def test_a_first_a_repeated_and_an_unhandled_delivery_answer_alike(self):
        event = self._redelivery_event(PontoEventType.SYNC_NO_CHANGE)
        first = self._deliver_as_guest_redelivery(event)
        repeated = self._deliver_as_guest_redelivery(event)
        unhandled = self._deliver_as_guest_redelivery(self._redelivery_event(PontoEventType.ORGANIZATION_BLOCKED))

        seen = [
            (answer.http, answer.body, answer.response, answer.messages, answer.error_logs, answer.queued)
            for answer in (first, repeated, unhandled)
        ]
        self.assertEqual(seen[0], (200, {"status": "ok"}, {}, [], 0, []))
        self.assertEqual(seen[1], seen[0])
        self.assertEqual(seen[2], seen[0])

    def test_a_repeated_delivery_with_a_refused_signature_is_still_refused(self):
        event = self._redelivery_event(PontoEventType.SYNC_NO_CHANGE)
        self.assertEqual(self._deliver_as_guest_redelivery(event).http, 200)
        self.expectErrorLog("Ponto", "ponto", "Signature")

        refused = self._deliver_as_guest_redelivery(event, verify=MagicMock(side_effect=PontoWebhookError("bad signature")))

        self.assertEqual((refused.http, refused.body), (401, {"status": "error"}))


class TestPontoWebhookSameEventAtOnce(PontoRedeliveryCase):
    def _redelivery_other_session(self):
        other = frappe.database.get_db(
            socket=frappe.db.socket,
            host=frappe.db.host,
            user=frappe.db.user,
            password=frappe.db.password,
            port=frappe.db.port,
            cur_db_name=frappe.db.cur_db_name,
        )
        other.connect()
        self.addCleanup(other.close)
        return other

    @staticmethod
    def _redelivery_record_key(event):
        return compute_webhook_hash(event["data"]["id"], json.dumps(event))

    def test_a_delivery_does_no_work_while_the_same_event_is_being_handled(self):
        event = self._redelivery_event(PontoEventType.ACCOUNT_TRANSACTIONS_CREATED)
        other = self._redelivery_other_session()
        lock = database_lock_name(f"ponto_webhook_delivery:{self._redelivery_record_key(event)}")
        self.assertEqual(other.sql("SELECT GET_LOCK(%s, 0)", lock)[0][0], 1)

        with self._redelivery_handled() as handled:
            waiting = self._deliver_as_guest_redelivery(event)

            self.assertEqual(handled.call_count, 0, "handled while another delivery held the event")
            self.assertEqual((waiting.http, waiting.body), (503, {"status": "error"}))
            self.assertEqual((waiting.queued, waiting.error_logs, waiting.messages), ([], 0, []))
            self.assertEqual(self._redelivery_log_rows(event), [])

            # Control: another event is not held up, and this one runs once the first is done.
            self.assertEqual(len(self._deliver_as_guest_redelivery(self._redelivery_event(PontoEventType.ACCOUNT_TRANSACTIONS_CREATED)).queued), 1)
            other.sql("SELECT RELEASE_LOCK(%s)", lock)
            self.assertEqual(len(self._deliver_as_guest_redelivery(event).queued), 1)
            self.assertEqual(handled.call_count, 2)
        # The event is free again for the next delivery.
        self.assertEqual(other.sql("SELECT GET_LOCK(%s, 0)", lock)[0][0], 1)

    def test_a_delivery_sees_what_another_session_recorded_after_its_own_first_read(self):
        event = self._redelivery_event(PontoEventType.ACCOUNT_TRANSACTIONS_CREATED)
        frappe.db.rollback()
        frappe.db.sql("SELECT COUNT(*) FROM `tabWebhook Processing Log`")  # this session's read view starts
        other = self._redelivery_other_session()
        other.sql(
            """
            INSERT INTO `tabWebhook Processing Log`
                (name, creation, modified, owner, modified_by, webhook_id, webhook_type, webhook_hash,
                 status, processed_at)
            VALUES (%s, NOW(), NOW(), 'Administrator', 'Administrator', %s, 'ponto_account', %s,
                 'success', NOW())
            """,
            (f"WEBHOOK-{self.tag}", event["data"]["id"], self._redelivery_record_key(event)),
        )
        other.commit()
        # Control: a plain read in this session does not see the other session's row.
        self.assertFalse(frappe.db.exists(LOG, {"webhook_id": event["data"]["id"]}))

        with self._redelivery_handled() as handled:
            answer = self._deliver_as_guest_redelivery(event)

        self.assertEqual(handled.call_count, 0, "processed again although it was recorded as done")
        self.assertEqual((answer.http, answer.body, answer.queued), (200, {"status": "ok"}, []))

    def test_two_deliveries_of_one_event_at_the_same_moment_are_handled_once(self):
        """Two sessions deliver the same event. The first is held between its handler and its log row
        until the second is through (or two seconds have passed), so the second can only be kept out by
        a record that is written while the first still holds the event."""
        event = self._redelivery_event(PontoEventType.ACCOUNT_TRANSACTIONS_CREATED)
        raw = json.dumps(event).encode()
        site, sites_path = frappe.local.site, frappe.local.sites_path
        handled, answers, problems = [], {}, []
        first_in_handler, second_through, guard = Event(), Event(), Lock()
        held = []
        real_log = webhook_module._create_webhook_log

        def handler_spy(event_data):
            handled.append(1)
            first_in_handler.set()
            return {"handled": True, "action": "transaction_import_queued"}

        def log_after_the_other_delivery(**kwargs):
            with guard:
                first = not held
                held.append(1)
            if first:
                second_through.wait(2)
            return real_log(**kwargs)

        def deliver_in_a_session_of_its_own(label):
            try:
                frappe.init(site=site, sites_path=sites_path)
                frappe.connect()
                frappe.set_user("Guest")
                builder = EnvironBuilder(
                    method="POST",
                    path="/api/method/ponto",
                    data=raw,
                    content_type="application/json",
                    headers={"Signature": SIGNED},
                )
                frappe.local.request = Request(builder.get_environ())
                frappe.local.response = frappe._dict()
                frappe.local.message_log = []
                body = webhook_module.handle_ponto_webhook()
                answers[label] = (frappe.local.response.get("http_status_code") or 200, body)
            except Exception as error:  # reported on the main thread below
                problems.append(f"{label}: {type(error).__name__}: {error}")
            finally:
                if label == "second":
                    second_through.set()
                frappe.destroy()

        limiter = MagicMock()
        limiter.check_rate_limit.return_value = (True, None)
        threads = [
            Thread(target=deliver_in_a_session_of_its_own, args=(label,), daemon=True)
            for label in ("first", "second")
        ]
        # Mock justified: the verifier fetches the provider's keys over the network.
        with patch.object(webhook_module, "verify_ponto_webhook", MagicMock(return_value={})):
            # Mock justified: the limiter counts per address in the shared cache.
            with patch.object(webhook_module, "get_webhook_rate_limiter", return_value=limiter):
                # Mock justified: call counter in place of the queue; call-through wrapper on the log.
                with patch.object(
                    webhook_module, "handle_transactions_created", side_effect=handler_spy
                ), patch.object(
                    webhook_module, "_create_webhook_log", side_effect=log_after_the_other_delivery
                ):
                    threads[0].start()
                    self.assertTrue(first_in_handler.wait(20), problems)
                    threads[1].start()
                    for thread in threads:
                        thread.join(30)

        self.assertEqual([thread.is_alive() for thread in threads], [False, False])
        self.assertEqual(problems, [])
        self.assertEqual(len(handled), 1, "both deliveries were handled")
        self.assertEqual(answers, {"first": (200, {"status": "ok"}), "second": (200, {"status": "ok"})})
        frappe.db.rollback()  # a new read view
        self.assertEqual([row.status for row in self._redelivery_log_rows(event)], ["success"])
