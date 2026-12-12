"""
#4115: the amendment swap's replacement subscription (``_create_replacement_subscription``) was created
with no idempotency key, no orphan check and no fail-closed lookup, so a retry after an ambiguous failure
made a second live subscription for the member. Stacked on #4011, whose guards it now shares.

Real flow: ``MollieSubscriptionSyncService.sync_subscription_for_amendment`` on a real Member, Membership
and Contribution Amendment Request (an interval change, so the replacement path). Stub boundary: the
Mollie SDK below ``MollieClient`` (a stateful fake that lists, replays a reused Idempotency-Key and
cancels, raising real ``mollie.api.error`` objects). Mollie HTTP is never called.

Probe shortcuts, stated: the lost response is injected in the fake's ``create`` (it stores the
subscription, then raises); the failed local write is injected by making ``Document.db_set`` raise for
``mollie_subscription_id``; the member's ids are put on the row with ``db.set_value``.

Run with:
    PYTHONPATH=<worktree> scripts/testing/run_without_credentials.sh test_site_N \\
        verenigingen.tests.payment.test_mollie_replacement_subscription_4115
"""

from unittest.mock import patch

import frappe
from frappe.model.document import Document
from mollie.api.error import ResponseError

from verenigingen.tests.payment.test_mollie_amendment_subscription_sync import (
    _FakeMandates,
    _FakeSubscription,
    _make_mollie_client,
)
from verenigingen.tests.payment.test_mollie_customer_id_list_writers_3251 import _real_not_found_3251
from verenigingen.tests.payment.test_mollie_duplicate_subscription_4011 import (
    LOOKUP_TITLE_4011,
    ORPHAN_KEY_4011,
    Duplicate4011Base,
)
from verenigingen.tests.support.mollie_fake_list_page import FakeListPage
from verenigingen.verenigingen_payments.mollie.services.mollie_subscription_sync_service import (
    MollieSubscriptionSyncService,
)

OLD_ID_4115 = "sub_OLD4115"
CUSTOMER_4115 = "cst_4115"


class _Subscriptions4115:
    def __init__(self, sdk):
        self._sdk = sdk

    def list(self, **params):
        if self._sdk.fail_list:
            raise self._sdk.fail_list
        self._sdk.list_calls += 1
        hidden = set(self._sdk.hidden_from_list)
        if self._sdk.list_calls == 1:
            hidden |= self._sdk.hidden_from_first_list
        return FakeListPage(s for sid, s in self._sdk.subs.items() if sid not in hidden)

    def get(self, subscription_id):
        if subscription_id not in self._sdk.subs:
            raise _real_not_found_3251(subscription_id)
        return self._sdk.subs[subscription_id]

    def create(self, data=None, idempotency_key="", **params):
        sdk = self._sdk
        sdk.creates.append((dict(data or {}), idempotency_key))
        if sdk.fail_create:
            raise sdk.fail_create
        if idempotency_key and idempotency_key in sdk.keys:  # Mollie replays the first answer for a key
            return sdk.subs[sdk.keys[idempotency_key]]
        created = _FakeSubscription(
            subscription_id=f"sub_new{frappe.generate_hash(length=8)}",
            interval=(data or {}).get("interval", "1 month"),
            mandate_id=(data or {}).get("mandateId"),
        )
        created.metadata = dict((data or {}).get("metadata") or {})
        sdk.subs[created.id] = created
        if idempotency_key:
            sdk.keys[idempotency_key] = created.id
        if sdk.lose_response_once:
            sdk.lose_response_once = False
            if sdk.break_list_after_loss:
                sdk.fail_list = ResponseError.factory({"status": 503, "title": "Unavailable", "detail": "later"})
            raise TimeoutError("the answer to the create was lost")
        return created

    def delete(self, subscription_id):
        self.get(subscription_id).status = "canceled"
        self._sdk.deleted.append(subscription_id)
        return self._sdk.subs[subscription_id]


class _Customer4115:
    def __init__(self, sdk):
        self.subscriptions = _Subscriptions4115(sdk)
        self.mandates = _FakeMandates()


class _Sdk4115:
    """The live subscription being replaced is 3-monthly, so a monthly amendment takes the swap path."""

    def __init__(self):
        old = _FakeSubscription(subscription_id=OLD_ID_4115, interval="3 months", mandate_id="mdt_LIVE")
        old.metadata = {"reference_doctype": "Member", "reference_docname": "stamped by the test"}
        self.subs = {OLD_ID_4115: old}
        self.creates, self.deleted, self.keys = [], [], {}
        self.fail_list, self.lose_response_once, self.hidden_from_list = None, False, set()
        self.fail_create, self.break_list_after_loss = None, False
        self.list_calls, self.hidden_from_first_list = 0, set()
        self.customers = self

    def get(self, customer_id):
        return _Customer4115(self)

    def live_ids(self):
        return [sid for sid, s in self.subs.items() if s.status not in ("canceled", "completed")]


