"""Revoking a Mollie mandate must stop while a subscription may still be active (#4859).

Mollie is imitated below ``requests``, so the real Mollie library does the paging, the deletes and the
error wrapping. ``_Mollie4859`` keeps the state (which subscriptions and which mandate still exist), so
a test can compare what staff are told with what is left at Mollie, and can run the action twice.
"""

import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import frappe
import requests
from mollie.api.client import Client
from requests.adapters import HTTPAdapter
from rq.timeouts import JobTimeoutException

from verenigingen.templates.pages import mollie_payments_debug as page
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.core.compliance.audit_trail import ImmutableAuditTrail
from verenigingen.verenigingen_payments.mollie.core.client import MollieClient

CUSTOMER = "cst_4859"
MANDATE = "mdt_4859"


class _Mollie4859:
    """One customer with one mandate; ``faults`` maps (method, resource or id) to an answer or exception."""

    def __init__(self, page_size=50, **statuses):
        self.subscriptions = {f"sub_{name}": status for name, status in statuses.items()}
        self.mandate_exists = True
        self.page_size = page_size
        self.faults = {}
        self.deletes = []

    def live(self):
        return [name for name, status in self.subscriptions.items() if status not in ("canceled", "completed")]

    def send(self, _adapter, request, **_kwargs):
        url = urlsplit(request.url)
        name = url.path.rsplit("/", 1)[-1]
        if request.method == "DELETE":
            self.deletes.append(name)
        fault = self.faults.get((request.method, name))
        if callable(fault):
            fault = fault()
        if isinstance(fault, Exception):
            raise fault
        status, body = fault or self._answer(request.method, name, parse_qs(url.query))
        response = requests.Response()
        response.status_code = status
        response.url = request.url
        response.request = request
        response.headers["Content-Type"] = "application/hal+json"
        response._content = json.dumps(body).encode() if body is not None else b""
        return response

    def _answer(self, method, name, query):
        if name == CUSTOMER:
            return 200, {"resource": "customer", "id": CUSTOMER}
        if name == "subscriptions":
            return 200, self._subscription_page(int(query.get("from", ["0"])[0]))
        if method == "DELETE" and name == MANDATE:
            if not self.mandate_exists:
                return _problem_4859(410, "The mandate is no longer available")
            self.mandate_exists = False
            return 204, None
        if method == "DELETE" and name in self.live():
            self.subscriptions[name] = "canceled"
            return 200, {"resource": "subscription", "id": name, "status": "canceled"}
        return _problem_4859(404, "No subscription exists with that token")

    def _subscription_page(self, start):
        end = start + self.page_size
        items = [{"id": name, "status": status} for name, status in self.subscriptions.items()]
        next_url = f"https://api.mollie.com/v2/customers/{CUSTOMER}/subscriptions?from={end}"
        return {
            "_embedded": {"subscriptions": items[start:end]},
            "count": len(items[start:end]),
            "_links": {"next": {"href": next_url} if end < len(items) else None},
        }


def _problem_4859(status, detail):
    return status, {"status": status, "title": "Problem", "detail": detail}


