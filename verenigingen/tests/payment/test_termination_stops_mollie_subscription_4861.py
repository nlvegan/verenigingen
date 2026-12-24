"""Ending a membership stops the member's Mollie dues subscription, after the commit (#4861).

Mollie is imitated below ``requests``, so the real Mollie library and the real client do the calls and
the error wrapping. The queue is imitated below ``frappe.enqueue``: a live worker must not pick the job
up, and the test can see WHEN it is queued. ``_run_queued`` then calls the job itself.
"""

import json
from unittest.mock import patch
from urllib.parse import urlsplit

import frappe
import requests
from frappe.client import insert as client_insert
from frappe.utils import add_days, now_datetime, today
from mollie.api.client import Client
from requests.adapters import HTTPAdapter
from rq.timeouts import JobTimeoutException

from verenigingen.services.termination import mollie_subscription_cancellation as job
from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.utils.notification_helpers import notify_administrators
from verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings import MollieSettings

REQUEST = "Membership Termination Request"
JOB_4861 = f"{job.__name__}.cancel_noted_subscription"


class _Mollie4861:
    """Customers with their subscriptions; ``faults`` maps (method, id) to an answer or an exception."""

    def __init__(self, customers):
        self.customers = customers
        self.metadata = {}
        self.faults = {}
        self.calls = []

    def deleted(self):
        return [name for method, name in self.calls if method == "DELETE"]

    def send(self, _adapter, request, **_kwargs):
        parts = urlsplit(request.url).path.strip("/").split("/")
        customer, name = parts[2], parts[-1]
        self.calls.append((request.method, name))
        fault = self.faults.get((request.method, name))
        if callable(fault):
            fault = fault()
        if isinstance(fault, Exception):
            raise fault
        status, body = fault or self._answer(request.method, customer, name)
        response = requests.Response()
        response.status_code = status
        response.url = request.url
        response.request = request
        response.headers["Content-Type"] = "application/hal+json"
        response._content = json.dumps(body).encode()
        return response

    def _answer(self, method, customer, name):
        if customer not in self.customers:
            return _problem_4861(404, "No customer exists with token")
        if name == customer:
            return 200, {"resource": "customer", "id": customer}
        subscriptions = self.customers[customer]
        if name not in subscriptions or (method == "DELETE" and subscriptions[name] == "canceled"):
            return _problem_4861(404, "No subscription exists with token")
        if method == "DELETE":
            subscriptions[name] = "canceled"
        return 200, {
            "resource": "subscription",
            "id": name,
            "status": subscriptions[name],
            "metadata": self.metadata.get(name),
        }


def _dues_metadata_4861(member, **more):
    """What the gateway writes for a member's dues; an amendment adds the last two."""
    return {
        "member_id": member,
        "subscription_type": "membership_dues",
        "reference_doctype": "Member",
        "reference_docname": member,
        **more,
    }


# What the two donation flows in payment_gateways.py write. A direct one may have no Donation yet.
DONATION_METADATA_4861 = {
    "direct": {
        "payment_id": "tr_1",
        "donation_id": "DON-1",
        "created_from": "direct_subscription",
        "original_amount": "10.00",
        "original_interval": "1 month",
    },
    "direct, no Donation": {
        "payment_id": "tr_1",
        "donation_id": None,
        "created_from": "direct_subscription",
        "original_amount": "10.00",
        "original_interval": "1 month",
    },
    "agreement": {
        "donation_id": "DON-1",
        "donor_id": "DONOR-1",
        "purpose": "General",
        "created_from": "donation_agreement",
        "payment_id": "tr_1",
    },
    "older version": {"subscription_type": "recurring_donation", "donor_id": None},
    "only the Donation": {"donation_id": "DON-1"},
    "only the Donor": {"donor_id": "DONOR-1"},
    "owned by a Donor": {"reference_doctype": "Donor", "reference_docname": "DONOR-1"},
}


def _problem_4861(status, detail):
    return status, {"status": status, "title": "Problem", "detail": detail}


class _Queue4861:
    """Stands in for the RQ queue behind the real ``frappe.enqueue``."""

    count = 0

    def __init__(self):
        self.jobs = []

    def enqueue_call(self, _function, kwargs, **_options):
        if kwargs["method"] == JOB_4861:
            self.jobs.append(kwargs["kwargs"])


