"""
#4860: the payment syncs and the subscription sync went on after a lock error or a job timeout, counted a
failed payment as synced, and called a member that could not be saved a success.

The real client and SDK run against a stubbed transport (``HTTPAdapter.send``), so nothing leaves this
machine. Lock errors come from the driver, or from inside a request where MollieClient wraps them.
"""

import json
from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import add_to_date
from mollie.api.client import Client as MollieSDK
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault, is_select_statement
from verenigingen.tests.payment.test_audit_trail_integrity import AuditLogFixtureMixin
from verenigingen.tests.payment.test_mollie_settlements_fetch_failure_4776 import (
    _MollieFetchFailureMixin4776,
    _no_connection_4776,
)
from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings import MollieSettings
from verenigingen.verenigingen_payments.mollie.api.sync import (
    bulk_sync_recent_payments,
    sync_customer_payments,
    sync_member_subscriptions,
    sync_payment_status,
    sync_subscription_status,
)
from verenigingen.verenigingen_payments.utils.payment_gateways import PaymentGatewayFactory

MUST_PASS_4860 = (
    frappe.QueryDeadlockError("stubbed"),
    frappe.QueryTimeoutError("stubbed"),
    JobTimeoutException("stubbed"),
)
LOCK_CODES_4860 = {
    1213: frappe.QueryDeadlockError,
    1205: frappe.QueryTimeoutError,
    1020: frappe.QueryDeadlockError,
}
# Everything in which a payment could be booked, plus the log that marks a payment as done.
BOOKINGS_4860 = ("Payment Entry", "Journal Entry", "GL Entry", "Bank Transaction", "Mollie Audit Log")


def _raising_4860(error):
    def answer(request):
        raise error

    return answer


