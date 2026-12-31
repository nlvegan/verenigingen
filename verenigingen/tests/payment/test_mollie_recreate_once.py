"""Recreating a subscription makes at most one, and says truthfully whether it did.

Mollie is imitated below ``requests``, so the real Mollie library and the real client do the calls and every create
that would reach Mollie is counted. The users are made through the real Role Profiles.
"""

import base64
import json
from urllib.parse import urlsplit
from unittest.mock import patch

import frappe
import requests
from frappe.utils import add_days, today
from mollie.api.client import Client
from requests.adapters import HTTPAdapter

from verenigingen.services.mollie_debug_service import MollieDebugService
from verenigingen.templates.pages import mollie_payments_debug as debug_page
from verenigingen.templates.pages import mollie_subscription_recreation as recreation
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.mollie.core.client import MollieClient

PROFILES = ("Verenigingen Treasurer", "Verenigingen Staff", "Verenigingen Administrator")


class _Mollie:
    """Customers with their subscriptions; ``posts`` records every create that arrived."""

    def __init__(self):
        self.subscriptions = {}
        self.posts = []
        self.deletes = 0
        self.lose_cancel_answers = 0
        self.refuse_creates = False
        self.lose_the_answer = False
        self.unknown_detail = "No subscription exists with that token"

    def customer(self):
        customer_id = f"cst_{frappe.generate_hash(length=10)}"
        old = f"sub_{frappe.generate_hash(length=10)}"
        self.subscriptions[customer_id] = {old: "active"}
        return customer_id, old

    def running(self, customer_id):
        return [name for name, status in self.subscriptions[customer_id].items() if status == "active"]

    def send(self, adapter, request, **kwargs):
        parts = urlsplit(request.url).path.split("/v2/")[1].split("/")
        status, body = self._answer(request.method, parts)
        if request.method == "POST" and self.lose_the_answer:
            raise requests.exceptions.ReadTimeout("the answer got lost")
        if request.method == "DELETE":
            self.deletes += 1
            if self.deletes <= self.lose_cancel_answers:
                raise requests.exceptions.ReadTimeout("the answer got lost")
        response = requests.Response()
        response.status_code = status
        response.url = request.url
        response.request = request
        response.headers["Content-Type"] = "application/hal+json"
        response._content = json.dumps(body).encode()
        return response

    def _answer(self, method, parts):
        customer_id = parts[1]
        if len(parts) == 2:
            return 200, {"resource": "customer", "id": customer_id}
        if parts[2] == "mandates":
            if method != "POST":
                return 200, {"resource": "mandate", "id": parts[3], "status": "valid", "method": "directdebit"}
            self.posts.append(("mandate", customer_id))
            return 201, {"resource": "mandate", "id": "mdt_new", "status": "valid", "method": "directdebit"}
        subscriptions = self.subscriptions[customer_id]
        if method == "POST":
            self.posts.append(("subscription", customer_id))
            if self.refuse_creates:
                return 422, {"status": 422, "title": "Problem", "detail": "The start date is in the past"}
            name = f"sub_new{len(self.posts)}"
            subscriptions[name] = "active"
            return 201, self._subscription(customer_id, name)
        name = parts[3]
        if name not in subscriptions:
            return 404, {"status": 404, "title": "Not Found", "detail": self.unknown_detail}
        if method == "DELETE":
            if subscriptions[name] != "active":
                return 422, {"status": 422, "title": "Problem", "detail": "The subscription has been cancelled"}
            subscriptions[name] = "canceled"
        return 200, self._subscription(customer_id, name)

    def _subscription(self, customer_id, name):
        return {
            "resource": "subscription",
            "id": name,
            "status": self.subscriptions[customer_id][name],
            "amount": {"value": "9.00", "currency": "EUR"},
            "interval": "1 month",
            "description": "Dues",
            "mandateId": "mdt_1",
            "nextPaymentDate": "2020-01-01",
            "_links": {"customer": {"href": f"https://api.mollie.com/v2/customers/{customer_id}"}},
            "createdAt": "2026-01-01T00:00:00+00:00",
            "metadata": {},
        }