class TestRevokeMandateNeedsSubscriptions4859(EnhancedTestCase):
    def _revoke(self, mollie):
        """Call the endpoint behind the button on the member form."""
        client = MollieClient(api_key="test_4859")
        client._mollie_client = Client(retry=0)
        client._mollie_client.set_api_key("test_4859")
        # Mock justified: Mollie is an external service and must never be reached from a test.
        with (
            patch.object(HTTPAdapter, "send", lambda adapter, request, **kw: mollie.send(adapter, request, **kw)),
            patch("verenigingen.services.mollie_debug_service.MollieClient", return_value=client),
            self.set_user("Administrator"),
        ):
            return page.admin_revoke_mandate(CUSTOMER, MANDATE, reason="test 4859")

    def _assert_refused(self, mollie, result, cancelled, active):
        self.assertEqual(result["status"], "error")
        self.assertTrue(mollie.mandate_exists, "the mandate was revoked")
        self.assertNotIn(MANDATE, mollie.deletes)
        # member.js shows `error`, the debug page shows `message`
        self.assertEqual(result["error"], result["message"])
        self.assertIn("mandate was not revoked", result["error"])
        self.assertEqual(result["cancelled_subscriptions"], cancelled)
        self.assertEqual(result["active_subscriptions"], active)
        for name in [*cancelled, *(active or [])]:
            self.assertIn(name, result["error"])

    def _assert_done(self, mollie, result, cancelled):
        self.assertEqual(result["status"], "success")
        self.assertNotIn("error", result)
        self.assertEqual(result["cancelled_subscriptions"], cancelled)
        self.assertEqual(mollie.live(), [])
        self.assertFalse(mollie.mandate_exists)

    def test_list_failure_keeps_the_mandate_and_a_second_run_finishes(self):
        self.expectErrorLog("Mollie Client")
        mollie = _Mollie4859(one="active")
        mollie.faults["GET", "subscriptions"] = _problem_4859(503, "Service is down")
        result = self._revoke(mollie)
        self._assert_refused(mollie, result, cancelled=[], active=None)
        self.assertIn("Service is down", result["error"])
        self.assertEqual(mollie.deletes, [])

        mollie.faults.clear()
        self._assert_done(mollie, self._revoke(mollie), ["sub_one"])

    def test_no_connection_to_mollie_is_refused_with_text(self):
        self.expectErrorLog("Mollie Client")
        mollie = _Mollie4859(one="active")
        mollie.faults["GET", CUSTOMER] = requests.exceptions.ConnectionError("no route")
        self._assert_refused(mollie, self._revoke(mollie), cancelled=[], active=None)

    def test_second_of_two_cancellations_fails_and_a_second_run_finishes(self):
        mollie = _Mollie4859(one="active", two="active")
        mollie.faults["DELETE", "sub_two"] = _problem_4859(500, "Try again")
        result = self._revoke(mollie)
        self._assert_refused(mollie, result, cancelled=["sub_one"], active=["sub_two"])
        self.assertIn("Try again", result["error"])
        self.assertEqual(result["active_subscriptions"], mollie.live())

        mollie.faults.clear()
        self._assert_done(mollie, self._revoke(mollie), ["sub_two"])

    def test_a_failure_does_not_stop_the_other_cancellations(self):
        mollie = _Mollie4859(one="active", two="active")
        mollie.faults["DELETE", "sub_one"] = _problem_4859(500, "Try again")
        self._assert_refused(mollie, self._revoke(mollie), cancelled=["sub_two"], active=["sub_one"])

    def test_not_found_answer_is_not_believed_while_mollie_lists_it_as_active(self):
        mollie = _Mollie4859(one="active")
        mollie.faults["DELETE", "sub_one"] = _problem_4859(404, "Subscription not found or has been cancelled")
        self._assert_refused(mollie, self._revoke(mollie), cancelled=[], active=["sub_one"])

    def test_subscription_that_ended_meanwhile_counts_as_cancelled(self):
        for left_behind in ("canceled", None):
            with self.subTest(left_behind=left_behind):
                mollie = _Mollie4859(one="active", two="active")

                def ended_elsewhere(mollie=mollie, left_behind=left_behind):
                    mollie.subscriptions.pop("sub_two")
                    if left_behind:
                        mollie.subscriptions["sub_two"] = left_behind
                    return _problem_4859(404, "Subscription not found or has been cancelled")

                mollie.faults["DELETE", "sub_two"] = ended_elsewhere
                self._assert_done(mollie, self._revoke(mollie), ["sub_one", "sub_two"])

    def test_cancel_failure_with_failing_check_is_refused(self):
        self.expectErrorLog("Mollie Client")
        mollie = _Mollie4859(one="active")

        def outage_starts():
            mollie.faults["GET", "subscriptions"] = _problem_4859(503, "Service is down")
            return _problem_4859(404, "Subscription not found or has been cancelled")

        mollie.faults["DELETE", "sub_one"] = outage_starts
        self._assert_refused(mollie, self._revoke(mollie), cancelled=[], active=["sub_one"])

    def test_subscription_on_the_second_page_is_cancelled(self):
        mollie = _Mollie4859(page_size=1, one="active", two="active", three="active")
        self._assert_done(mollie, self._revoke(mollie), ["sub_one", "sub_two", "sub_three"])

    def test_second_page_failure_is_refused_before_anything_is_cancelled(self):
        self.expectErrorLog("Mollie Client")
        mollie = _Mollie4859(page_size=1, one="active", two="active")
        requested = []

        def first_page_only():
            requested.append(1)
            return _problem_4859(503, "Service is down") if len(requested) > 1 else None

        mollie.faults["GET", "subscriptions"] = first_page_only
        self._assert_refused(mollie, self._revoke(mollie), cancelled=[], active=None)
        self.assertEqual(mollie.deletes, [])

    def test_suspended_and_pending_are_cancelled_and_ended_ones_left_alone(self):
        mollie = _Mollie4859(a="suspended", b="pending", c="canceled", d="completed")
        self._assert_done(mollie, self._revoke(mollie), ["sub_a", "sub_b"])
        self.assertEqual(mollie.deletes, ["sub_a", "sub_b", MANDATE])

    def test_unknown_status_is_cancelled_too(self):
        mollie = _Mollie4859(one="a_new_status")
        self._assert_done(mollie, self._revoke(mollie), ["sub_one"])

    def test_lasting_refusal_points_to_the_mollie_dashboard(self):
        mollie = _Mollie4859(one="suspended")
        mollie.faults["DELETE", "sub_one"] = _problem_4859(422, "The subscription cannot be cancelled")
        result = self._revoke(mollie)
        self._assert_refused(mollie, result, cancelled=[], active=["sub_one"])
        self.assertIn("cancel them in the Mollie dashboard", result["error"])

        # Staff cancel it there; the next run finishes
        mollie.subscriptions["sub_one"] = "canceled"
        self._assert_done(mollie, self._revoke(mollie), [])

    def test_gone_second_page_is_not_read_as_a_deleted_customer(self):
        self.expectErrorLog("Mollie Client")
        mollie = _Mollie4859(page_size=1, one="active", two="active")
        requested = []

        def second_page_gone():
            requested.append(1)
            return _problem_4859(410, "The page is no longer available") if len(requested) > 1 else None

        mollie.faults["GET", "subscriptions"] = second_page_gone
        self._assert_refused(mollie, self._revoke(mollie), cancelled=[], active=None)
        self.assertEqual(mollie.deletes, [])

    def test_member_without_subscriptions(self):
        mollie = _Mollie4859()
        self._assert_done(mollie, self._revoke(mollie), [])

    def test_already_revoked_mandate_still_reports_the_cancelled_subscription(self):
        mollie = _Mollie4859(one="pending")
        mollie.mandate_exists = False
        result = self._revoke(mollie)
        self.assertEqual(result["status"], "warning")
        self.assertEqual(result["cancelled_subscriptions"], ["sub_one"])
        self.assertEqual(mollie.live(), [])

    def test_failed_revocation_after_cancellations_says_what_was_cancelled(self):
        mollie = _Mollie4859(one="active")
        mollie.faults["DELETE", MANDATE] = _problem_4859(500, "Try again")
        result = self._revoke(mollie)
        self.assertEqual(result["status"], "error")
        self.assertIn("did not confirm that the mandate was revoked", result["error"])
        self.assertIn("sub_one", result["error"])
        self.assertEqual(result["active_subscriptions"], [])
        self.assertTrue(mollie.mandate_exists)

        mollie.faults.clear()
        self._assert_done(mollie, self._revoke(mollie), [])

    def test_failure_after_the_revocation_does_not_claim_that_the_mandate_remains(self):
        self.expectErrorLog("Admin mandate revocation error")
        mollie = _Mollie4859(one="active")

        def fail_for_the_revocation(*args, details=None, **kwargs):
            if (details or {}).get("action") == "mandate_revocation":
                raise RuntimeError("audit failed")

        with patch.object(ImmutableAuditTrail, "log_event", side_effect=fail_for_the_revocation):
            with self.assertRaisesRegex(frappe.ValidationError, "audit failed"):
                self._revoke(mollie)
        self.assertFalse(mollie.mandate_exists)

    def test_refusal_is_recorded_in_the_audit_trail(self):
        mollie = _Mollie4859(one="active", two="active")
        mollie.faults["DELETE", "sub_two"] = _problem_4859(500, "Try again")
        with patch.object(ImmutableAuditTrail, "log_event") as log_event:
            self._revoke(mollie)
        details = [call.kwargs["details"] for call in log_event.call_args_list if "details" in call.kwargs]
        incomplete = [d for d in details if d.get("action") == "mandate_revocation_incomplete"]
        self.assertEqual(len(incomplete), 1)
        self.assertEqual(incomplete[0]["cancelled_subscriptions"], ["sub_one"])
        self.assertEqual(incomplete[0]["active_subscriptions"], ["sub_two"])

    def test_deleted_customer_keeps_the_already_revoked_answer(self):
        self.expectErrorLog("Mollie Client")
        mollie = _Mollie4859()
        mollie.faults["GET", CUSTOMER] = _problem_4859(410, "The customer is no longer available")
        self.assertEqual(self._revoke(mollie)["status"], "warning")

    def test_lock_errors_and_job_timeouts_keep_their_type(self):
        self.expectErrorLog("Mollie Client")
        steps = {
            "list": ("GET", "subscriptions"),
            "cancel": ("DELETE", "sub_one"),
            "revoke": ("DELETE", MANDATE),
        }
        for error in (frappe.QueryDeadlockError, frappe.QueryTimeoutError, JobTimeoutException):
            for step, request in steps.items():
                with self.subTest(step=step, error=error.__name__):
                    mollie = _Mollie4859(one="active")
                    mollie.faults[request] = error("4859")
                    with self.assertRaises(error):
                        self._revoke(mollie)
                    self.assertTrue(mollie.mandate_exists)
