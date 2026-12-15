"""#2778: the bulk/admin Mollie `.list()` reads that held the raw SDK retry through `retried_sdk_read`.

One transient 429 on these reads used to be a failure, and on the bulk subscription
creation page a failed duplicate check is swallowed and the subscription is created
anyway. Each test drives the REAL entry point over a fake SDK boundary whose `.list()`
raises a 429 on its first call(s); only `time.sleep` (the retry backoff) is stubbed, and
the retry policy itself is real. Fault injection point: the fake SDK resource's `.list()`.

Per site: one 429 is retried and the caller completes normally; a persistent failure
exhausts exactly three attempts and the caller's own existing error contract still applies.

Run:
    PYTHONPATH=<worktree> scripts/testing/run_without_credentials.sh test_site_8 \\
        verenigingen.tests.payment.test_mollie_list_reads_retry_2778
"""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from mollie.api.objects.subscription import Subscription

from verenigingen.templates.pages import mollie_bulk_payment_creation as bulk_page
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.support.mollie_settings import pin_mollie_test_mode
from verenigingen.utils.admin_utilities.mandate_sync_utility import MandateSyncUtility
from verenigingen.utils.constants import Roles
from verenigingen.verenigingen_payments.mollie.core.client import MollieClient
from verenigingen.verenigingen_payments.mollie.services.subscription_service import SubscriptionService
from verenigingen.verenigingen_payments.mollie.utils import payment_checker

_SLEEP = "verenigingen.verenigingen_payments.core.resilience.retry_policy.time.sleep"
_GET_GATEWAY = (
    "verenigingen.verenigingen_payments.mollie.utils.payment_checker.PaymentGatewayFactory.get_gateway"
)
_GET_SDK = (
    "verenigingen.verenigingen_payments.doctype.mollie_settings.mollie_settings."
    "MollieSettings.get_mollie_client"
)


def _mollie_429_2778():
    from mollie.api.error import RequestError

    return RequestError("429 Too Many Requests")


class _Page2778(list):
    """A one-page SDK list: the real ObjectList has get_next() (None on the last page, #3917)."""

    def get_next(self):
        return None