class TestMollieRecreateOnce(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.mollie = _Mollie()
        client = MollieClient(api_key="test_recreate")
        client._mollie_client = Client(retry=0)
        client._mollie_client.set_api_key("test_recreate")
        for stub in (
            # Mock justified: Mollie is an external service and must never be reached from a test
            patch.object(
                HTTPAdapter, "send", lambda adapter, request, **kw: self.mollie.send(adapter, request, **kw)
            ),
            patch("verenigingen.services.mollie_debug_service.MollieClient", return_value=client),
        ):
            stub.start()
            self.addCleanup(stub.stop)

    def _user_once(self, profile):
        email = f"once-{frappe.generate_hash(length=8)}0@example.com"
        frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Once",
                "send_welcome_email": 0,
                "role_profiles": [{"role_profile": profile}],
            }
        ).insert()
        frappe.clear_cache(user=email)
        return email

    def _row(self, customer_id, subscription_id):
        return {
            "customer_id": customer_id,
            "subscription_id": subscription_id,
            "planned_amount": 9,
            "planned_next_invoice_date": add_days(today(), 30),
            "current_interval": "1 month",
            "current_mandate_id": "mdt_1",
            "mandate_valid": True,
            "planned_description": "Dues",
        }

    def _recreate(self, user, *rows):
        """The result rows of one run of the page's action."""
        payload = base64.b64encode(json.dumps(list(rows)).encode()).decode()
        with self.as_user(user):
            frappe.clear_messages()
            results = recreation.recreate_subscriptions(payload)["results"]
            messages = str(frappe.local.message_log)
        self.assertNotIn("Insufficient permissions", messages)
        return results

    def test_one_run_creates_one_and_says_so(self):
        for profile in PROFILES:
            with self.subTest(profile=profile):
                customer_id, old = self.mollie.customer()
                self.mollie.posts.clear()
                (row,) = self._recreate(self._user_once(profile), self._row(customer_id, old))
                self.assertEqual(self.mollie.posts, [("subscription", customer_id)])
                self.assertEqual(row["status"], "success", row)
                self.assertEqual(self.mollie.running(customer_id), [row["new_subscription_id"]])

    def test_the_same_file_again_creates_nothing(self):
        for profile in PROFILES:
            with self.subTest(profile=profile):
                customer_id, old = self.mollie.customer()
                user = self._user_once(profile)
                self._recreate(user, self._row(customer_id, old))
                self.mollie.posts.clear()
                (row,) = self._recreate(user, self._row(customer_id, old))
                self.assertEqual(self.mollie.posts, [])
                self.assertEqual(row["status"], "error", row)

    def test_a_row_that_is_in_the_file_twice_creates_one(self):
        customer_id, old = self.mollie.customer()
        user = self._user_once("Verenigingen Treasurer")
        first, second = self._recreate(user, self._row(customer_id, old), self._row(customer_id, old))
        self.assertEqual(self.mollie.posts, [("subscription", customer_id)])
        self.assertEqual((first["status"], second["status"]), ("success", "error"))

    def test_a_subscription_cancelled_in_between_is_not_replaced(self):
        customer_id, old = self.mollie.customer()
        self.mollie.subscriptions[customer_id][old] = "canceled"
        (row,) = self._recreate(self._user_once("Verenigingen Treasurer"), self._row(customer_id, old))
        self.assertEqual(self.mollie.posts, [])
        self.assertEqual(row["status"], "error", row)

    def test_an_id_mollie_does_not_have_creates_nothing(self):
        # the second wording is one the cancel takes for "already cancelled"
        for detail in ("No subscription exists with that token", "Subscription not found"):
            with self.subTest(detail=detail):
                self.mollie.unknown_detail = detail
                customer_id, old = self.mollie.customer()
                user = self._user_once("Verenigingen Treasurer")
                (row,) = self._recreate(user, self._row(customer_id, "sub_mistyped"))
                self.assertEqual(self.mollie.posts, [])
                self.assertEqual(row["status"], "error", row)
                self.assertEqual(self.mollie.running(customer_id), [old])

    def test_a_create_without_an_answer_is_not_repeated(self):
        customer_id, old = self.mollie.customer()
        self.mollie.lose_the_answer = True
        (row,) = self._recreate(self._user_once("Verenigingen Treasurer"), self._row(customer_id, old))
        self.assertEqual(self.mollie.posts, [("subscription", customer_id)])
        self.assertEqual(row["status"], "error", row)
        self.assertIn("Check at Mollie", row["details"])

    def test_a_create_that_mollie_refuses_is_shown_as_an_error(self):
        customer_id, old = self.mollie.customer()
        self.mollie.refuse_creates = True
        (row,) = self._recreate(self._user_once("Verenigingen Treasurer"), self._row(customer_id, old))
        self.assertEqual(self.mollie.subscriptions[customer_id], {old: "canceled"})
        self.assertEqual(self.mollie.posts, [("subscription", customer_id)])
        self.assertEqual(row["status"], "error", row)
        self.assertNotIn("new_subscription_id", row)

    def test_terms_that_would_be_refused_cancel_nothing(self):
        user = self._user_once("Verenigingen Treasurer")
        for key, value in (
            ("current_interval", "1 year"),
            ("current_interval", "14 days"),
            ("current_interval", "4 months"),
            ("planned_amount", 1000.01),
            ("planned_amount", None),
            ("planned_amount", 0),
        ):
            with self.subTest(key=key, value=value):
                customer_id, old = self.mollie.customer()
                (row,) = self._recreate(user, {**self._row(customer_id, old), key: value})
                self.assertEqual(self.mollie.running(customer_id), [old])
                self.assertEqual((self.mollie.deletes, self.mollie.posts), (0, []))
                self.assertEqual(row["status"], "error", row)

    def test_a_start_date_that_would_be_refused_cancels_nothing(self):
        user = self._user_once("Verenigingen Treasurer")
        for date, said in (
            ("2020-01-01", "The next invoice date 2020-01-01 is in the past."),
            (add_days(today(), -1), "is in the past."),
            ("", "There is no next invoice date."),
            (None, "There is no next invoice date."),
            ("31-12-2099", "'31-12-2099' is not a date"),
            ("2099-1-5", "'2099-1-5' is not a date"),
            ("2099-02-30", "'2099-02-30' is not a date"),
            (20990105, "'20990105' is not a date"),
        ):
            with self.subTest(date=date):
                customer_id, old = self.mollie.customer()
                (row,) = self._recreate(user, {**self._row(customer_id, old), "planned_next_invoice_date": date})
                self.assertEqual(self.mollie.running(customer_id), [old])
                self.assertEqual((self.mollie.deletes, self.mollie.posts), (0, []))
                self.assertEqual(row["status"], "error", row)
                self.assertIn(said, row["error"])
                self.assertIn("Fill in a date from today on.", row["error"])

    def test_today_and_a_later_date_are_used(self):
        user = self._user_once("Verenigingen Treasurer")
        for date in (today(), add_days(today(), 45)):
            with self.subTest(date=date):
                customer_id, old = self.mollie.customer()
                (row,) = self._recreate(user, {**self._row(customer_id, old), "planned_next_invoice_date": date})
                self.assertEqual(row["status"], "success", row)
                self.assertEqual(row["next_invoice_date"], date)

    def test_the_file_check_reports_the_date_before_the_run(self):
        """The current next date of the fake subscription is overdue, as it often is."""
        user = self._user_once("Verenigingen Treasurer")
        customer_id, old = self.mollie.customer()
        later = add_days(today(), 10)
        for column, field, expected in (
            ("", "", "The next invoice date 2020-01-01 is in the past."),
            ("2020-02-02", "", "The next invoice date 2020-02-02 is in the past."),
            (later, "2020-03-03", "The next invoice date 2020-03-03 is in the past."),
            (later, "", None),
            ("2020-02-02", today(), None),
        ):
            with self.subTest(column=column, field=field):
                text = f"customer_id,subscription_id,next_payment_date\n{customer_id},{old},{column}\n"
                with self.as_user(user):
                    (row,) = recreation.parse_and_validate_csv(text, field)["results"]
                if expected:
                    self.assertEqual(row["status"], "error", row)
                    self.assertIn(expected, row["error"])
                else:
                    self.assertNotEqual(row["status"], "error", row)
                    self.assertFalse(row.get("error"), row)
        self.assertEqual((self.mollie.deletes, self.mollie.posts), (0, []))

    def test_the_file_check_says_why_a_status_refuses_a_row(self):
        user = self._user_once("Verenigingen Treasurer")
        customer_id, old = self.mollie.customer()
        self.mollie.subscriptions[customer_id][old] = "canceled"
        with self.as_user(user):
            text = f"customer_id,subscription_id\n{customer_id},{old}\n"
            (row,) = recreation.parse_and_validate_csv(text)["results"]
        self.assertEqual((row["status"], row["error"]), ("error", "Cannot recreate canceled subscription"))

    def test_an_amount_that_is_not_a_number_refuses_its_row_only(self):
        user = self._user_once("Verenigingen Treasurer")
        for amount in ("NaN", float("nan"), "Infinity", "-Infinity", "sNaN"):
            with self.subTest(amount=amount):
                bad, old_bad = self.mollie.customer()
                good, old_good = self.mollie.customer()
                first, second = self._recreate(
                    user, {**self._row(bad, old_bad), "planned_amount": amount}, self._row(good, old_good)
                )
                self.assertEqual((first["status"], second["status"]), ("error", "success"), first)
                self.assertEqual(self.mollie.running(bad), [old_bad])

    def test_a_cancel_without_any_answer_does_not_claim_that_nothing_changed(self):
        customer_id, old = self.mollie.customer()
        self.mollie.lose_cancel_answers = 99
        (row,) = self._recreate(self._user_once("Verenigingen Treasurer"), self._row(customer_id, old))
        self.assertEqual(self.mollie.posts, [])
        self.assertEqual(
            row["details"],
            "The cancellation was not confirmed and no new one was made. "
            "Check at Mollie whether the old subscription still runs.",
        )

    def test_a_cancel_whose_first_answer_got_lost_is_reported_as_uncertain(self):
        customer_id, old = self.mollie.customer()
        self.mollie.lose_cancel_answers = 1
        (row,) = self._recreate(self._user_once("Verenigingen Treasurer"), self._row(customer_id, old))
        self.assertEqual(self.mollie.posts, [])
        self.assertEqual(
            row["error"],
            "It is not certain that this run cancelled the old subscription, so no new one was made",
        )
        self.assertEqual(
            row["details"],
            "Mollie does not have it, or it has ended: before this run, or by this run when the first answer "
            "got lost. Check at Mollie before creating a subscription by hand.",
        )

    def test_the_other_creates_say_what_they_created(self):
        """The same cause: the answer after a create asked for the test mode in a way that refuses a Treasurer."""
        user = self._user_once("Verenigingen Treasurer")
        customer_id, _old = self.mollie.customer()
        calls = (
            # what the bulk creation page calls
            (
                "subscription",
                lambda: MollieDebugService().create_subscription(customer_id, 9, "1 month", "Dues"),
            ),
            ("mandate", lambda: debug_page.create_mandate(customer_id, "A Member", "NL91ABNA0417164300")),
        )
        for kind, call in calls:
            with self.subTest(kind=kind):
                self.mollie.posts.clear()
                with self.as_user(user):
                    frappe.clear_messages()
                    answer = call()
                    messages = str(frappe.local.message_log)
                self.assertEqual(self.mollie.posts, [(kind, customer_id)])
                self.assertEqual(answer["status"], "success", answer)
                self.assertNotIn("Insufficient permissions", messages)