class _MollieSync4860(AuditLogFixtureMixin, _MollieFetchFailureMixin4776, VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.uid = frappe.generate_hash(length=10)
        self.customer = f"cst_{self.uid}"
        sdk = MollieSDK()
        sdk.set_api_key("test_" + "d" * 30)
        # Mock justified: a test site has no Mollie key. The SDK itself is real.
        configured = patch.object(MollieSettings, "get_mollie_client", return_value=sdk)
        configured.start()
        self.addCleanup(configured.stop)

    @contextmanager
    def _fault_4860(self, code, **selectors):
        with driver_fault(code, rollback_sql="ROLLBACK", **selectors) as fired:
            yield
        self.assertTrue(fired, "premise: the fault was raised")


class TestPaymentSyncErrors4860(_MollieSync4860):
    def setUp(self):
        super().setUp()
        self.first, self.second = (f"tr_{letter}{self.uid}" for letter in "ab")

    def _payment_4860(self, payment_id, status="paid"):
        return {
            "resource": "payment",
            "id": payment_id,
            "status": status,
            "amount": {"value": "25.00", "currency": "EUR"},
            "description": "stubbed",
            "metadata": {"payment_type": "membership_dues", "member_id": "M-4860"},
        }

    def _mollie_4860(self, **answers):
        """Two paid payments of one customer, both also in the log that the bulk sync reads."""
        payments = [self._payment_4860(name) for name in (self.first, self.second)]
        found = {p["id"]: (lambda request, body=p: (200, body)) for p in payments}
        return self._stub_4776(
            **{
                self.customer: lambda request: (200, {"resource": "customer", "id": self.customer}),
                "payments": payments,
                **found,
                **answers,
            }
        )

    def _log_4860(self, event_type, payment_id):
        self._make_audit_log_entry(
            event_type=event_type,
            event_category="payment",
            timestamp=add_to_date(None, hours=2),  # see _bulk_4860
            event_data=json.dumps({"payment_id": payment_id}),
        )

    def _bulk_4860(self):
        """The window starts an hour from now, so that rows of other tests on this site are outside it."""
        return bulk_sync_recent_payments(hours=-1)

    def _log_both_4860(self):
        frappe.db.rollback()  # the rows of the test or sync before this one
        for payment_id in (self.first, self.second):
            self._log_4860("payment_created", payment_id)

    def _syncs_4860(self):
        """Each payment sync by name."""
        calls = {
            "sync_customer_payments": lambda: sync_customer_payments(self.customer),
            "bulk_sync_recent_payments": self._bulk_4860,
        }
        for name, call in calls.items():
            self._log_both_4860()
            yield name, call

    def test_lock_errors_and_job_timeouts_inside_a_request_keep_their_type(self):
        """MollieClient wraps every error in a MolliePaymentError, so the type is only in its context."""
        for error in MUST_PASS_4860:
            for name, call in self._syncs_4860():
                with self.subTest(sync=name, error=type(error).__name__):
                    self._mollie_4860(**{self.first: _raising_4860(error), self.second: _raising_4860(error)})
                    with self.assertRaises(type(error)):
                        call()

    def test_a_lock_error_while_the_payments_are_listed_keeps_its_type(self):
        for error in MUST_PASS_4860:
            with self.subTest(error=type(error).__name__):
                self._mollie_4860(payments=_raising_4860(error))
                with self.assertRaises(type(error)):
                    sync_customer_payments(self.customer)

    def test_a_lock_error_of_the_database_stops_the_sync(self):
        for code, expected in LOCK_CODES_4860.items():
            for name, call in self._syncs_4860():
                with self.subTest(sync=name, code=code):
                    self._mollie_4860()
                    with self._fault_4860(
                        code,
                        predicate=lambda text, args: is_select_statement(text)
                        and "payment_completed" in f"{text} {args}",
                    ):
                        with self.assertRaises(expected):
                            call()

    def test_a_job_timeout_while_the_payment_service_starts_is_not_swallowed(self):
        """RQ gives the signal once: swallowed there, the sync ran on past its time limit."""
        for name, call in self._syncs_4860():
            with self.subTest(sync=name):
                self._mollie_4860()
                # Mock justified: RQ's alarm goes off inside this call.
                with patch.object(
                    PaymentGatewayFactory, "get_gateway", side_effect=JobTimeoutException("stubbed")
                ) as reached:
                    with self.assertRaises(JobTimeoutException):
                        call()
                reached.assert_called_once()

    def test_a_deadlock_while_the_payment_service_starts_is_not_swallowed(self):
        for name, call in self._syncs_4860():
            with self.subTest(sync=name):
                self._mollie_4860()
                # Mock justified: the gateway reads its settings here, from a cache in most runs.
                with patch.object(
                    PaymentGatewayFactory, "get_gateway", side_effect=frappe.QueryDeadlockError("stubbed")
                ) as reached:
                    with self.assertRaises(frappe.QueryDeadlockError):
                        call()
                reached.assert_called_once()

    def test_control_a_gateway_that_is_not_configured_does_not_stop_the_sync(self):
        self._mollie_4860()
        with patch.object(PaymentGatewayFactory, "get_gateway", side_effect=frappe.ValidationError("stubbed")):
            result = sync_customer_payments(self.customer)
        self.assertEqual((result["status"], result["payments_synced"]), ("success", 2), result)

    def test_an_ordinary_error_of_one_payment_is_shown_and_not_counted(self):
        self._mollie_4860(**{self.first: _no_connection_4776})
        result = sync_customer_payments(self.customer)
        self.assertEqual((result["status"], result["payments_synced"]), ("error", 1), result)
        failed, synced = result["payments"]
        self.assertEqual(failed["id"], self.first)
        self.assertIn("stubbed", failed["error"], "the reason is given")
        self.assertEqual(synced["id"], self.second)
        self.assertTrue(synced["processing_result"]["processed"], "the next payment is still done")

    def test_an_ordinary_error_in_the_bulk_sync_is_shown_and_not_counted(self):
        self._log_both_4860()
        self._mollie_4860(**{self.first: _no_connection_4776})
        results = self._bulk_4860()["results"]
        self.assertEqual((results["synced"], results["errors"], results["skipped"]), (1, 1, 0), results)
        details = {row["payment_id"]: row for row in results["details"]}
        self.assertIn("stubbed", details[self.first]["error"])
        self.assertNotIn("error", details[self.second])

    def test_a_second_run_after_a_lock_error_does_everything_again_and_books_nothing(self):
        def bookings():
            return {doctype: frappe.db.count(doctype) for doctype in BOOKINGS_4860}

        deadlock = _raising_4860(frappe.QueryDeadlockError("stubbed"))
        for name, call in self._syncs_4860():
            with self.subTest(sync=name):
                before = bookings()
                self._mollie_4860(**{self.second: deadlock})
                with self.assertRaises(frappe.QueryDeadlockError):
                    call()
                self.assertEqual(bookings(), before, "nothing is left of the run that stopped")

                requested = self._mollie_4860()
                result = call()
                self.assertEqual(result.get("payments_synced", result.get("results", {}).get("synced")), 2)
                for payment_id in (self.first, self.second):
                    self.assertIn(f"/v2/payments/{payment_id}", requested)
                self.assertEqual(bookings(), before, "and the second run books nothing twice")

    def test_a_payment_that_is_logged_as_completed_is_not_done_again(self):
        for name, call in self._syncs_4860():
            with self.subTest(sync=name):
                self._log_4860("payment_completed", self.first)
                self._mollie_4860()
                result = call()
                rows = result.get("payments") or result["results"]["details"]
                done = {row.get("id") or row["payment_id"]: "processing_result" in row for row in rows}
                self.assertEqual(done, {self.first: False, self.second: True})

    def test_the_sync_of_one_payment_keeps_the_type_as_well(self):
        for error in MUST_PASS_4860:
            with self.subTest(error=type(error).__name__):
                self._mollie_4860(**{self.first: _raising_4860(error)})
                with self.assertRaises(type(error)):
                    sync_payment_status(self.first)


class TestSubscriptionSyncErrors4860(_MollieSync4860):
    def setUp(self):
        super().setUp()
        self.subscription = f"sub_{self.uid}"
        self.members = [self._member_4860(number) for number in ("One", "Two")]
        self._mollie_4860()

    def _member_4860(self, number):
        member = self.create_test_member(
            first_name="Lock", last_name=f"{number}{self.uid}", email=f"lock-4860-{number}-{self.uid}@example.com"
        ).name
        frappe.db.set_value(
            "Member",
            member,
            {
                "mollie_customer_id": self.customer,
                "mollie_subscription_id": self.subscription,
                "subscription_status": "active",
            },
        )
        return member

    def _mollie_4860(self, subscription=None):
        found = {
            "resource": "subscription",
            "id": self.subscription,
            "_links": {"customer": {"href": f"https://api.mollie.com/v2/customers/{self.customer}"}},
            "status": "suspended",
            "amount": {"value": "25.00", "currency": "EUR"},
            "interval": "1 month",
        }
        self._stub_4776(
            **{
                self.customer: lambda request: (200, {"resource": "customer", "id": self.customer}),
                self.subscription: subscription or (lambda request: (200, found)),
            }
        )

    def _sync_4860(self):
        return sync_subscription_status(self.customer, self.subscription)

    def _stored_4860(self):
        return [frappe.db.get_value("Member", name, "subscription_status") for name in self.members]

    @contextmanager
    def _on_update_4860(self, *members, error):
        """The save of these members fails AFTER their row is written."""
        from verenigingen.verenigingen.doctype.member.member import Member

        real = Member.run_method

        def run_method(doc, method, *args, **kwargs):
            if method == "on_update" and doc.name in members:
                self.assertEqual(frappe.db.get_value("Member", doc.name, "subscription_status"), "suspended")
                raise error
            return real(doc, method, *args, **kwargs)

        with patch.object(Member, "run_method", run_method):
            yield

    def test_a_member_that_cannot_be_saved_is_an_error_with_the_reason(self):
        with self._on_update_4860(*self.members, error=frappe.ValidationError("refused 4860")):
            result = self._sync_4860()
        self.assertEqual((result["status"], result["local_updates"]["updated_records"]), ("error", 0), result)
        for member in self.members:
            self.assertIn(member, result["message"])
        self.assertIn("refused 4860", result["message"])
        self.assertEqual(self._stored_4860(), ["active", "active"], "no half-saved member stays behind")

    def test_one_of_two_members_that_cannot_be_saved_is_an_error_and_the_other_is_kept(self):
        # The members are done in order of name: one failure before and one after the member that is saved.
        for failing, stored in ((0, ["active", "suspended"]), (1, ["suspended", "active"])):
            with self.subTest(failing=failing):
                frappe.db.set_value("Member", {"name": ("in", self.members)}, "subscription_status", "active")
                with self._on_update_4860(self.members[failing], error=frappe.ValidationError("refused 4860")):
                    result = self._sync_4860()
                self.assertEqual(
                    (result["status"], result["local_updates"]["updated_records"]), ("error", 1), result
                )
                self.assertIn("refused 4860", result["message"])
                self.assertEqual(self._stored_4860(), stored)

    def test_the_member_sync_leaves_no_half_saved_member_and_sends_no_mail_about_it(self):
        notify = "verenigingen.verenigingen_payments.mollie.api.sync._notify_subscription_status_change"
        for error in (frappe.ValidationError("refused 4860"), None):
            with self.subTest(error=error):
                # Mock justified: whether the mail step is reached, not the mail itself.
                with patch(notify) as mailed:
                    if error:
                        with self._on_update_4860(self.members[0], error=error):
                            result = sync_member_subscriptions(self.members[0])
                    else:
                        result = sync_member_subscriptions(self.members[0])
                expected = ("error", 0, "active", 0) if error else ("success", 1, "suspended", 1)
                self.assertEqual(
                    (result["status"], result["subscriptions_synced"], self._stored_4860()[0], mailed.call_count),
                    expected,
                    result,
                )

    def test_control_saved_members_are_a_success(self):
        result = self._sync_4860()
        self.assertEqual((result["status"], result["local_updates"]["updated_records"]), ("success", 2), result)
        self.assertNotIn("message", result)
        self.assertEqual(self._stored_4860(), ["suspended", "suspended"])

    def test_control_a_subscription_of_nobody_is_a_success_with_none(self):
        frappe.db.set_value("Member", {"name": ("in", self.members)}, "mollie_subscription_id", None)
        result = self._sync_4860()
        self.assertEqual((result["status"], result["local_updates"]["updated_records"]), ("success", 0), result)

    def test_lock_errors_and_job_timeouts_inside_the_request_keep_their_type(self):
        for error in MUST_PASS_4860:
            with self.subTest(error=type(error).__name__):
                self._mollie_4860(_raising_4860(error))
                with self.assertRaises(type(error)):
                    self._sync_4860()

    def test_a_job_timeout_while_a_member_is_saved_keeps_its_type(self):
        with self._on_update_4860(self.members[0], error=JobTimeoutException("stubbed")):
            with self.assertRaises(JobTimeoutException):
                self._sync_4860()

    def _assert_lock_error_4860(self, code, **selectors):
        with self._fault_4860(code, frames={"_update_local_subscription_records"}, **selectors):
            with self.assertRaises(LOCK_CODES_4860[code]):
                self._sync_4860()

    def test_a_deadlock_while_a_member_is_saved_keeps_its_type(self):
        self._assert_lock_error_4860(1213, write_only=True, match="tabMember`")

    def test_a_lock_timeout_while_a_member_is_saved_keeps_its_type(self):
        self._assert_lock_error_4860(1205, write_only=True, match="tabMember`")

    def test_a_changed_record_while_a_member_is_saved_keeps_its_type(self):
        self._assert_lock_error_4860(1020, write_only=True, match="tabMember`")

    def test_a_deadlock_while_the_members_are_looked_up_keeps_its_type(self):
        self._assert_lock_error_4860(1213, match="mollie_customer_id")
