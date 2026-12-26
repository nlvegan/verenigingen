"""Recurring donation charge recovery sweep — unit tests (#872, part B of #345).

Mollie's webhook retry ladder gives up after 26 hours; before this sweep
existed, a charge no delivery ever reached stayed unbooked forever. These
tests stub the two boundaries the sweep crosses -- the Mollie SDK (a fake
subscription whose `.payments.list()` returns fixed payloads) and
DonationProcessor (the same class PaymentTypeRouter's DONATION branch now
uses, tested on its own in test_donation_processor_unit.py) -- so this module
only has to prove the sweep's own logic: which subscriptions it selects, and
what it does with each payment it finds.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
from rq.timeouts import JobTimeoutException

from verenigingen.tests.fixtures.driver_lock_fault import driver_fault
from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.verenigingen_payments.core.resilience.job_timeout import exception_chain
from verenigingen.verenigingen_payments.mollie.services.recurring_donation_charge_sweep import (
    sweep_recurring_donation_charges,
)

_MODULE = "verenigingen.verenigingen_payments.mollie.services.recurring_donation_charge_sweep"


def _payment(payment_id, status="paid"):
    return SimpleNamespace(id=payment_id, status=status)


class _FakePage:
    """One Mollie payments page: iterable, with real has_next()/get_next().

    Mollie's List Subscription Payments endpoint paginates and returns
    newest-first; PaginationList (mollie-api-python 4.0.0) only iterates its
    OWN embedded page and exposes has_next()/get_next() for the rest. A fake
    that flattened every page into one list -- as this file's first version
    did -- would exercise a code path production never takes and hide a
    single-page-only bug (the defect this class exists to catch).
    """

    def __init__(self, payments, remaining_pages):
        self._payments = list(payments)
        self._remaining_pages = list(remaining_pages)

    def __iter__(self):
        return iter(self._payments)

    def has_next(self):
        return len(self._remaining_pages) > 0

    def get_next(self):
        if not self._remaining_pages:
            return None
        nxt, *rest = self._remaining_pages
        return _FakePage(nxt, rest)


class _FakeSubscription:
    def __init__(self, pages):
        """``pages``: a list of payment-lists, one per Mollie page.

        A plain flat list of payments is also accepted and treated as a
        single page, for tests that do not care about pagination -- detected
        by the first element not itself being a list (a payment fake is a
        SimpleNamespace, never a list).
        """
        if pages and not isinstance(pages[0], list):
            pages = [pages]
        self._pages = [list(p) for p in pages] if pages else [[]]

    @property
    def payments(self):
        first, *rest = self._pages
        return SimpleNamespace(list=lambda limit=None: _FakePage(first, rest))


class _FakeMollieClient:
    """Stand-in for MollieClient: maps subscription_id -> payments."""

    def __init__(self, subscriptions=None):
        self._subscriptions = subscriptions or {}

    def list_subscription_payments(self, customer_id, subscription_id, limit=None):
        return _FakeSubscription(self._subscriptions.get(subscription_id, [])).payments.list(limit=limit)

    def get_next_payments_page(self, page):
        return page.get_next()


class _SweepTestBase(EnhancedTestCase):
    def setUp(self):
        super().setUp()
        self.ensure_mode_of_payment("iDEAL")
        # `_get_test_company()` picks a harness-OWNED company by name (and lazily
        # builds its chart of accounts, marked `@shared_fixture` so the cleanup
        # drain never claims it) instead of borrowing whatever Company row a
        # sibling file in the same CI shard happened to leave behind -- see #299.
        self.company = self._get_test_company()

    def _create_donation(self, **kwargs):
        donor = self.create_test_donor(donor_email=f"sweep.{frappe.generate_hash(length=8)}@example.org")
        defaults = dict(
            donor=donor.name,
            company=self.company,
            amount=10,
            donation_date=frappe.utils.today(),
            mode_of_payment="iDEAL",
            status="Recurring",
            paid=1,
        )
        defaults.update(kwargs)
        donation = frappe.get_doc({"doctype": "Donation", **defaults})
        donation.insert(ignore_permissions=True)
        self.track_test_record("Donation", donation.name)
        return donation

    def _book_live_journal_entry(self, payment_id):
        """A live Journal Entry keyed by the payment id: what 'booked' means (#945).

        Built as a DRAFT because that is the cheapest row the lookup counts;
        the sweep's resolve_journal_entry_by_reference now submits it (#2535),
        which is fine here: it still reads as booked, which is what is asserted.
        """
        accounts = frappe.get_all(
            "Account",
            filters={
                "company": self.company,
                "is_group": 0,
                "account_type": ["not in", ["Receivable", "Payable"]],
                "root_type": ["in", ["Asset", "Expense", "Income"]],
            },
            pluck="name",
            limit=2,
        )
        je = frappe.new_doc("Journal Entry")
        je.company = self.company
        je.posting_date = frappe.utils.nowdate()
        je.cheque_no = payment_id
        je.cheque_date = frappe.utils.nowdate()
        je.append("accounts", {"account": accounts[0], "debit_in_account_currency": 1})
        je.append("accounts", {"account": accounts[1], "credit_in_account_currency": 1})
        je.insert()
        self.track_test_record("Journal Entry", je.name)
        return je.name

    def _origin(self, tag, **kwargs):
        defaults = dict(
            mollie_subscription_id=f"sub_{tag}",
            mollie_customer_id=f"cst_{tag}",
            payment_id=f"tr_first_{tag}",
        )
        defaults.update(kwargs)
        return self._create_donation(**defaults)


class TestActiveSubscriptionSelection(_SweepTestBase):
    """Which Donation rows the sweep treats as active donation subscriptions."""

    def test_origin_with_subscription_is_swept(self):
        tag = frappe.generate_hash(length=8)
        self._origin(tag)

        client = _FakeMollieClient(subscriptions={f"sub_{tag}": [_payment(f"tr_first_{tag}")]})
        with patch(f"{_MODULE}.MollieClient", return_value=client), patch(f"{_MODULE}.DonationProcessor"):
            summary = sweep_recurring_donation_charges()

        self.assertGreaterEqual(summary["subscriptions_checked"], 1)

    def test_charge_donation_is_not_swept_as_its_own_subscription(self):
        # A charge Donation carries the same mollie_subscription_id as its
        # origin (recurring_donation_charge.py's _charge_values) -- without
        # excluding recurring_origin_donation rows, every already-booked
        # charge would be treated as another subscription to sweep.
        tag = frappe.generate_hash(length=8)
        origin = self._origin(tag)
        self._origin(tag, payment_id=f"tr_charge_{tag}", recurring_origin_donation=origin.name)

        seen_subscription_ids = []

        def _list_payments(customer_id, subscription_id, limit=None):
            seen_subscription_ids.append(subscription_id)
            return _FakeSubscription([]).payments.list(limit=limit)

        client = SimpleNamespace(list_subscription_payments=_list_payments)
        with patch(f"{_MODULE}.MollieClient", return_value=client):
            sweep_recurring_donation_charges()

        self.assertEqual(seen_subscription_ids.count(f"sub_{tag}"), 1)

    def test_one_time_donation_is_not_swept(self):
        tag = frappe.generate_hash(length=8)
        self._create_donation(status="One-time", payment_id=f"tr_onetime_{tag}")

        def _boom(*a, **k):
            raise AssertionError("should not be called for a One-time donation")

        client = SimpleNamespace(list_subscription_payments=_boom)
        with patch(f"{_MODULE}.MollieClient", return_value=client):
            summary = sweep_recurring_donation_charges()

        self.assertEqual(summary["subscriptions_checked"], 0)


class TestSweepOnePayment(_SweepTestBase):
    """Per-payment behaviour once a subscription's payments are listed."""

    def test_unpaid_charge_is_skipped_and_counted(self):
        tag = frappe.generate_hash(length=8)
        self._origin(tag)
        client = _FakeMollieClient(
            subscriptions={f"sub_{tag}": [_payment(f"tr_pending_{tag}", status="pending")]}
        )

        with patch(f"{_MODULE}.MollieClient", return_value=client), patch(
            f"{_MODULE}.DonationProcessor"
        ) as mocked_processor:
            summary = sweep_recurring_donation_charges()

        self.assertEqual(summary["charges_not_paid"], 1)
        self.assertEqual(summary["charges_booked"], 0)
        mocked_processor.return_value.process_donation_payment.assert_not_called()

    def test_already_booked_charge_is_skipped_without_reprocessing(self):
        # Booked = a live Journal Entry, not a Donation row (#945). Here the
        # origin's own first payment has both, so listing it back must not
        # re-trigger booking.
        tag = frappe.generate_hash(length=8)
        self._origin(tag)
        self._book_live_journal_entry(f"tr_first_{tag}")
        client = _FakeMollieClient(subscriptions={f"sub_{tag}": [_payment(f"tr_first_{tag}")]})

        with patch(f"{_MODULE}.MollieClient", return_value=client), patch(
            f"{_MODULE}.DonationProcessor"
        ) as mocked_processor:
            summary = sweep_recurring_donation_charges()

        self.assertEqual(summary["charges_already_booked"], 1)
        self.assertEqual(summary["charges_booked"], 0)
        mocked_processor.return_value.process_donation_payment.assert_not_called()

    def test_a_donation_row_without_a_journal_entry_is_not_booked_yet(self):
        # #945: ensure_donation_for_recurring_charge inserts the row BEFORE
        # booking, so a charge whose booking failed has a row and no entry.
        tag = frappe.generate_hash(length=8)
        self._origin(tag)  # carries payment_id tr_first_<tag>, no Journal Entry
        client = _FakeMollieClient(subscriptions={f"sub_{tag}": [_payment(f"tr_first_{tag}")]})

        with patch(f"{_MODULE}.MollieClient", return_value=client), patch(
            f"{_MODULE}.DonationProcessor"
        ) as mocked_processor:
            mocked_processor.return_value.process_donation_payment.return_value = {"status": "success"}
            summary = sweep_recurring_donation_charges()

        self.assertEqual(summary["charges_booked"], 1)
        self.assertEqual(summary["charges_already_booked"], 0)
        mocked_processor.return_value.process_donation_payment.assert_called_once()

    def test_unbooked_paid_charge_is_booked(self):
        tag = frappe.generate_hash(length=8)
        self._origin(tag)
        self._book_live_journal_entry(f"tr_first_{tag}")
        client = _FakeMollieClient(
            subscriptions={f"sub_{tag}": [_payment(f"tr_first_{tag}"), _payment(f"tr_second_{tag}")]}
        )

        with patch(f"{_MODULE}.MollieClient", return_value=client), patch(
            f"{_MODULE}.DonationProcessor"
        ) as mocked_processor:
            mocked_processor.return_value.process_donation_payment.return_value = {"status": "success"}
            summary = sweep_recurring_donation_charges()

        self.assertEqual(summary["charges_booked"], 1)
        self.assertEqual(summary["charges_already_booked"], 1)
        mocked_processor.return_value.process_donation_payment.assert_called_once()
        called_payment_id = mocked_processor.return_value.process_donation_payment.call_args[0][0]
        self.assertEqual(called_payment_id, f"tr_second_{tag}")

    def test_booking_failure_is_recorded_not_raised(self):
        self.expectErrorLog("Recurring Donation Charge Sweep")
        tag = frappe.generate_hash(length=8)
        self._origin(tag)
        client = _FakeMollieClient(subscriptions={f"sub_{tag}": [_payment(f"tr_second_{tag}")]})

        with patch(f"{_MODULE}.MollieClient", return_value=client), patch(
            f"{_MODULE}.DonationProcessor"
        ) as mocked_processor:
            mocked_processor.return_value.process_donation_payment.return_value = {
                "status": "error",
                "message": "No donation found",
            }
            summary = sweep_recurring_donation_charges()

        self.assertEqual(summary["charges_booked"], 0)
        self.assertEqual(len(summary["errors"]), 1)
        self.assertEqual(summary["errors"][0]["payment_id"], f"tr_second_{tag}")

    def test_one_subscription_failing_does_not_stop_the_sweep(self):
        self.expectErrorLog("Recurring Donation Charge Sweep")
        tag = frappe.generate_hash(length=8)
        self._origin(tag)
        tag2 = frappe.generate_hash(length=8)
        self._origin(
            tag2,
            mollie_subscription_id=f"sub_broken_{tag2}",
            mollie_customer_id=f"cst_broken_{tag2}",
            payment_id=f"tr_first_{tag2}",
        )

        good_client = _FakeMollieClient(subscriptions={f"sub_{tag}": [_payment(f"tr_second_{tag}")]})

        def _list_payments(customer_id, subscription_id, limit=None):
            if subscription_id == f"sub_broken_{tag2}":
                raise RuntimeError("Mollie unreachable")
            return good_client.list_subscription_payments(customer_id, subscription_id, limit=limit)

        combined_client = SimpleNamespace(list_subscription_payments=_list_payments)
        with patch(f"{_MODULE}.MollieClient", return_value=combined_client), patch(
            f"{_MODULE}.DonationProcessor"
        ) as mocked_processor:
            mocked_processor.return_value.process_donation_payment.return_value = {"status": "success"}
            summary = sweep_recurring_donation_charges()

        self.assertEqual(summary["subscriptions_checked"], 2)
        self.assertEqual(summary["charges_booked"], 1)
        self.assertEqual(len(summary["errors"]), 1)
        self.assertEqual(summary["errors"][0]["subscription_id"], f"sub_broken_{tag2}")


class TestPagination(_SweepTestBase):
    """A subscription with more payments than one Mollie page.

    Mollie's List Subscription Payments endpoint returns newest-first and
    paginates; a single page is a SLIDING WINDOW over recent charges, not a
    growing scan -- a charge that ages past the first page while unbooked
    would never be revisited by a later run unless every `next` link is
    followed. These tests build a subscription whose payments span more than
    one page and prove the sweep actually walks past the first one.
    """

    def test_an_unbooked_charge_on_the_second_page_is_still_booked(self):
        tag = frappe.generate_hash(length=8)
        self._origin(tag)
        self._book_live_journal_entry(f"tr_first_{tag}")
        # Page 1 carries only the already-booked first payment; the unbooked
        # charge sits on page 2. Reading only page 1 would find nothing to
        # book and this test would see charges_booked == 0.
        client = _FakeMollieClient(
            subscriptions={
                f"sub_{tag}": [
                    [_payment(f"tr_first_{tag}")],
                    [_payment(f"tr_page2_{tag}")],
                ]
            }
        )

        with patch(f"{_MODULE}.MollieClient", return_value=client), patch(
            f"{_MODULE}.DonationProcessor"
        ) as mocked_processor:
            mocked_processor.return_value.process_donation_payment.return_value = {"status": "success"}
            summary = sweep_recurring_donation_charges()

        self.assertEqual(summary["charges_already_booked"], 1)
        self.assertEqual(summary["charges_booked"], 1)
        mocked_processor.return_value.process_donation_payment.assert_called_once()
        called_payment_id = mocked_processor.return_value.process_donation_payment.call_args[0][0]
        self.assertEqual(called_payment_id, f"tr_page2_{tag}")

    def test_pagination_is_bounded_so_one_subscription_cannot_run_unbounded(self):
        from verenigingen.verenigingen_payments.mollie.services import (
            recurring_donation_charge_sweep as sweep_module,
        )

        tag = frappe.generate_hash(length=8)
        self._origin(tag)
        # One distinct unbooked charge per page, well past the bound -- if
        # get_next() were followed forever, every page would be seen and
        # booked (or attempted); the bound must cut this off at exactly
        # _MAX_PAGES_PER_SUBSCRIPTION pages read (this subscription's first
        # page carries the origin's own payment, plus one page per index).
        total_pages = sweep_module._MAX_PAGES_PER_SUBSCRIPTION + 5
        pages = [[_payment(f"tr_first_{tag}")]] + [
            [_payment(f"tr_p{i}_{tag}")] for i in range(total_pages - 1)
        ]
        client = _FakeMollieClient(subscriptions={f"sub_{tag}": pages})

        with patch(f"{_MODULE}.MollieClient", return_value=client), patch(
            f"{_MODULE}.DonationProcessor"
        ) as mocked_processor:
            mocked_processor.return_value.process_donation_payment.return_value = {"status": "success"}
            summary = sweep_recurring_donation_charges()

        total_seen = (
            summary["charges_booked"] + summary["charges_already_booked"] + summary["charges_not_paid"]
        )
        self.assertEqual(total_seen, sweep_module._MAX_PAGES_PER_SUBSCRIPTION)


class _SdkPage(_FakePage):
    """A `_FakePage` whose get_next() counts the HTTP request it stands for."""

    def __init__(self, sdk, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sdk = sdk

    def get_next(self):
        self._sdk.calls["get_next"] += 1
        self._sdk.fail_if_scripted("get_next")
        nxt, *rest = self._remaining_pages
        return _SdkPage(self._sdk, nxt, rest)


class _FakeSdk:
    """The Mollie SDK HTTP boundary: customers.get -> subscriptions.get -> payments.list.

    Each of those is one HTTP request. `failures` maps a request name to a
    list of exceptions raised on its first calls, one per call, then it
    succeeds: a 429 that clears after a backoff, or one that never does.
    """

    def __init__(self, pages_by_subscription, failures=None):
        self._pages = pages_by_subscription
        self._failures = {k: list(v) for k, v in (failures or {}).items()}
        self.calls = {"customers.get": 0, "subscriptions.get": 0, "payments.list": 0, "get_next": 0}
        self.customers = SimpleNamespace(get=self._customers_get)

    def fail_if_scripted(self, name):
        queue = self._failures.get(name)
        if queue:
            raise queue.pop(0)

    def _customers_get(self, customer_id):
        self.calls["customers.get"] += 1
        self.fail_if_scripted("customers.get")
        return SimpleNamespace(subscriptions=SimpleNamespace(get=self._subscriptions_get))

    def _subscriptions_get(self, subscription_id):
        self.calls["subscriptions.get"] += 1
        self.fail_if_scripted("subscriptions.get")

        def _list(limit=None):
            self.calls["payments.list"] += 1
            self.fail_if_scripted("payments.list")
            first, *rest = self._pages.get(subscription_id, [[]])
            return _SdkPage(self, first, rest)

        return SimpleNamespace(payments=SimpleNamespace(list=_list))


def _too_many_requests():
    from mollie.api.error import RequestError

    return RequestError("429 Too Many Requests")


class TestSweepRetriesMollieReads(_SweepTestBase):
    """#929: the sweep's reads go through MollieClient's retry; only the SDK is stubbed.

    The real MollieClient is used. MollieClient's circuit breaker is a no-op
    (core/resilience/__init__.py: removed on purpose), so there is no breaker
    to trip: what throttles the sweep is the retry's backoff, which these
    tests observe through the (stubbed) sleep.
    """

    def _run_sweep_over_sdk(self, sdk):
        from verenigingen.tests.utils.scoped_sleep import thread_sleep_mock
        from verenigingen.verenigingen_payments.mollie.core.client import MollieClient

        self.expectErrorLog("Mollie Client")
        self.expectErrorLog("Recurring Donation Charge Sweep")
        with patch.object(MollieClient, "_get_api_key", return_value="test_dummy"), patch.object(
            MollieClient, "_get_mollie_client", return_value=sdk
        ), thread_sleep_mock() as sleep, patch(
            f"{_MODULE}._active_donation_subscriptions", return_value=self.origins
        ), patch(
            f"{_MODULE}.resolve_journal_entry_by_reference", return_value=None
        ), patch(
            f"{_MODULE}.DonationProcessor"
        ) as mocked_processor:
            mocked_processor.return_value.process_donation_payment.return_value = {"status": "success"}
            summary = sweep_recurring_donation_charges()
        self.sleep = sleep
        return summary

    def _origins(self, *tags):
        return [
            SimpleNamespace(
                name=f"DON-{tag}", mollie_subscription_id=f"sub_{tag}", mollie_customer_id=f"cst_{tag}"
            )
            for tag in tags
        ]

    def test_a_429_on_each_request_is_retried_then_succeeds(self):
        tag = frappe.generate_hash(length=8)
        self.origins = self._origins(tag)
        # A 429 on the first request of the page read, another on its last
        # request (which restarts the whole chain), and one on the next-page
        # request: each must be retried, and the run must still book both.
        sdk = _FakeSdk(
            {f"sub_{tag}": [[_payment(f"tr_a_{tag}")], [_payment(f"tr_b_{tag}")]]},
            failures={
                "customers.get": [_too_many_requests()],
                "payments.list": [_too_many_requests()],
                "get_next": [_too_many_requests()],
            },
        )
        summary = self._run_sweep_over_sdk(sdk)

        self.assertEqual(summary["errors"], [])
        self.assertEqual(summary["charges_booked"], 2)
        # Attempt 1 dies at customers.get; attempt 2 dies at payments.list;
        # attempt 3 succeeds. The next-page request fails once, then succeeds.
        self.assertEqual(
            sdk.calls, {"customers.get": 3, "subscriptions.get": 2, "payments.list": 2, "get_next": 2}
        )
        self.assertEqual(self.sleep.call_count, 3)

    def test_a_persistent_429_exhausts_the_retry_policy_and_the_sweep_moves_on(self):
        tag, tag2 = frappe.generate_hash(length=8), frappe.generate_hash(length=8)
        self.origins = self._origins(tag, tag2)
        # Every customers.get fails for the first subscription: 3 attempts
        # (the policy's max_attempts) and no more, then the sweep records ONE
        # error for it and still sweeps the second subscription.
        sdk = _FakeSdk(
            {f"sub_{tag2}": [[_payment(f"tr_ok_{tag2}")]]},
            failures={"customers.get": [_too_many_requests() for _ in range(3)]},
        )
        client_rows_before = frappe.db.count("Error Log", {"method": "Mollie Client"})
        summary = self._run_sweep_over_sdk(sdk)

        # One Error Log row for the failed subscription, not one per attempt.
        self.assertEqual(frappe.db.count("Error Log", {"method": "Mollie Client"}) - client_rows_before, 1)
        self.assertEqual(len(summary["errors"]), 1)
        self.assertEqual(summary["errors"][0]["subscription_id"], f"sub_{tag}")
        self.assertIn("429", summary["errors"][0]["error"])
        self.assertEqual(summary["charges_booked"], 1)
        self.assertEqual(sdk.calls["customers.get"], 3 + 1)
        # Backoff between the attempts: the sweep is throttled, not a tight loop.
        self.assertEqual(self.sleep.call_count, 2)

    def test_a_healthy_run_makes_exactly_one_request_per_step_and_never_sleeps(self):
        tag = frappe.generate_hash(length=8)
        self.origins = self._origins(tag)
        sdk = _FakeSdk({f"sub_{tag}": [[_payment(f"tr_a_{tag}")], [_payment(f"tr_b_{tag}")]]})
        summary = self._run_sweep_over_sdk(sdk)

        self.assertEqual(summary["errors"], [])
        self.assertEqual(summary["charges_booked"], 2)
        self.assertEqual(
            sdk.calls, {"customers.get": 1, "subscriptions.get": 1, "payments.list": 1, "get_next": 1}
        )
        self.sleep.assert_not_called()


class TestSweepWithoutUsableMollieClient4690(_SweepTestBase):
    """#4690: a MollieClient that cannot be built is recorded and logged once, not raised.

    MollieClient is real; only the Mollie Settings row it reads is stubbed, so the outcome does
    not depend on whether this site has keys.
    """

    _PROBLEMS_TITLE = "Recurring Donation Charge Sweep Problems"
    _CANNOT_START_TITLE = "Recurring Donation Charge Sweep Cannot Start"

    def _mollie_settings_read(self, **behaviour):
        """Patch the read of Mollie Settings only; ``behaviour`` is return_value or side_effect."""
        real_get_single = frappe.get_single
        stub = Mock(**behaviour)

        def _get_single(doctype, *args, **kwargs):
            if doctype == "Mollie Settings":
                return stub()
            return real_get_single(doctype, *args, **kwargs)

        return patch("frappe.get_single", side_effect=_get_single)

    def _missing_key_4690(self, mode):
        # The other mode's key is set because MollieClient hands out a dummy key inside a test run when
        # BOTH keys are empty; the missing key then takes production's "not configured" raise.
        test_mode = mode == "test"
        return self._mollie_settings_read(
            return_value=SimpleNamespace(
                test_mode=int(test_mode),
                test_secret_key=None if test_mode else "test_unused",
                live_secret_key="live_unused" if test_mode else None,
            )
        )

    def _sweep_log_count_4690(self, title):
        return frappe.db.count("Error Log", {"method": title})

    def test_unconfigured_mollie_is_recorded_once_and_the_sweep_returns(self):
        self.expectErrorLog(self._PROBLEMS_TITLE)
        self._origin(frappe.generate_hash(length=8))  # a subscription the sweep would otherwise walk
        for mode in ("test", "live"):
            with self.subTest(mode=mode):
                before = self._sweep_log_count_4690(self._PROBLEMS_TITLE)

                with self._missing_key_4690(mode):
                    summary = sweep_recurring_donation_charges()

                self.assertEqual(len(summary["errors"]), 1, summary)
                self.assertIn(f"Mollie {mode} API key not configured", summary["errors"][0]["error"])
                self.assertEqual(summary["subscriptions_checked"], 0, summary)
                self.assertEqual(self._sweep_log_count_4690(self._PROBLEMS_TITLE) - before, 1)

    def test_control_the_reversal_sweep_records_the_same_condition(self):
        from verenigingen.verenigingen_payments.mollie.services.reversal_rediscovery_sweep import (
            sweep_missed_reversals,
        )

        title = "Mollie reversal rediscovery sweep: problem(s)"
        self.expectErrorLog(title)
        before = self._sweep_log_count_4690(title)

        with self._missing_key_4690("test"):
            summary = sweep_missed_reversals()

        self.assertEqual(len(summary["errors"]), 1, summary)
        self.assertIn("Mollie test API key not configured", summary["errors"][0]["error"])
        self.assertEqual(self._sweep_log_count_4690(title) - before, 1)

    def _assert_logged_as_cannot_start_4690(self, broken_client, marker):
        self.expectErrorLog(self._CANNOT_START_TITLE)
        problems_before = self._sweep_log_count_4690(self._PROBLEMS_TITLE)

        with broken_client:
            summary = sweep_recurring_donation_charges()

        self.assertEqual(len(summary["errors"]), 1, summary)
        rows = frappe.get_all(
            "Error Log",
            filters={"method": self._CANNOT_START_TITLE, "error": ["like", f"%{marker}%"]},
            pluck="error",
        )
        self.assertEqual(len(rows), 1, "one row, under its own title")
        self.assertIn("Traceback (most recent call last)", rows[0])
        self.assertIn("in sweep_recurring_donation_charges", rows[0])
        self.assertEqual(self._sweep_log_count_4690(self._PROBLEMS_TITLE), problems_before)

    def test_unreadable_settings_get_their_own_title_and_a_traceback(self):
        # The text says "not configured" on purpose: the title must not depend on the wording.
        marker = f"Mollie Settings not configured properly {frappe.generate_hash(length=8)}"
        self._assert_logged_as_cannot_start_4690(
            self._mollie_settings_read(side_effect=frappe.ValidationError(marker)), marker
        )

    def test_a_failure_the_client_does_not_wrap_gets_its_own_title_and_a_traceback(self):
        marker = f"no attribute {frappe.generate_hash(length=8)}"
        self._assert_logged_as_cannot_start_4690(
            patch(f"{_MODULE}.MollieClient", side_effect=AttributeError(marker)), marker
        )

    def test_a_job_timeout_while_building_the_client_still_propagates(self):
        before = self._sweep_log_count_4690(self._PROBLEMS_TITLE)
        with self._mollie_settings_read(side_effect=JobTimeoutException()):
            with self.assertRaises(Exception) as raised:
                sweep_recurring_donation_charges()

        # MollieClient wraps it in a MolliePaymentError, so look down the chain.
        self.assertTrue(any(isinstance(e, JobTimeoutException) for e in exception_chain(raised.exception)))
        self.assertEqual(self._sweep_log_count_4690(self._PROBLEMS_TITLE), before)

    def test_a_lock_error_while_building_the_client_still_propagates(self):
        for code, error_class in ((1205, frappe.QueryTimeoutError), (1213, frappe.QueryDeadlockError)):
            with self.subTest(code=code):
                before = self._sweep_log_count_4690(self._PROBLEMS_TITLE)
                with driver_fault(code, frames={"_get_api_key"}) as fired:
                    with self.assertRaises(Exception) as raised:
                        sweep_recurring_donation_charges()

                self.assertTrue(fired, "the lock fault never fired")
                self.assertTrue(any(isinstance(e, error_class) for e in exception_chain(raised.exception)))
                self.assertEqual(self._sweep_log_count_4690(self._PROBLEMS_TITLE), before)


class TestResolveJournalEntryByReference(_SweepTestBase):
    """The shared lookup every booker uses (donation, refund, dues reversal, sweep): #2535."""

    def test_a_stranded_draft_is_submitted_and_its_name_returned(self):
        from verenigingen.verenigingen_payments.services.journal_entry_booking_support import (
            resolve_journal_entry_by_reference,
        )

        ref = f"tr_resolve_{frappe.generate_hash(length=8)}"
        name = self._book_live_journal_entry(ref)
        self.assertEqual(frappe.db.get_value("Journal Entry", name, "docstatus"), 0)

        self.assertEqual(resolve_journal_entry_by_reference(ref, 1.0), name)

        self.assertEqual(frappe.db.get_value("Journal Entry", name, "docstatus"), 1)

    def test_an_unknown_reference_resolves_to_none_and_the_pure_lookup_never_submits(self):
        from verenigingen.verenigingen_payments.services.journal_entry_booking_support import (
            find_journal_entry_by_reference,
            resolve_journal_entry_by_reference,
        )

        self.assertIsNone(
            resolve_journal_entry_by_reference(f"tr_none_{frappe.generate_hash(length=8)}", 1.0)
        )
        ref = f"tr_pure_{frappe.generate_hash(length=8)}"
        name = self._book_live_journal_entry(ref)

        self.assertEqual(find_journal_entry_by_reference(ref), name)
        self.assertEqual(frappe.db.get_value("Journal Entry", name, "docstatus"), 0)

    def test_an_unknown_amount_fails_closed_and_the_draft_is_left(self):
        """There is no "skip the check": a caller without an amount must not auto-submit."""
        from verenigingen.verenigingen_payments.services.journal_entry_booking_support import (
            resolve_journal_entry_by_reference,
        )

        ref = f"tr_noamt_{frappe.generate_hash(length=8)}"
        name = self._book_live_journal_entry(ref)
        self.expectErrorLog("Journal Entry Draft Amount Mismatch")

        self.assertEqual(resolve_journal_entry_by_reference(ref, None), name)

        self.assertEqual(frappe.db.get_value("Journal Entry", name, "docstatus"), 0)


class TestTotalReversedWithDrafts(_SweepTestBase):
    """total_reversed counts a draft (a booking in flight) but never submits it: it has no amount to check (#2535)."""

    def test_a_draft_counts_and_is_left_a_draft(self):
        from verenigingen.verenigingen_payments.mollie.utils.reversal_idempotency import (
            build_reversal_key,
            total_reversed,
        )

        payment_id = f"tr_tot_{frappe.generate_hash(length=8)}"
        name = self._book_live_journal_entry(build_reversal_key(payment_id, "refund", "re_1"))

        self.assertEqual(total_reversed(payment_id), 1.0)
        self.assertEqual(frappe.db.get_value("Journal Entry", name, "docstatus"), 0)
