"""
#4169: the admin tool ``create_scheduled_subscription`` sent no idempotency key and
no admin-origin marker, so a retry after a lost response created a second LIVE
Mollie subscription that nothing could later recognise as admin-made.

Only the Mollie SDK boundary is faked (``_ReplayingClient4169``): like Mollie, it
replays the stored subscription when it sees an idempotency key it has already
answered, and creates a new one otherwise (also when no key is sent).
"""

from unittest.mock import patch

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.payment.test_mollie_debug_service_admin import (
    FakeMollieClient,
    _MollieDebugServiceHarness,
    _Obj,
)


class _ReplayingClient4169(FakeMollieClient):
    """Fake Mollie: one subscription per distinct key; no key means always new."""

    def __init__(self, *args, lose_first_response=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.live_4169 = {}
        self.bodies_4169 = {}
        self.sent_4169 = []
        self._lose_first_4169 = lose_first_response

    def create_subscription(self, customer_id, subscription_data, idempotency_key=None):
        self.sent_4169.append((customer_id, subscription_data, idempotency_key))
        if idempotency_key and idempotency_key in self.bodies_4169:
            if self.bodies_4169[idempotency_key] != (customer_id, repr(subscription_data)):
                # Like Mollie: a reused key with a different body is a 400, not a replay.
                raise ValueError("400 idempotency key reused with a different request body")
        if idempotency_key:
            self.bodies_4169.setdefault(idempotency_key, (customer_id, repr(subscription_data)))
        if idempotency_key and idempotency_key in self.live_4169:
            sub = self.live_4169[idempotency_key]
        else:
            sub = _Obj(id=f"sub_{len(self.live_4169) + 1}", status="active", amount={"value": "30.00"}, interval="1 month", description="d")
            self.live_4169[idempotency_key or f"nokey-{len(self.live_4169)}"] = sub
        if self._lose_first_4169:
            self._lose_first_4169 = False
            raise TimeoutError("response lost after Mollie created the subscription")
        return sub


class _Harness4169(_MollieDebugServiceHarness):
    def __init__(self, *, lose_first_response=False, **kwargs):
        super().__init__(**kwargs)
        self.client = _ReplayingClient4169(
            self.recorder, self.client.sdk_client, lose_first_response=lose_first_response
        )
        # Re-point the MollieClient patch at the replaying client.
        self._patches[0] = patch(
            "verenigingen.services.mollie_debug_service.MollieClient", return_value=self.client
        )


def _create_4169(h, customer="cst_1", amount=30.0, description="Scheduled"):
    # The clock moves between a request and its retry; the sent body must not depend on it.
    tick = len(h.client.sent_4169)
    with patch("frappe.utils.now", return_value=f"2026-12-10 10:00:{tick:02d}"):
        return h.service.create_scheduled_subscription(customer, amount, 1, "months", description)


class TestScheduledSubscriptionIdempotency4169(EnhancedTestCase):
    def test_retry_after_lost_response_creates_exactly_one_subscription(self):
        with _Harness4169(lose_first_response=True) as h:
            with self.set_user("Administrator"):
                first = _create_4169(h)
                self.assertEqual(first["status"], "error")  # the timeout the admin saw
                second = _create_4169(h)  # ...so the admin retries
            self.assertEqual(second["status"], "success")
            self.assertEqual(len(h.client.live_4169), 1, "retry made a second live subscription")
            self.assertEqual(second["subscription_id"], "sub_1")

    def test_subscription_carries_the_admin_origin_marker(self):
        with _Harness4169() as h:
            with self.set_user("Administrator"):
                _create_4169(h)
            metadata = h.client.sent_4169[0][1]["metadata"]
            self.assertEqual(metadata["origin"], "mollie_debug_service")

    def test_different_payload_gets_a_different_key(self):
        with _Harness4169() as h:
            with self.set_user("Administrator"):
                _create_4169(h, amount=30.0)
                _create_4169(h, amount=45.0)
                _create_4169(h, customer="cst_2", amount=30.0)
            keys = [sent[2] for sent in h.client.sent_4169]
            self.assertTrue(all(keys))
            self.assertEqual(len(set(keys)), 3)
            self.assertEqual(len(h.client.live_4169), 3)

    def test_retry_body_is_identical_so_mollie_would_not_400(self):
        with _Harness4169(lose_first_response=True) as h:
            with self.set_user("Administrator"):
                _create_4169(h)
                _create_4169(h)
            (_, body1, key1), (_, body2, key2) = h.client.sent_4169
            self.assertEqual(repr(body1), repr(body2))
            self.assertEqual(key1, key2)

    def test_same_key_with_a_different_body_is_refused_by_the_fake(self):
        # Control for the fake itself: without this the body-sensitivity above proves nothing.
        with _Harness4169() as h:
            h.client.create_subscription("cst_1", {"a": 1}, idempotency_key="k")
            with self.assertRaises(ValueError):
                h.client.create_subscription("cst_1", {"a": 2}, idempotency_key="k")