class ReplacementSubscription4115Base(Duplicate4011Base):
    def setUp(self):
        super().setUp()
        self.expectErrorLog(
            "Mollie Client", "Mollie Subscription Member Update Failure", "Mollie Subscription Amount Mismatch"
        )
        self.member = self.members[0]
        self._set("Member", self.member.name, "mollie_customer_id", CUSTOMER_4115)
        self._set("Member", self.member.name, "mollie_subscription_id", OLD_ID_4115)
        self.membership = self.create_test_membership(member_name=self.member.name)
        # Membership.on_submit makes an ANNUAL schedule; the amendment keeps "Monthly" so the new
        # interval ("1 month") differs from the live "3 months" and the replacement path runs.
        for name in frappe.get_all(
            "Membership Dues Schedule", filters={"member": self.member.name, "status": "Active"}, pluck="name"
        ):
            frappe.db.set_value("Membership Dues Schedule", name, "billing_frequency", "Monthly", update_modified=False)
        self.amendment_name = f"CAR-4115-{frappe.generate_hash(length=6)}"
        self.sdk = _Sdk4115()
        self.sdk.subs[OLD_ID_4115].metadata["reference_docname"] = self.member.name

    def _swap_4115(self):
        service = MollieSubscriptionSyncService(client=_make_mollie_client(self.sdk))
        amendment = frappe.get_doc(
            {
                "doctype": "Contribution Amendment Request",
                "membership": self.membership.name,
                "member": self.member.name,
                "amendment_type": "Fee Change",
                "requested_amount": 26.5,
                "status": "Applied",
            }
        )
        amendment.name = self.amendment_name  # not inserted: the sync only reads it, for the metadata
        return service.sync_subscription_for_amendment(amendment)

    def _stored_4115(self):
        return frappe.db.get_value("Member", self.member.name, "mollie_subscription_id")

    def _fail_member_write_4115(self):
        real = Document.db_set

        def failing(doc, fieldname=None, *args, **kwargs):
            if fieldname == "mollie_subscription_id":
                raise RuntimeError("the local write failed")
            return real(doc, fieldname, *args, **kwargs)

        return patch.object(Document, "db_set", failing)