class TestTerminationStopsMollieSubscription4861(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.expectErrorLog("Mollie Client")  # MollieClient logs every refused call
        token = frappe.generate_hash(length=8)
        self.customer = f"cst_{token}"
        self.sub = f"sub_{token}"
        self.mollie = _Mollie4861({self.customer: {self.sub: "active"}})
        self.queue = _Queue4861()
        self.alerts = []
        client = Client(retry=0)
        client.set_api_key("test_" + "x" * 30)
        for patcher in (
            # Mock justified: Mollie, the job queue and the mail are external; none may be reached here.
            patch.object(HTTPAdapter, "send", lambda adapter, request, **kw: self.mollie.send(adapter, request)),
            patch.object(MollieSettings, "get_mollie_client", lambda _self: client),
            patch.object(MollieSettings, "get_active_api_key", lambda _self: self.api_key),
            patch("frappe.utils.background_jobs.get_queue", lambda *_a, **_kw: self.queue),
            patch.object(job, "notify_administrators", lambda **kw: self.alerts.append(kw)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.api_key = "test_" + "x" * 30

    # ---- helpers ---------------------------------------------------------------------------

    def _payer(self, **values):
        member = self.create_test_member(first_name="Leaver", last_name=frappe.generate_hash(length=6))
        frappe.db.set_value(
            "Member",
            member.name,
            {
                "payment_method": "Mollie",
                "mollie_customer_id": self.customer,
                "mollie_subscription_id": self.sub,
                "subscription_status": "active",
                "subscription_cancelled_date": None,
                **values,
            },
        )
        return member.name

    def _create_approved_request_4861(self, member, insert=lambda doc: frappe.get_doc(doc).insert(), **values):
        request = insert(
            {
                "doctype": REQUEST,
                "member": member,
                "termination_type": "Administrative",
                "termination_reason": "Test 4861",
                "termination_date": today(),
                "status": "Pending",
                **values,
            }
        )
        request = frappe.get_doc(REQUEST, request.name)
        self.track_doc(REQUEST, request.name)
        request.approve_request("approved", "ok")
        request.reload()
        frappe.db.commit()  # so that a rollback in a test undoes the termination, not the fixtures
        return request

    def _create_termination_4861(self, member=None):
        """Execute and commit a termination, through the call that the form makes.

        The commit is what is tested: only then may the job be queued. The rows are tracked."""
        request = self._create_approved_request_4861(member or self._payer())
        request.execute_termination()
        self.jobs_before_commit = list(self.queue.jobs)
        frappe.db.commit()
        self.assertEqual(frappe.db.get_value(REQUEST, request.name, "status"), "Executed")
        return request.name

    def _cleanup_alert_events_4861(self, request):
        """These are stored outside the test's transaction, so no rollback removes them."""
        frappe.db.delete("Staff Alert Event", {"reference_name": request})
        frappe.db.commit()

    def _run_queued(self):
        jobs, self.queue.jobs = self.queue.jobs, []
        for kwargs in jobs:
            job.cancel_noted_subscription(**kwargs)
        return len(jobs)

    def _state(self, request):
        return frappe.db.get_value(REQUEST, request, "mollie_cancellation_status")

    def _notes(self, request):
        return frappe.get_all(
            "Termination Audit Entry",
            filters={"parent": request, "action": ["like", "Mollie Subscription%"]},
            pluck="details",
            order_by="idx asc",
        )

    def _member_row_4861(self, name):
        return frappe.db.get_value(
            "Member",
            name,
            ["status", "mollie_subscription_id", "subscription_status", "subscription_cancelled_date"],
            as_dict=True,
        )

    # ---- the termination itself --------------------------------------------------------------

    def test_a_termination_stops_the_subscription_4861(self):
        member = self._payer()
        request = self._create_termination_4861(member)

        self.assertEqual(self.mollie.calls, [], "Mollie must not be called by the termination itself")
        self.assertEqual(self._run_queued(), 1)

        self.assertEqual(self.mollie.customers[self.customer][self.sub], "canceled")
        self.assertEqual(self._state(request), "Cancelled")
        row = self._member_row_4861(member)
        self.assertEqual((row.status, row.subscription_status), ("Quit", "canceled"))
        self.assertEqual(str(row.subscription_cancelled_date), today())
        self.assertIn("mandate was not revoked", self._notes(request)[0])
        self.assertEqual(self.alerts, [])

    def test_the_job_is_queued_only_after_the_commit_4861(self):
        request = self._create_termination_4861()
        self.assertEqual(self.jobs_before_commit, [])
        self.assertEqual(self.queue.jobs, [{"request_name": request}])

    def test_a_rolled_back_termination_queues_and_notes_nothing_4861(self):
        request = self._create_approved_request_4861(self._payer())
        request.execute_termination()
        frappe.db.rollback()
        frappe.db.after_commit.run()  # what a later commit would still do
        self.assertEqual(self.queue.jobs, [])
        self.assertFalse(self._state(request.name))
        # even if a job got out, for example after a rollback to an outer savepoint
        job.cancel_noted_subscription(request.name)
        self.assertEqual(self.mollie.calls, [])

    def test_no_queue_does_not_harm_the_termination_and_the_daily_job_repairs_it_4861(self):
        with patch("frappe.utils.background_jobs.get_queue", side_effect=ConnectionError("no redis")):
            request = self._create_termination_4861()
        self.assertEqual(self._state(request), "Pending")
        job.retry_open_cancellations()
        self.assertIn({"request_name": request}, self.queue.jobs)

    def test_the_ids_are_stored_for_an_administrator_who_cannot_change_them_4861(self):
        """They decide what is cancelled at Mollie. Their permlevel makes a save put them back."""
        request = self._create_approved_request_4861(self._payer())
        with self.as_role("Verenigingen Administrator"):
            doc = frappe.get_doc(REQUEST, request.name)
            doc.execute_termination()
            doc.reload()
            doc.update({"mollie_subscription_id": "sub_other", "mollie_customer_id": "cst_other"})
            doc.approver_notes = "control: this save is stored"
            doc.save()
        fields = ["mollie_subscription_id", "mollie_customer_id", "approver_notes"]
        stored = frappe.db.get_value(REQUEST, request.name, fields)
        self.assertEqual(stored, (self.sub, self.customer, "control: this save is stored"))

    def test_nothing_happens_without_a_subscription_4861(self):
        request = self._create_termination_4861(self._payer(mollie_subscription_id=None, subscription_status=None))
        self.assertEqual(self.queue.jobs, [])
        self.assertFalse(self._state(request))
        with self.assertNoErrorLog():
            job.cancel_noted_subscription(request)
        self.assertEqual(self.mollie.calls, [])

    def test_nothing_happens_without_mollie_settings_4861(self):
        request = self._create_termination_4861()
        self.api_key = None
        with self.assertNoErrorLog():
            self._run_queued()
            job.retry_open_cancellations()
        self.assertEqual((self.mollie.calls, self.alerts, self.queue.jobs), ([], [], []))
        self.assertEqual(self._state(request), "Pending")

    def test_a_local_status_of_canceled_is_not_believed_4861(self):
        """The MijnRood sync writes it for every member who left, without asking Mollie."""
        self._create_termination_4861(self._payer(subscription_status="canceled"))
        self._run_queued()
        self.assertEqual(self.mollie.deleted(), [self.sub])

    # ---- failure and retry -----------------------------------------------------------------------

    def test_a_failure_is_noted_and_alerted_and_the_daily_job_finishes_it_4861(self):
        member = self._payer()
        request = self._create_termination_4861(member)
        self.mollie.faults["GET", self.customer] = _problem_4861(503, "Service is down")
        self._run_queued()

        self.assertEqual(self._state(request), "Pending")
        self.assertIn("Service is down", self._notes(request)[0])
        self.assertEqual(len(self.alerts), 1)
        self.assertIn(self.sub, self.alerts[0]["message"])
        self.assertEqual(self._member_row_4861(member).subscription_status, "active")

        self.mollie.faults.clear()
        job.retry_open_cancellations()
        self.assertIn({"request_name": request}, self.queue.jobs)
        self._run_queued()
        self.assertEqual(self._state(request), "Cancelled")

    def test_alerts_stop_while_the_attempts_go_on_4861(self):
        request = self._create_termination_4861()
        self.mollie.faults["GET", self.customer] = _problem_4861(503, "Service is down")
        alerted = []
        for attempt in range(1, 41):
            before = len(self.alerts)
            job.cancel_noted_subscription(request)
            if len(self.alerts) > before:
                alerted.append(attempt)
        self.assertEqual(alerted, [1, 7, 30])
        self.assertEqual(len(self._notes(request)), 3)
        self.assertIn("last message", self.alerts[-1]["message"])
        self.assertEqual(frappe.db.get_value(REQUEST, request, "mollie_cancellation_attempts"), 40)

    def test_the_real_alert_is_recorded_as_work_for_staff_4861(self):
        """Every other test replaces notify_administrators; this one proves that the real call works."""
        request = self._create_termination_4861()
        self.mollie.faults["GET", self.customer] = _problem_4861(503, "Service is down")
        self.addCleanup(self._cleanup_alert_events_4861, request)
        with patch.object(job, "notify_administrators", notify_administrators):
            self._run_queued()
        event = frappe.db.get_value(
            "Staff Alert Event",
            {"reference_doctype": REQUEST, "reference_name": request},
            ["notification_key", "action_status", "outcome"],
            as_dict=True,
        )
        self.assertEqual(event.notification_key, "termination_subscription_not_cancelled")
        self.assertEqual(event.action_status, "Open")
        self.assertNotIn("not seeded", event.outcome)

    def test_a_later_success_closes_the_alert_after_the_commit_4861(self):
        request = self._create_termination_4861()
        self.addCleanup(self._cleanup_alert_events_4861, request)
        self.mollie.faults["GET", self.customer] = _problem_4861(503, "Service is down")
        with patch.object(job, "notify_administrators", notify_administrators):
            self._run_queued()
        event = {"reference_doctype": REQUEST, "reference_name": request}
        self.mollie.faults.clear()
        job.cancel_noted_subscription(request)
        self.assertEqual(frappe.db.get_value("Staff Alert Event", event, "action_status"), "Open")
        frappe.db.after_commit.run()
        status, done_at = frappe.db.get_value("Staff Alert Event", event, ["action_status", "action_done_at"])
        self.assertEqual(status, "Done")
        self.assertTrue(done_at)

    def test_closing_leaves_an_alert_that_staff_judged_4861(self):
        request = self._create_termination_4861()
        self.addCleanup(self._cleanup_alert_events_4861, request)
        self.mollie.faults["GET", self.customer] = _problem_4861(503, "Service is down")
        with patch.object(job, "notify_administrators", notify_administrators):
            self._run_queued()
        event = {"reference_doctype": REQUEST, "reference_name": request}
        frappe.db.set_value("Staff Alert Event", event, "action_status", "Not needed")
        self.mollie.faults.clear()
        job.cancel_noted_subscription(request)
        frappe.db.after_commit.run()
        self.assertEqual(frappe.db.get_value("Staff Alert Event", event, "action_status"), "Not needed")

    def test_a_lock_error_in_the_alert_keeps_its_type_4861(self):
        request = self._create_termination_4861()
        self.mollie.faults["GET", self.customer] = _problem_4861(503, "Service is down")
        for error in (frappe.QueryDeadlockError("1213"), frappe.QueryTimeoutError("1205")):
            with self.subTest(type(error).__name__):
                with patch.object(job, "notify_administrators", side_effect=error):
                    with self.assertRaises(type(error)):
                        job.cancel_noted_subscription(request)
                frappe.db.rollback()  # as the queue does; the next run is the first attempt again

    def test_only_a_termination_that_was_carried_out_counts_4861(self):
        request = self._create_termination_4861()
        self.queue.jobs = []
        frappe.db.set_value(REQUEST, request, "status", "Approved")
        job.retry_open_cancellations()
        self.assertNotIn({"request_name": request}, self.queue.jobs)
        job.cancel_noted_subscription(request)
        self.assertEqual(self.mollie.calls, [])

    def test_a_form_opened_before_the_job_cannot_be_saved_over_it_4861(self):
        request = self._create_termination_4861()
        frappe.db.set_value(REQUEST, request, "modified", add_days(now_datetime(), -1), update_modified=False)
        stale = frappe.get_doc(REQUEST, request)
        self._run_queued()
        with self.assertRaises(frappe.TimestampMismatchError):
            stale.save()

    def test_the_request_is_locked_before_it_is_changed_4861(self):
        """Two runs at once: without the lock both would write a note and count an attempt."""
        request = self._create_termination_4861()
        with driver_fault(
            1205, frames={"_lock_open_request"}, predicate=lambda text, _args: "for update" in text.lower()
        ) as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                job.cancel_noted_subscription(request)
        self.assertTrue(fired)

    def test_an_alert_that_fails_does_not_lose_the_attempt_4861(self):
        self.expectErrorLog("Mollie subscription alert not sent")
        request = self._create_termination_4861()
        self.mollie.faults["GET", self.customer] = _problem_4861(503, "Service is down")
        with patch.object(job, "notify_administrators", side_effect=ValueError("no mail")):
            self._run_queued()
        self.assertEqual(frappe.db.get_value(REQUEST, request, "mollie_cancellation_attempts"), 1)

    def test_terminations_from_before_this_change_are_left_alone_4861(self):
        request = self._create_termination_4861()
        self.queue.jobs = []
        frappe.db.set_value(
            REQUEST, request, {"mollie_cancellation_status": None, "mollie_subscription_id": None}
        )
        job.retry_open_cancellations()
        job.cancel_noted_subscription(request)
        self.assertNotIn({"request_name": request}, self.queue.jobs)
        self.assertEqual(self.mollie.calls, [])

    # ---- what counts as done ---------------------------------------------------------------------

    def test_ended_at_mollie_counts_as_done_4861(self):
        gone = _problem_4861(410, "The customer is no longer available")
        for case in ("canceled", "completed", "customer deleted"):
            with self.subTest(case):
                self.mollie = _Mollie4861({self.customer: {self.sub: case}})
                if case == "customer deleted":
                    self.mollie.faults["GET", self.customer] = gone
                member = self._payer()
                request = self._create_termination_4861(member)
                self._run_queued()
                self.assertEqual(self._state(request), "Cancelled")
                self.assertEqual(self._member_row_4861(member).subscription_status, "canceled")
                self.assertEqual(self.mollie.deleted(), [])
        self.assertEqual(self.alerts, [])

    def test_a_subscription_that_is_not_under_the_customer_is_not_done_4861(self):
        """The import can give a member a new customer id and keep the subscription id of the old one."""
        other = f"cst_new{frappe.generate_hash(length=5)}"
        deleted = f"cst_gone{frappe.generate_hash(length=5)}"
        for customer_ids in (other, f"{deleted}, {other}"):
            with self.subTest(customer_ids):
                self.mollie = _Mollie4861({self.customer: {self.sub: "active"}, other: {}})
                self.mollie.faults["GET", deleted] = _problem_4861(410, "The customer is no longer available")
                self.alerts.clear()
                member = self._payer(mollie_customer_id=customer_ids)
                request = self._create_termination_4861(member)
                self._run_queued()

                self.assertEqual(self._state(request), "Not Cancelled")
                self.assertEqual(len(self.alerts), 1)
                self.assertIn(self.sub, self.alerts[0]["message"])
                self.assertIn(other, self.alerts[0]["message"])
                row = self._member_row_4861(member)
                self.assertEqual((row.subscription_status, row.subscription_cancelled_date), ("active", None))

    def test_blanks_around_the_ids_do_not_matter_4861(self):
        member = self._payer(mollie_subscription_id=f" {self.sub} ", mollie_customer_id=f"{self.customer} ")
        request = self._create_termination_4861(member)
        self._run_queued()
        self.assertEqual(self.mollie.deleted(), [self.sub])
        self.assertEqual(self._state(request), "Cancelled")
        self.assertEqual(self._member_row_4861(member).subscription_status, "canceled")

    def test_a_status_that_can_collect_again_is_cancelled_4861(self):
        for status in ("suspended", "pending"):
            with self.subTest(status):
                self.mollie = _Mollie4861({self.customer: {self.sub: status}})
                self._create_termination_4861()
                self._run_queued()
                self.assertEqual(self.mollie.deleted(), [self.sub])

    def test_no_customer_id_does_not_count_as_done_4861(self):
        member = self._payer(mollie_customer_id=None)
        request = self._create_termination_4861(member)
        self._run_queued()
        self.assertEqual(self._state(request), "Pending")
        self.assertIn("no Mollie customer id", self.alerts[0]["message"])
        self.assertEqual(self._member_row_4861(member).subscription_status, "active")

    def test_an_unknown_customer_does_not_count_as_done_4861(self):
        """With the API key of another account every customer is unknown: that proves nothing."""
        request = self._create_termination_4861()
        self.mollie.customers = {}
        self._run_queued()
        self.assertEqual(self._state(request), "Pending")
        self.assertEqual(len(self.alerts), 1)

    def test_a_lost_answer_is_checked_4861(self):
        def cancelled_but_no_answer():
            self.mollie.customers[self.customer][self.sub] = "canceled"
            return requests.exceptions.ConnectionError("connection lost")

        request = self._create_termination_4861()
        self.mollie.faults["DELETE", self.sub] = cancelled_but_no_answer
        self._run_queued()
        self.assertEqual(self._state(request), "Cancelled")

    def test_gone_after_our_own_cancellation_is_done_4861(self):
        """It was under this customer a moment ago, so it cannot be going on under another one."""

        def gone_but_no_answer():
            del self.mollie.customers[self.customer][self.sub]
            return requests.exceptions.ConnectionError("connection lost")

        request = self._create_termination_4861()
        self.mollie.faults["DELETE", self.sub] = gone_but_no_answer
        self._run_queued()
        self.assertEqual(self._state(request), "Cancelled")
        self.assertEqual(self.alerts, [])

    def test_a_refused_cancellation_stays_open_4861(self):
        request = self._create_termination_4861()
        self.mollie.faults["DELETE", self.sub] = _problem_4861(404, "Not found")
        self._run_queued()
        self.assertEqual(self._state(request), "Pending")
        self.assertIn("Not found", self._notes(request)[0])

    def test_the_subscription_is_found_under_any_listed_customer_4861(self):
        other = f"cst_other{frappe.generate_hash(length=5)}"
        self.mollie.customers[other] = {}
        request = self._create_termination_4861(self._payer(mollie_customer_id=f"{other}, {self.customer}"))
        self._run_queued()
        self.assertEqual(self.mollie.deleted(), [self.sub])
        self.assertEqual(self._state(request), "Cancelled")

    def test_a_failing_customer_is_not_hidden_by_one_without_the_subscription_4861(self):
        other = f"cst_other{frappe.generate_hash(length=5)}"
        self.mollie.customers[other] = {}
        self.mollie.faults["GET", self.customer] = _problem_4861(503, "Service is down")
        request = self._create_termination_4861(self._payer(mollie_customer_id=f"{self.customer}, {other}"))
        self._run_queued()
        self.assertEqual(self._state(request), "Pending")

    def test_the_date_of_an_earlier_cancellation_is_kept_4861(self):
        earlier = add_days(today(), -20)
        member = self._payer(subscription_status="canceled", subscription_cancelled_date=earlier)
        self.mollie.customers[self.customer][self.sub] = "canceled"
        self._create_termination_4861(member)
        self._run_queued()
        self.assertEqual(str(self._member_row_4861(member).subscription_cancelled_date), earlier)

    # ---- only the dues subscription of the member who left -----------------------------------------

    def test_a_member_who_rejoined_keeps_the_new_subscription_4861(self):
        member = self._payer()
        request = self._create_termination_4861(member)
        self.mollie.customers[self.customer]["sub_new"] = "active"
        self.mollie.metadata[self.sub] = {"subscription_type": "membership_dues", "member_id": member}
        frappe.db.set_value("Member", member, {"status": "Active", "mollie_subscription_id": "sub_new"})
        self._run_queued()

        self.assertEqual(self.mollie.customers[self.customer], {self.sub: "canceled", "sub_new": "active"})
        self.assertEqual(self._member_row_4861(member).subscription_status, "active")
        self.assertIsNone(self._member_row_4861(member).subscription_cancelled_date)
        self.assertEqual(self._state(request), "Cancelled")

    def test_a_subscription_in_use_is_left_for_staff_4861(self):
        def rejoined_with_the_same(member):
            frappe.db.set_value("Member", member, "status", "Active")

        def shared_with_another_member(_member):
            self._payer()

        def of_a_donation(_member):
            donation = self.create_test_donation()
            frappe.db.set_value("Donation", donation.name, "mollie_subscription_id", self.sub)

        def of_a_donor(_member):
            frappe.db.set_value("Donor", self.create_test_donor().name, "mollie_subscription_id", self.sub)

        for arrange in (
            rejoined_with_the_same,
            shared_with_another_member,
            of_a_donation,
            of_a_donor,
        ):
            with self.subTest(arrange.__name__):
                self.sub = f"sub_{frappe.generate_hash(length=8)}"
                self.mollie = _Mollie4861({self.customer: {self.sub: "active"}})
                self.alerts.clear()
                member = self._payer()
                request = self._create_termination_4861(member)
                arrange(member)
                self._run_queued()
                self.assertEqual(self.mollie.deleted(), [])
                self.assertEqual(self._state(request), "Not Cancelled")
                self.assertEqual(len(self.alerts), 1)
                self.queue.jobs = []
                job.retry_open_cancellations()
                self.assertNotIn({"request_name": request}, self.queue.jobs)

    def test_a_subscription_of_something_else_according_to_mollie_is_left_4861(self):
        """Only the metadata at Mollie shows it: the records in the app look like normal dues."""
        cases = dict(DONATION_METADATA_4861)
        cases["another member"] = _dues_metadata_4861("Assoc-Member-other")
        for case, metadata in cases.items():
            with self.subTest(case):
                self.mollie = _Mollie4861({self.customer: {self.sub: "active"}})
                self.mollie.metadata[self.sub] = metadata
                self.alerts.clear()
                member = self._payer()
                request = self._create_termination_4861(member)
                self._run_queued()
                self.assertEqual(self.mollie.deleted(), [])
                self.assertEqual(self._state(request), "Not Cancelled")
                self.assertEqual(len(self.alerts), 1)
                self.assertEqual(self._member_row_4861(member).subscription_status, "active")
                frappe.db.set_value("Member", member, "mollie_subscription_id", None)

    def test_dues_and_unmarked_subscriptions_are_cancelled_4861(self):
        """An imported or old subscription has no mark; then the member record decides."""
        for case in ("dues", "amended dues", "made on the debug page", "text", "none"):
            with self.subTest(case):
                self.mollie = _Mollie4861({self.customer: {self.sub: "active"}})
                member = self._payer()
                self.mollie.metadata[self.sub] = {
                    "dues": _dues_metadata_4861(member),
                    "amended dues": _dues_metadata_4861(
                        member, amendment_id="AMEND-1", previous_subscription_id="sub_old"
                    ),
                    "made on the debug page": {"created_via": "debug_page", "created_by": "a@example.com"},
                    "text": "old system",
                    "none": None,
                }[case]
                request = self._create_termination_4861(member)
                self._run_queued()
                self.assertEqual(self.mollie.deleted(), [self.sub])
                self.assertEqual(self._state(request), "Cancelled")

    def test_everybody_who_left_may_have_the_same_subscription_4861(self):
        """A person who left does not use a subscription any more, whatever the reason."""
        for status in ("Quit", "Banned", "Deceased"):
            with self.subTest(status):
                self.mollie = _Mollie4861({self.customer: {self.sub: "active"}})
                other = self._payer()
                frappe.db.set_value("Member", other, "status", status)
                self._create_termination_4861()
                self._run_queued()
                self.assertEqual(self.mollie.deleted(), [self.sub])

    def test_a_replacement_of_somebody_who_left_is_reported_4861(self):
        """An amendment can replace the subscription between the termination and the job."""
        member = self._payer()
        request = self._create_termination_4861(member)
        self.mollie.customers[self.customer] = {self.sub: "canceled", "sub_replacement": "active"}
        frappe.db.set_value("Member", member, "mollie_subscription_id", "sub_replacement")
        self._run_queued()

        self.assertEqual(self.mollie.deleted(), [])
        self.assertEqual(self._state(request), "Not Cancelled")
        self.assertIn("sub_replacement", self._notes(request)[0])
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("sub_replacement", self.alerts[0]["message"])
        self.assertEqual(self._member_row_4861(member).subscription_status, "active")

    def test_a_replacement_is_named_when_the_noted_one_is_not_found_4861(self):
        member = self._payer()
        request = self._create_termination_4861(member)
        self.mollie.customers[self.customer] = {"sub_replacement": "active"}
        frappe.db.set_value("Member", member, "mollie_subscription_id", "sub_replacement")
        self._run_queued()

        self.assertEqual(self.mollie.deleted(), [])
        self.assertEqual(self._state(request), "Not Cancelled")
        self.assertEqual(len(self.alerts), 1)
        self.assertIn(self.sub, self.alerts[0]["message"])
        self.assertIn("sub_replacement", self.alerts[0]["message"])

    def test_a_replacement_that_a_later_termination_noted_is_not_reported_4861(self):
        member = self._payer()
        request = self._create_termination_4861(member)
        frappe.db.set_value("Member", member, {"status": "Active", "mollie_subscription_id": "sub_second"})
        self.mollie.customers[self.customer]["sub_second"] = "active"
        self._create_termination_4861(member)
        self._run_queued()
        self.assertEqual(self._state(request), "Cancelled")
        self.assertEqual(self.alerts, [])
        self.assertEqual(self.mollie.deleted(), [self.sub, "sub_second"])

    def test_a_donation_subscription_stays_and_is_named_4861(self):
        member = self._payer()
        donor = self.create_test_donor()
        frappe.db.set_value("Donor", donor.name, "member", member)
        by_donor, by_customer, stranger = (self.create_test_donation(donor=donor.name) for _ in range(3))
        self.mollie.customers["cst_donor"] = {"sub_donor": "active"}
        self.mollie.customers[self.customer]["sub_same"] = "active"
        running = {"status": "Recurring", "recurring_cancelled_date": None}
        frappe.db.set_value(
            "Donation",
            by_donor.name,
            {**running, "mollie_customer_id": "cst_donor", "mollie_subscription_id": "sub_donor"},
        )
        other_donors = [self.create_test_donor().name for _ in range(2)]
        frappe.db.set_value(
            "Donation",
            by_customer.name,
            {
                **running,
                "donor": other_donors[0],
                "mollie_customer_id": self.customer,
                "mollie_subscription_id": "sub_same",
            },
        )
        frappe.db.set_value(
            "Donation",
            stranger.name,
            {
                **running,
                "donor": other_donors[1],
                "mollie_customer_id": "cst_stranger",
                "mollie_subscription_id": "sub_stranger",
            },
        )
        request = self._create_termination_4861(member)
        self._run_queued()

        self.assertEqual(self.mollie.deleted(), [self.sub])
        note = self._notes(request)[0]
        self.assertIn(by_donor.name, note)
        self.assertIn(by_customer.name, note)
        self.assertNotIn(stranger.name, note)

    # ---- running twice, locks and timeouts ---------------------------------------------------------

    def test_running_twice_changes_nothing_more_4861(self):
        request = self._create_termination_4861()
        self._run_queued()
        calls = list(self.mollie.calls)
        job.cancel_noted_subscription(request)
        self.assertEqual(self.mollie.calls, calls)
        self.assertEqual(len(self._notes(request)), 1)

    def test_a_second_run_that_fails_late_does_not_undo_the_first_4861(self):
        """Both read Pending; the other run finishes while this one waits for Mollie."""
        request = self._create_termination_4861()

        def finished_elsewhere():
            frappe.db.set_value(REQUEST, request, "mollie_cancellation_status", "Cancelled")
            return _problem_4861(503, "Service is down")

        self.mollie.faults["GET", self.customer] = finished_elsewhere
        self._run_queued()
        self.assertEqual(self._state(request), "Cancelled")
        self.assertEqual((self._notes(request), self.alerts), ([], []))

    def test_a_job_timeout_keeps_its_type_4861(self):
        for call in (("GET", self.customer), ("DELETE", self.sub)):
            with self.subTest(call):
                request = self._create_termination_4861()
                self.mollie.faults = {call: JobTimeoutException("too long")}
                with self.assertRaises(JobTimeoutException):
                    job.cancel_noted_subscription(request)
                self.assertEqual((self._state(request), self.alerts), ("Pending", []))
                self.mollie.faults = {}

    def test_a_lock_error_keeps_its_type_and_the_next_run_finishes_4861(self):
        member = self._payer()
        request = self._create_termination_4861(member)
        with driver_fault(1205, frames={"_update_member"}, match="tabMember") as fired:
            with self.assertRaises(frappe.QueryTimeoutError):
                job.cancel_noted_subscription(request)
        self.assertTrue(fired)
        frappe.db.rollback()
        self.assertEqual(self._state(request), "Pending")

        job.cancel_noted_subscription(request)
        self.assertEqual(self._state(request), "Cancelled")
        self.assertEqual(self.mollie.deleted(), [self.sub])
        self.assertEqual(self._member_row_4861(member).subscription_status, "canceled")

    # ---- the dialog ------------------------------------------------------------------------------------

    def test_an_unticked_box_keeps_the_mandate_4861(self):
        """As the dialog sends it: frappe.client.insert, then approval and execution."""
        for ticked, status in ((0, "Active"), (1, "Cancelled")):
            with self.subTest(ticked=ticked):
                member = self._payer()
                mandate = self.create_test_sepa_mandate(member_name=member)
                self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), "Active")
                request = self._create_approved_request_4861(
                    member, cancel_sepa_mandates=ticked, insert=client_insert
                )
                request.execute_termination()
                self.assertEqual(frappe.db.get_value("SEPA Mandate", mandate.name, "status"), status)

    # ---- wiring --------------------------------------------------------------------------------------

    def test_the_daily_job_is_scheduled_and_the_preview_shows_the_subscription_4861(self):
        self.assertIn(f"{job.__name__}.retry_open_cancellations", frappe.get_hooks("scheduler_events")["daily"])
        from verenigingen.services.termination.termination_utils import validate_termination_readiness

        impact = validate_termination_readiness(self._payer())["impact"]
        self.assertEqual(impact["mollie_subscriptions"], 1)
        impact = validate_termination_readiness(self._payer(mollie_subscription_id=None))["impact"]
        self.assertEqual(impact["mollie_subscriptions"], 0)