class _FlakyList2778:
    """`<resource>.list(**kw)`: raises a 429 for the first `failures` calls, then returns `items`."""

    def __init__(self, items, failures):
        self.items, self.failures, self.calls = list(items), failures, 0

    def list(self, **_kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise _mollie_429_2778()
        return _Page2778(self.items)


class _SdkWithCustomerList2778:
    """`client.customers.get(id)` -> customer with the given flaky `subscriptions`/`mandates` lists."""

    def __init__(self, subscriptions=None, mandates=None, get_failures=0):
        self.subs = subscriptions
        self.mands = mandates
        self.get_failures, self.get_calls = get_failures, 0
        self.customers = self

    def get(self, _customer_id):
        self.get_calls += 1
        if self.get_calls <= self.get_failures:
            raise _mollie_429_2778()
        return SimpleNamespace(subscriptions=self.subs, mandates=self.mands)


def _sub_2778(charge_date):
    # A REAL SDK Subscription (a dict): "startDate" is a key, not an attribute (#4010).
    return Subscription(
        {
            "id": "sub_existing_2778",
            "status": "active",
            "startDate": charge_date,
            "amount": {"value": "12.50", "currency": "EUR"},
        },
        None,
    )


class _RecordingService2778:
    """MollieDebugService stand-in: records whether a subscription was created."""

    def __init__(self):
        self.created = None

    def create_subscription(self, **kwargs):
        self.created = kwargs
        return {"status": "success", "subscription_id": "sub_new"}


class _SdkWithPerCustomerSubs3582:
    """`client.customers.get(id)` -> customer whose `subscriptions` is the flaky list registered for that id."""

    def __init__(self, subs_by_customer):
        self.subs_by_customer = subs_by_customer
        self.customers = self

    def get(self, customer_id):
        return SimpleNamespace(subscriptions=self.subs_by_customer[customer_id])


class _MultiRecordingService3582:
    def __init__(self):
        self.created_for = []

    def create_subscription(self, **kwargs):
        self.created_for.append(kwargs["customer_id"])
        return {"status": "success", "subscription_id": "sub_new"}


class _ListRetry2778(EnhancedTestCase):
    def run_with_sleep(self, fn):
        with patch(_SLEEP) as sleep:
            self.sleep = sleep
            return fn()


class TestBulkSubscriptionDuplicateCheck2778(_ListRetry2778):
    """mollie_bulk_payment_creation: the duplicate check swallows its own failure and creates anyway."""

    def _create(self, failures, get_failures=0):
        charge_date = (datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d")
        subs = _FlakyList2778([_sub_2778(charge_date)], failures)
        payload = json.dumps(
            [
                {
                    "customer_id": "cst_dup_2778",
                    "member_name": "Dup Member",
                    "amount": 12.5,
                    "charge_date": charge_date,
                    "description": "Membership payment",
                    "mandate_id": "mdt_valid",
                    "interval": "1 month",
                    "times": 1,
                }
            ]
        )
        service = _RecordingService2778()
        sdk = _SdkWithCustomerList2778(subscriptions=subs, get_failures=get_failures)
        with self.as_role(Roles.VERENIGINGEN_ADMIN), patch.object(
            bulk_page, "MollieDebugService", lambda: service
        ), patch(_GET_SDK, return_value=sdk):
            result = self.run_with_sleep(lambda: bulk_page.create_bulk_payments(payload))
        return result, subs, service.created

    def test_one_429_is_retried_and_the_duplicate_is_still_skipped(self):
        result, subs, created = self._create(failures=1)
        self.assertEqual(subs.calls, 2)
        self.assertEqual(result["summary"]["skipped"], 1)
        self.assertEqual(result["summary"]["success"], 0)
        self.assertIsNone(created, "a duplicate subscription was created after a retryable 429")

    def test_one_429_on_the_customer_get_is_retried_and_the_duplicate_is_still_skipped(self):
        """The customer lookup runs in the same swallowing try, before the .list()."""
        result, subs, created = self._create(failures=0, get_failures=1)
        self.assertEqual(subs.calls, 1)
        self.assertEqual(result["summary"]["skipped"], 1)
        self.assertIsNone(created, "a duplicate subscription was created after a retryable 429 on get")

    def test_persistent_failure_is_an_error_row_and_creates_nothing_after_three_attempts(self):
        """#3582 (maintainer ruling 2026-12-05): a check that keeps failing marks the row as an error."""
        result, subs, created = self._create(failures=99)
        self.assertEqual(subs.calls, 3)
        self.assertEqual(result["summary"]["errors"], 1)
        self.assertEqual(result["summary"]["success"], 0)
        self.assertEqual(result["results"][0]["status"], "error")
        self.assertIn("duplicate", result["results"][0]["error"].lower())
        self.assertIsNone(created, "a subscription was created although the duplicate check failed")

    def test_persistent_failure_on_the_customer_get_is_an_error_row_too(self):
        result, _subs, created = self._create(failures=0, get_failures=99)
        self.assertEqual(result["results"][0]["status"], "error")
        self.assertIsNone(created)

    def test_one_bad_row_does_not_stop_the_others(self):
        charge_date = (datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d")
        sdk = _SdkWithPerCustomerSubs3582(
            {
                "cst_bad_3582": _FlakyList2778([], 99),
                "cst_dup_3582": _FlakyList2778([_sub_2778(charge_date)], 0),
                "cst_good_3582": _FlakyList2778([], 0),
            }
        )
        rows = [
            {
                "customer_id": cid,
                "member_name": cid,
                "amount": 12.5,
                "charge_date": charge_date,
                "mandate_id": "mdt_valid",
                "interval": "1 month",
                "times": 1,
            }
            for cid in ("cst_bad_3582", "cst_dup_3582", "cst_good_3582")
        ]
        service = _MultiRecordingService3582()
        with self.as_role(Roles.VERENIGINGEN_ADMIN), patch.object(
            bulk_page, "MollieDebugService", lambda: service
        ), patch(_GET_SDK, return_value=sdk):
            result = self.run_with_sleep(lambda: bulk_page.create_bulk_payments(json.dumps(rows)))
        by_customer = {r["customer_id"]: r["status"] for r in result["results"]}
        self.assertEqual(
            by_customer,
            {"cst_bad_3582": "error", "cst_dup_3582": "skipped", "cst_good_3582": "success"},
        )
        self.assertEqual(service.created_for, ["cst_good_3582"])


class TestMandateSyncList2778(_ListRetry2778):
    def _process(self, failures):
        mandate = SimpleNamespace(
            id="mdt_2778",
            status="valid",
            method="directdebit",
            created_at="2026-01-01T00:00:00+00:00",
            signature_date="2026-01-01",
        )
        mands = _FlakyList2778([mandate], failures)
        member = SimpleNamespace(
            name="MEM-2778", full_name="M 2778", mollie_customer_id="cst_2778", mollie_mandate_id=None
        )
        # MandateSyncUtility() builds a MollieClient BEFORE the patches below, and that refuses at
        # test_mode=0 (no live key); pin it rather than rely on an earlier module leaving 1 (#4107).
        pin_mollie_test_mode(self, 1)
        util = MandateSyncUtility()
        with patch.object(MollieClient, "_get_api_key", return_value="test_dummy"), patch.object(
            MollieClient, "_get_mollie_client", return_value=_SdkWithCustomerList2778(mandates=mands)
        ):
            self.expectErrorLog("Mandate Sync Error")
            self.run_with_sleep(lambda: util._process_member(member, dry_run=True))
        return util.results, mands

    def test_one_429_is_retried_and_the_mandate_is_found(self):
        results, mands = self._process(failures=1)
        self.assertEqual(mands.calls, 2)
        self.assertEqual([u["mandate_id"] for u in results["updated"]], ["mdt_2778"])
        self.assertEqual(results["errors"], [])

    def test_persistent_failure_is_an_error_row_after_three_attempts(self):
        results, mands = self._process(failures=99)
        self.assertEqual(mands.calls, 3)
        self.assertEqual(results["updated"], [])
        self.assertEqual(len(results["errors"]), 1)


class TestSubscriptionServiceList2778(_ListRetry2778):
    def _list(self, failures):
        sub = SimpleNamespace(
            id="sub_2778",
            status="active",
            amount={"value": "25.00", "currency": "EUR"},
            interval="1 month",
            description="d",
            created_at="2026-01-01",
        )
        subs = _FlakyList2778([sub], failures)
        with patch.object(MollieClient, "_get_api_key", return_value="test_dummy"), patch.object(
            MollieClient, "_get_mollie_client", return_value=_SdkWithCustomerList2778(subscriptions=subs)
        ), patch.object(MollieClient, "is_test_mode", return_value=True):
            result = self.run_with_sleep(lambda: SubscriptionService().list_subscriptions("cst_2778"))
        return result, subs

    def test_one_429_is_retried_and_the_subscription_is_listed(self):
        result, subs = self._list(failures=1)
        self.assertEqual(subs.calls, 2)
        self.assertIsNone(result["error"])
        self.assertEqual([s["id"] for s in result["subscriptions"]], ["sub_2778"])

    def test_persistent_failure_reports_the_error_after_three_attempts(self):
        result, subs = self._list(failures=99)
        self.assertEqual(subs.calls, 3)
        self.assertIsNotNone(result["error"])
        self.assertEqual(result["subscriptions"], [])


class TestPaymentCheckerList2778(_ListRetry2778):
    def _list_all(self, failures):
        payment = SimpleNamespace(
            id="tr_2778",
            status="paid",
            amount={"value": "25.00", "currency": "EUR"},
            created_at="2026-06-10T10:00:00+00:00",
            description="d",
            method="directdebit",
        )
        payments = _FlakyList2778([payment], failures)
        gateway = SimpleNamespace(client=SimpleNamespace(payments=payments))
        with patch(_GET_GATEWAY, return_value=gateway):
            result = self.run_with_sleep(payment_checker.list_all_mollie_payments)
        return result, payments

    def test_one_429_is_retried_and_the_payments_are_listed(self):
        result, payments = self._list_all(failures=1)
        self.assertEqual(payments.calls, 2)
        self.assertTrue(result["success"])
        self.assertEqual([p["id"] for p in result["payments"]], ["tr_2778"])

    def test_persistent_failure_returns_error_after_three_attempts(self):
        result, payments = self._list_all(failures=99)
        self.assertEqual(payments.calls, 3)
        self.assertIn("error", result)


class TestRetriedSdkReadContract2778(_ListRetry2778):
    """The helper re-raises the SDK's own exception: callers' `except` clauses keep working."""

    def _always_raises(self, exc):
        calls = []

        def read():
            calls.append(1)
            raise exc

        return read, calls

    def test_persistent_429_reraises_the_original_exception_type_after_three_attempts(self):
        from mollie.api.error import RequestError

        from verenigingen.verenigingen_payments.mollie.core.client import retried_sdk_read
        from verenigingen.verenigingen_payments.mollie.exceptions import MolliePaymentError

        original = _mollie_429_2778()
        read, calls = self._always_raises(original)
        with patch(_SLEEP):
            with self.assertRaises(RequestError) as ctx:
                retried_sdk_read("op_2778", read)
        self.assertIs(ctx.exception, original)
        self.assertNotIsInstance(ctx.exception, MolliePaymentError)
        self.assertEqual(len(calls), 3)

    def test_non_429_error_comes_through_unwrapped(self):
        from verenigingen.verenigingen_payments.mollie.core.client import retried_sdk_read

        read, _ = self._always_raises(KeyError("boom_2778"))
        with patch(_SLEEP):
            with self.assertRaises(KeyError):
                retried_sdk_read("op_2778", read)