class TestReplacementIsGuarded4115(ReplacementSubscription4115Base):
    def test_control_a_normal_amendment_creates_its_replacement_and_cancels_the_old_one(self):
        result = self._swap_4115()
        self.assertIn(result["status"], ("success", "warning"), result)
        self.assertEqual(len(self.sdk.creates), 1)
        self.assertEqual(self.sdk.deleted, [OLD_ID_4115])
        self.assertEqual(self._stored_4115(), result["subscription_id"])
        self.assertEqual(self.sdk.live_ids(), [result["subscription_id"]])

    def test_the_replacement_carries_the_owner_reference_and_its_own_metadata(self):
        self._swap_4115()
        metadata = self.sdk.creates[0][0]["metadata"]
        self.assertEqual(metadata["reference_doctype"], "Member")
        self.assertEqual(metadata["reference_docname"], self.member.name)
        self.assertEqual(metadata["previous_subscription_id"], OLD_ID_4115)
        self.assertEqual(metadata["member_id"], self.member.name)
        self.assertEqual(metadata["amendment_id"], self.amendment_name)

    def test_a_retry_after_a_lost_response_creates_no_second_replacement(self):
        self.sdk.lose_response_once = True
        first = self._swap_4115()
        self.assertEqual(first["status"], "error", first)
        self.assertEqual(len(self.sdk.creates), 1, "fixture precondition: the first create reached Mollie")
        self.assertEqual(len(self._alerts_4011(self.member.name)), 1, "finance learned nothing before a retry")
        self.assertIn("a finance alert was raised", first["message"])
        self.assertNotIn("Original subscription unchanged", first["message"])
        second = self._swap_4115()
        self.assertEqual(second["status"], "error", second)
        self.assertEqual(len(self.sdk.creates), 1, "the retry created a second replacement")
        self.assertEqual(self.sdk.deleted, [], "the old subscription was cancelled behind an orphan")
        self.assertEqual(self._stored_4115(), OLD_ID_4115)
        self.assertEqual(len(self._alerts_4011(self.member.name)), 1, "finance was not alerted exactly once")
        self.assertEqual(len(self.sdk.live_ids()), 2, "the orphan was adopted or cancelled automatically")

    def test_control_a_definite_refusal_by_mollie_gives_no_orphan_alert_and_keeps_the_text(self):
        # A live subscription of this swap that the first list (the orphan check) did not show yet: if
        # the 422 were treated as ambiguous, the follow-up list would find it and alert. A real 422 must not.
        late = _FakeSubscription(subscription_id="sub_late4115")
        late.metadata = {
            "reference_doctype": "Member",
            "reference_docname": self.member.name,
            "amendment_id": self.amendment_name,
        }
        self.sdk.subs["sub_late4115"] = late
        self.sdk.hidden_from_first_list.add("sub_late4115")
        self.sdk.fail_create = ResponseError.factory({"status": 422, "title": "Unprocessable", "detail": "no"})
        result = self._swap_4115()
        self.assertEqual(result["status"], "error", result)
        self.assertEqual(len(self.sdk.creates), 1)
        self.assertEqual(self._alerts_4011(self.member.name), [])
        self.assertIn("Original subscription unchanged", result["message"])
        self.assertNotIn("a finance alert was raised", result["message"])

    def test_a_lost_response_whose_check_also_fails_says_it_cannot_tell(self):
        self.sdk.lose_response_once = True
        self.sdk.break_list_after_loss = True
        result = self._swap_4115()
        self.assertEqual(result["status"], "error", result)
        self.assertIn("may exist", result["message"])
        self.assertNotIn("Original subscription unchanged", result["message"])
        self.assertEqual(self._alerts_4011(self.member.name), [], "nobody was told, yet the text claims it")

    def test_a_retry_after_a_failed_local_write_creates_no_second_replacement(self):
        with self._fail_member_write_4115():
            first = self._swap_4115()
        self.assertEqual(first["status"], "error", first)
        self.assertEqual(self.sdk.deleted, [OLD_ID_4115], "fixture precondition: the swap itself completed")
        self.assertEqual(self._stored_4115(), OLD_ID_4115, "fixture precondition: the local write was lost")
        second = self._swap_4115()
        self.assertEqual(second["status"], "error", second)
        self.assertEqual(len(self.sdk.creates), 1, "the retry created a second live replacement")
        self.assertEqual(len(self.sdk.live_ids()), 1)
        self.assertEqual(len(self._alerts_4011(self.member.name)), 1)

    def test_a_lookup_that_fails_with_a_non_404_refuses_and_stays_retryable(self):
        self.sdk.fail_list = ResponseError.factory({"status": 503, "title": "Unavailable", "detail": "later"})
        result = self._swap_4115()
        self.assertEqual(result["status"], "error", result)
        self.assertIn("try again", result["message"].lower())
        self.assertEqual(self.sdk.creates, [], "a replacement was created although the lookup failed")
        self.assertEqual(self.sdk.deleted, [])
        self.sdk.fail_list = None
        retried = self._swap_4115()
        self.assertIn(retried["status"], ("success", "warning"), retried)
        self.assertEqual(len(self.sdk.creates), 1)

    def test_control_another_members_live_subscription_and_a_cancelled_own_one_are_not_orphans(self):
        for sub_id, docname, status in (
            ("sub_other4115", "SOMEONE-ELSE", "active"),
            ("sub_cancelled4115", self.member.name, "canceled"),
        ):
            other = _FakeSubscription(subscription_id=sub_id, status=status)
            other.metadata = {"reference_doctype": "Member", "reference_docname": docname}
            self.sdk.subs[sub_id] = other
        result = self._swap_4115()
        self.assertIn(result["status"], ("success", "warning"), result)
        self.assertEqual(len(self.sdk.creates), 1)

    def test_the_key_is_stable_for_a_repeat_of_the_same_swap_and_differs_for_another(self):
        # The orphan check normally answers first; hide the first create from the list (a list that has
        # not caught up yet) so the repeat reaches Mollie and only the key stands between it and a duplicate.
        service = MollieSubscriptionSyncService(client=_make_mollie_client(self.sdk))
        member = frappe.get_doc("Member", self.member.name)
        args = dict(
            member=member,
            amount=10,
            interval="1 month",
            start_date="2027-01-01",
            amendment_name="AMEND-A",
            previous_subscription_id=OLD_ID_4115,
        )
        self.sdk.hidden_from_list.add(OLD_ID_4115)
        first = service._create_replacement_subscription(**args)
        self.sdk.hidden_from_list.add(first.id)
        repeat = service._create_replacement_subscription(**args)
        self.assertEqual(repeat.id, first.id, "a repeat of the same swap was a brand-new create")
        self.assertTrue(self.sdk.creates[0][1])
        self.assertEqual(self.sdk.creates[0][1], self.sdk.creates[1][1])
        another_amendment = service._create_replacement_subscription(**{**args, "amendment_name": "AMEND-B"})
        self.sdk.hidden_from_list.add(another_amendment.id)
        another_previous = service._create_replacement_subscription(
            **{**args, "previous_subscription_id": "sub_OTHER"}
        )
        keys = [key for _, key in self.sdk.creates]
        self.assertEqual(len({keys[0], keys[2], keys[3]}), 3, "the key ignores the amendment or previous id")
        self.assertNotEqual(another_amendment.id, first.id)
        self.assertNotEqual(another_previous.id, first.id)
