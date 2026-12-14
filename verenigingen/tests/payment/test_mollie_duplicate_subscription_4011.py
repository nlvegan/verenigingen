"""
#4011: routes to a second live Mollie subscription for the same owner.

Maintainer rulings (2026-12-08, on the issue): a lookup that fails with a non-404 makes the member/dues
path and the unowned (donation-form) path REFUSE, retryably; the donation durable guard keeps its
documented fail-open; an orphan (a live subscription at Mollie that no local record references) is
refused and staff are alerted, never adopted.

Stub boundary: ``MollieSettings.get_mollie_client`` returns the fake SDK of the #3251 module, which
raises REAL ``mollie.api.error`` objects (``NotFoundError`` for 404, ``ResponseError.factory`` for 503).
Mollie HTTP is never called. Probe shortcuts, stated: ids and orphan subscriptions are seeded straight
into the fake (and ids onto rows with ``db.set_value``); the lock order is observed by recording
``frappe.db.sql`` / ``frappe.db.commit`` / the SDK create in one list, not from a second DB connection.

Run with:
    PYTHONPATH=<worktree> scripts/testing/run_without_credentials.sh test_site_N \\
        verenigingen.tests.payment.test_mollie_duplicate_subscription_4011
"""

from unittest.mock import patch

import frappe
from mollie.api.error import ResponseError

from verenigingen.tests.payment.test_mollie_customer_id_list_writers_3251 import (
    FakeMollieSdk,
    Writers3251Base,
    _real_not_found_3251,
)
from verenigingen.notification_registry import DEFAULT_COOLDOWN_MINUTES, NOTIFICATION_KEYS
from verenigingen.verenigingen_payments.mollie.exceptions import MolliePaymentError
from verenigingen.verenigingen_payments.mollie.services.complete_payment_service import (
    CompletePaymentService,
)
from verenigingen.verenigingen_payments.utils import payment_gateways as pg

ORPHAN_KEY_4011 = "mollie_orphan_subscription"
LOOKUP_TITLE_4011 = "Mollie Subscription Lookup Unavailable"


def _unavailable_4011():
    return ResponseError.factory({"status": 503, "title": "Service Unavailable", "detail": "try later"})


class Duplicate4011Base(Writers3251Base):
    def setUp(self):
        super().setUp()
        self.expectErrorLog(LOOKUP_TITLE_4011, "Mollie Customer Error", "Mollie Subscription Create")
        original = frappe.db.get_single_value("Mollie Settings", "enable_subscriptions")
        frappe.db.set_single_value("Mollie Settings", "enable_subscriptions", 1)
        self.addCleanup(frappe.db.set_single_value, "Mollie Settings", "enable_subscriptions", original)
        self.addCleanup(self._drop_alert_events_4011)
        # Probe shortcut, stated: the owner path rolls back when it refuses, which here would also erase
        # the harness's uncommitted Member/Donor fixtures and the stored ids this test set. The rollback
        # is not what is under test, so it is a no-op; the assertions read the row as the refusal left it.
        rollback = patch.object(frappe.db, "rollback")
        rollback.start()
        self.addCleanup(rollback.stop)

    def _drop_alert_events_4011(self):
        for name in frappe.get_all("Staff Alert Event", filters={"notification_key": ORPHAN_KEY_4011}, pluck="name"):
            frappe.db.delete("Staff Alert Event", {"name": name})

    def _alerts_4011(self, owner_name):
        return frappe.get_all(
            "Staff Alert Event",
            filters={"notification_key": ORPHAN_KEY_4011, "reference_name": ["like", f"%{owner_name}%"]},
            pluck="name",
        )

    def _owner_4011(self, customer_ids, subscription=None):
        member = self.members[0]
        self._set("Member", member.name, "mollie_customer_id", ", ".join(customer_ids))
        self._set("Member", member.name, "mollie_subscription_id", subscription)
        return member

    def _create_4011(self, member, amount="10.00", with_reference_metadata=True):
        customer_data = {
            "email": f"d4011.{frappe.generate_hash(length=6)}@example.com",
            "name": "D4011",
            "owner_doctype": "Member",
            "owner_name": member.name,
        }
        subscription_data = {
            "amount": {"value": amount, "currency": "EUR"},
            "interval": "1 month",
            "description": "d4011",
            "metadata": {"reference_doctype": "Member", "reference_docname": member.name},
        }
        if not with_reference_metadata:
            del subscription_data["metadata"]
        return CompletePaymentService().create_customer_subscription(customer_data, subscription_data)

    def _seed_4011(self, sdk, customer_id, member, status="active", docname=None, subscription_id=None):
        """A subscription that already lives at Mollie under ``customer_id`` (probe shortcut)."""
        subscription_id = subscription_id or f"sub_seed{frappe.generate_hash(length=8)}"
        subscriptions = sdk._customers[customer_id].subscriptions
        subscriptions.held.add(subscription_id)
        subscriptions.described[subscription_id] = (
            {"reference_doctype": "Member", "reference_docname": docname or member.name},
            status,
        )
        return subscription_id

    def _creates_4011(self, sdk):
        return [c for cust in sdk._customers.values() for c in cust.subscriptions.creates]

    def _assert_refused_and_untouched_4011(self, member, sdk, before_subscription):
        self.assertEqual(self._creates_4011(sdk), [], "a subscription was created despite the refusal")
        self.assertEqual(sdk.created, [], "a customer was created despite the refusal")
        self.assertEqual(
            frappe.db.get_value("Member", member.name, "mollie_subscription_id"),
            before_subscription,
            "the refused attempt changed the member's stored subscription",
        )


class TestOwnerLookupsFailClosed4011(Duplicate4011Base):
    def test_a_503_checking_the_stored_subscription_refuses_instead_of_creating_a_second(self):
        member = self._owner_4011([self.id_a], subscription=self.sub_id)
        sdk = self._sdk_3251({self.id_a: {self.sub_id}})
        # Only the single-subscription read fails: the later list would succeed, so this is the
        # lookup's own refusal and not the orphan check's.
        sdk._customers[self.id_a].fail_get = _unavailable_4011()
        with self.assertRaises(MolliePaymentError) as raised:
            self._create_4011(member)
        self.assertIn("try again", str(raised.exception).lower())
        self._assert_refused_and_untouched_4011(member, sdk, self.sub_id)

    def test_control_a_real_404_for_the_stored_subscription_still_provisions_a_new_one(self):
        member = self._owner_4011([self.id_a], subscription=self.sub_id)
        sdk = self._sdk_3251({self.id_a: set()})  # the stored id is genuinely gone: a real 404
        result = self._create_4011(member)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(len(self._creates_4011(sdk)), 1)
        self.assertEqual(frappe.db.get_value("Member", member.name, "mollie_subscription_id"), result["subscription_id"])

    def test_a_503_resolving_the_stored_customer_refuses_instead_of_creating_a_customer(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({self.id_a: set()})
        sdk.get_fail[self.id_a] = _unavailable_4011()
        with self.assertRaises(MolliePaymentError) as raised:
            self._create_4011(member)
        self.assertIn("try again", str(raised.exception).lower())
        self._assert_refused_and_untouched_4011(member, sdk, None)

    def test_a_503_on_the_second_listed_customer_also_refuses(self):
        # The first id is a real 404 (skipped); the second fails with a 503: not "no customer".
        member = self._owner_4011([self.id_a, self.id_b])
        sdk = self._sdk_3251({self.id_b: set()})
        sdk.get_fail[self.id_b] = _unavailable_4011()
        with self.assertRaises(MolliePaymentError):
            self._create_4011(member)
        self._assert_refused_and_untouched_4011(member, sdk, None)

    def test_control_a_real_404_resolving_the_customer_still_creates_one(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({})  # id_a unknown: a real 404
        result = self._create_4011(member)
        self.assertEqual(sdk.created, [result["customer_id"]])
        self.assertEqual(len(self._creates_4011(sdk)), 1)

    def test_a_failure_that_only_carries_status_404_is_not_a_404(self):
        member = self._owner_4011([self.id_a], subscription=self.sub_id)
        sdk = self._sdk_3251({self.id_a: {self.sub_id}})

        class LooksLike404(Exception):
            status = 404

        sdk._customers[self.id_a].fail_get = LooksLike404("look-alike")
        with self.assertRaises(MolliePaymentError):
            self._create_4011(member)
        self._assert_refused_and_untouched_4011(member, sdk, self.sub_id)


class TestOrphanRefused4011(Duplicate4011Base):
    def test_a_live_orphan_for_this_member_is_refused_and_finance_is_alerted(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({self.id_a: set()})
        orphan = self._seed_4011(sdk, self.id_a, member)
        with self.assertRaises(MolliePaymentError) as raised:
            self._create_4011(member)
        self.assertIn(orphan, str(raised.exception))
        self._assert_refused_and_untouched_4011(member, sdk, None)
        self.assertEqual(len(self._alerts_4011(member.name)), 1, "finance was not alerted exactly once")

    def test_a_retry_of_the_same_orphan_alerts_once_not_per_attempt(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({self.id_a: set()})
        self._seed_4011(sdk, self.id_a, member)
        for _ in range(3):
            with self.assertRaises(MolliePaymentError):
                self._create_4011(member)
        self.assertEqual(len(self._alerts_4011(member.name)), 1)

    def test_control_a_canceled_subscription_of_this_member_is_not_an_orphan(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({self.id_a: set()})
        self._seed_4011(sdk, self.id_a, member, status="canceled")
        result = self._create_4011(member)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(self._alerts_4011(member.name), [])

    def test_control_a_live_subscription_of_another_member_is_not_this_members_orphan(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({self.id_a: set()})
        self._seed_4011(sdk, self.id_a, member, docname=self.members[1].name)
        result = self._create_4011(member)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(self._alerts_4011(member.name), [])

    def test_control_the_members_own_stored_suspended_subscription_is_not_an_orphan(self):
        member = self._owner_4011([self.id_a], subscription=self.sub_id)
        sdk = self._sdk_3251({self.id_a: set()})
        self._seed_4011(sdk, self.id_a, member, status="suspended", subscription_id=self.sub_id)
        result = self._create_4011(member)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(self._alerts_4011(member.name), [])

    def test_a_503_listing_the_customers_subscriptions_refuses(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({self.id_a: set()})
        sdk.fail_customer(self.id_a, "Service Unavailable")
        with self.assertRaises(MolliePaymentError) as raised:
            self._create_4011(member)
        self.assertIn("try again", str(raised.exception).lower())
        self._assert_refused_and_untouched_4011(member, sdk, None)


class TestOwnerStampsItsOwnReference4011(Duplicate4011Base):
    """The orphan fingerprint must not depend on the caller remembering to send it (#4011 F4)."""

    def test_the_create_carries_the_owner_reference_even_when_the_caller_sent_none(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({self.id_a: set()})
        self._create_4011(member, with_reference_metadata=False)
        (sent, _key) = self._creates_4011(sdk)[0]
        self.assertEqual(sent["metadata"]["reference_doctype"], "Member")
        self.assertEqual(sent["metadata"]["reference_docname"], member.name)


class TestOrphanAlertVolume4011(Duplicate4011Base):
    """A refused retry must not re-notify every recipient (#4011 F3): one notification per owner per cooldown (the registry default, 60 minutes)."""

    def setUp(self):
        super().setUp()
        from verenigingen.tests.fixtures.singleton_backup import committing_singleton_backup

        backup = committing_singleton_backup("Verenigingen Email Configuration")
        backup.__enter__()
        # LIFO: the restore (which commits) runs after the deletions registered below.
        self.addCleanup(backup.__exit__, None, None, None)
        self.recipient_4011 = frappe.get_doc(
            {
                "doctype": "User",
                "email": f"orph4011-{frappe.generate_hash(length=6)}@example.com",
                "first_name": "Orph4011",
                "enabled": 1,
                "send_welcome_email": 0,
                "roles": [{"role": "Verenigingen Administrator"}],
            }
        ).insert()
        self.addCleanup(frappe.delete_doc, "User", self.recipient_4011.name, force=True)
        self.addCleanup(frappe.db.delete, "Notification Log", {"for_user": self.recipient_4011.name})
        config = frappe.get_single("Verenigingen Email Configuration")
        config.notification_types = []
        config.append(
            "notification_types",
            {
                "notification_key": ORPHAN_KEY_4011,
                "label": ORPHAN_KEY_4011,
                "category": "Payment",
                "recipient_policy": "Fixed",
                "fixed_recipients": self.recipient_4011.name,
                "enabled": 1,
                # The row the seeder writes for this key: the registry default, no ruling for more.
                "cooldown_minutes": DEFAULT_COOLDOWN_MINUTES,
            },
        )
        config.save()

    def _notifications_4011(self, member):
        return frappe.db.count(
            "Notification Log",
            {"for_user": self.recipient_4011.name, "document_type": "Member", "document_name": member.name},
        )

    def _clear_cooldown_4011(self, member):
        from verenigingen.services.communication.email_configuration_service import (
            get_email_configuration_service,
        )

        get_email_configuration_service().clear_cooldown(ORPHAN_KEY_4011, member.name)

    def test_three_refused_retries_notify_the_recipient_once(self):
        member = self._owner_4011([self.id_a])
        self._clear_cooldown_4011(member)
        self.addCleanup(self._clear_cooldown_4011, member)
        sdk = self._sdk_3251({self.id_a: set()})
        self._seed_4011(sdk, self.id_a, member)
        for _ in range(3):
            with self.assertRaises(MolliePaymentError):
                self._create_4011(member)
        self.assertEqual(self._notifications_4011(member), 1)

    def test_control_a_different_owner_is_notified_separately(self):
        first, second = self.members[0], self.members[1]
        for owner in (first, second):
            self._clear_cooldown_4011(owner)
            self.addCleanup(self._clear_cooldown_4011, owner)
        sdk = self._sdk_3251({self.id_a: set(), self.id_b: set()})
        for owner, customer in ((first, self.id_a), (second, self.id_b)):
            self._set("Member", owner.name, "mollie_customer_id", customer)
            self._set("Member", owner.name, "mollie_subscription_id", None)
            self._seed_4011(sdk, customer, owner)
            with self.assertRaises(MolliePaymentError):
                self._create_4011(owner)
        self.assertEqual(self._notifications_4011(first), 1)
        self.assertEqual(self._notifications_4011(second), 1)

    def test_the_registry_gives_the_key_the_default_cooldown_and_the_seeder_writes_it(self):
        """No ruling exists for a longer window (#1999 pins every unruled key at 60), and a key with no
        row reads a cooldown of 0, so the migrate/install seeder must create the row."""
        from verenigingen.setup.notification_registry_setup import ensure_notification_registry_rows

        self.assertNotIn("cooldown_minutes", NOTIFICATION_KEYS[ORPHAN_KEY_4011])
        config = frappe.get_single("Verenigingen Email Configuration")
        config.notification_types = []
        config.save()
        ensure_notification_registry_rows()
        rows = {
            r.notification_key: r
            for r in frappe.get_single("Verenigingen Email Configuration").notification_types
        }
        self.assertEqual(rows[ORPHAN_KEY_4011].cooldown_minutes, DEFAULT_COOLDOWN_MINUTES)
        self.assertTrue(rows[ORPHAN_KEY_4011].enabled)

    def test_an_alert_that_reached_nobody_does_not_start_the_cooldown(self):
        """The only recipient is disabled, so notify_administrators returns without raising and
        without reaching anyone. The retry must try again once the recipient is back."""
        member = self._owner_4011([self.id_a])
        self._clear_cooldown_4011(member)
        self.addCleanup(self._clear_cooldown_4011, member)
        sdk = self._sdk_3251({self.id_a: set()})
        self._seed_4011(sdk, self.id_a, member)
        self._set("User", self.recipient_4011.name, "enabled", 0)
        with self.assertRaises(MolliePaymentError):
            self._create_4011(member)
        self.assertEqual(self._notifications_4011(member), 0)
        self._set("User", self.recipient_4011.name, "enabled", 1)
        with self.assertRaises(MolliePaymentError):
            self._create_4011(member)
        self.assertEqual(self._notifications_4011(member), 1)


class TestIdempotencyKey4011(Duplicate4011Base):
    def _key_of_last_create(self, sdk):
        return self._creates_4011(sdk)[-1][1]

    def test_the_create_carries_a_non_empty_key(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({self.id_a: set()})
        self._create_4011(member)
        self.assertTrue(self._key_of_last_create(sdk))

    def test_the_same_state_and_payload_give_the_same_key_and_another_payload_another_key(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({self.id_a: set()})
        first = self._create_4011(member)
        key_first = self._key_of_last_create(sdk)
        # Lost-response replay: the subscription the first create made is gone from view, the row is empty.
        sdk._customers[self.id_a].subscriptions.held.discard(first["subscription_id"])
        self._set("Member", member.name, "mollie_subscription_id", None)
        self._create_4011(member)
        self.assertEqual(self._key_of_last_create(sdk), key_first)
        sdk._customers[self.id_a].subscriptions.held.clear()
        self._set("Member", member.name, "mollie_subscription_id", None)
        self._create_4011(member, amount="11.00")
        self.assertNotEqual(self._key_of_last_create(sdk), key_first)

    def test_a_resubscribe_after_a_cancel_gets_a_fresh_key_not_the_cancelled_subscription(self):
        member = self._owner_4011([self.id_a])
        sdk = self._sdk_3251({self.id_a: set()})
        first = self._create_4011(member)
        key_first = self._key_of_last_create(sdk)
        subscriptions = sdk._customers[self.id_a].subscriptions
        subscriptions.described[first["subscription_id"]] = ({}, "canceled")  # cancelled, still listed
        self._set("Member", member.name, "subscription_status", "canceled")
        second = self._create_4011(member)
        self.assertNotEqual(self._key_of_last_create(sdk), key_first)
        self.assertNotEqual(second["subscription_id"], first["subscription_id"])


class TestUnownedPath4011(Duplicate4011Base):
    def _donor_data_4011(self, donor):
        return {
            "email": frappe.db.get_value("Donor", donor.name, "donor_email"),
            "name": "D4011",
        }

    def _unowned_4011(self, donor):
        subscription_data = {"amount": {"value": "5.00", "currency": "EUR"}, "interval": "1 month", "description": "d"}
        return CompletePaymentService().create_customer_subscription(self._donor_data_4011(donor), subscription_data)

    def test_a_double_submit_returns_the_one_subscription_not_two(self):
        donor = self.donors[0]
        self._set("Donor", donor.name, "mollie_customer_id", self.id_a)
        sdk = self._sdk_3251({self.id_a: set()})
        first = self._unowned_4011(donor)
        second = self._unowned_4011(donor)
        self.assertEqual(first["subscription_id"], second["subscription_id"])
        self.assertEqual(len(sdk._customers[self.id_a].subscriptions.held), 1)

    def test_the_donor_row_stays_locked_from_the_check_through_the_create(self):
        """A spy on the real lock helper, plus a commit watcher armed right after it, give the order
        lock -> create -> commit. A commit between the lock and the create would release the lock."""
        donor = self.donors[0]
        self._set("Donor", donor.name, "mollie_customer_id", self.id_a)
        sdk = self._sdk_3251({self.id_a: set()})
        events = []
        real_lock = CompletePaymentService._lock_donor_for_email

        def spying_lock(service, email):
            real_lock(service, email)
            events.append("lock")
            frappe.db.after_commit.add(lambda: events.append("commit"))

        subscriptions = sdk._customers[self.id_a].subscriptions
        real_create = subscriptions.create

        def recording_create(*args, **kwargs):
            events.append("create")
            return real_create(*args, **kwargs)

        subscriptions.create = recording_create
        # Spy, not a stub: the real helper runs and takes the real FOR UPDATE.
        with patch.object(CompletePaymentService, "_lock_donor_for_email", spying_lock):
            self._unowned_4011(donor)
        self.assertEqual(events, ["lock", "create", "commit"])

    def test_a_first_time_donor_double_submit_makes_one_customer_and_one_subscription(self):
        sdk = self._sdk_3251({})
        email = f"first4011.{frappe.generate_hash(length=8)}@example.com"
        self.assertFalse(frappe.db.exists("Donor", {"donor_email": email}), "the control needs NO Donor")
        subscription_data = {"amount": {"value": "5.00", "currency": "EUR"}, "interval": "1 month", "description": "d"}
        results = [
            CompletePaymentService().create_customer_subscription(
                {"email": email, "name": "First Timer"}, dict(subscription_data)
            )
            for _ in range(2)
        ]
        self.assertEqual(results[0]["subscription_id"], results[1]["subscription_id"])
        self.assertEqual(len(sdk.created), 1, "a second Mollie customer was created for the same e-mail")
        held = {sid for cust in sdk._customers.values() for sid in cust.subscriptions.held}
        self.assertEqual(len(held), 1, "a second subscription was created")

    def test_a_first_time_donor_create_runs_inside_a_named_lock(self):
        """A spy around the real advisory lock: acquire -> create -> release, in that order."""
        from contextlib import contextmanager

        from verenigingen.utils import db_advisory_lock
        from verenigingen.verenigingen_payments.mollie.services import complete_payment_service as service_module

        sdk = self._sdk_3251({})
        events = []
        real_lock = db_advisory_lock.advisory_lock_with_backend

        @contextmanager
        def spying_lock(name, **kwargs):
            with real_lock(name, **kwargs) as acquired:
                events.append("acquired")
                yield acquired
            events.append("released")

        real_create = sdk.create

        def recording_create(*args, **kwargs):
            events.append("customer_create")
            return real_create(*args, **kwargs)

        sdk.create = recording_create
        email = f"lock4011.{frappe.generate_hash(length=8)}@example.com"
        subscription_data = {"amount": {"value": "5.00", "currency": "EUR"}, "interval": "1 month", "description": "d"}
        with patch.object(service_module, "advisory_lock_with_backend", spying_lock):
            CompletePaymentService().create_customer_subscription({"email": email, "name": "L"}, subscription_data)
        self.assertEqual(events, ["acquired", "customer_create", "released"])

    def test_the_lock_name_is_scoped_to_the_site_and_fits_mariadb(self):
        """GET_LOCK names are server-wide: the same e-mail on two sites must not share a lock."""
        email = "same4011@example.com"
        original = frappe.local.site
        try:
            frappe.local.site = "site-one.example"
            first = CompletePaymentService._unowned_lock_name(email)
            frappe.local.site = "site-two.example"
            second = CompletePaymentService._unowned_lock_name(email)
            same_site_other_case = CompletePaymentService._unowned_lock_name(email.upper())
        finally:
            frappe.local.site = original
        self.assertNotEqual(first, second)
        self.assertEqual(second, same_site_other_case)
        self.assertLessEqual(len(first), 64)

    def test_control_two_different_first_time_donors_get_their_own_customers(self):
        sdk = self._sdk_3251({})
        subscription_data = {"amount": {"value": "5.00", "currency": "EUR"}, "interval": "1 month", "description": "d"}
        for name in ("one", "two"):
            email = f"{name}4011.{frappe.generate_hash(length=8)}@example.com"
            CompletePaymentService().create_customer_subscription(
                {"email": email, "name": name}, dict(subscription_data)
            )
        self.assertEqual(len(sdk.created), 2)

    def test_a_503_resolving_the_donors_customer_refuses_instead_of_creating_a_customer(self):
        donor = self.donors[0]
        self._set("Donor", donor.name, "mollie_customer_id", self.id_a)
        sdk = self._sdk_3251({self.id_a: set()})
        sdk.get_fail[self.id_a] = _unavailable_4011()
        with self.assertRaises(MolliePaymentError):
            self._unowned_4011(donor)
        self.assertEqual(sdk.created, [])
        self.assertEqual(self._creates_4011(sdk), [])

    def test_control_a_real_404_for_the_donors_customer_still_creates_one(self):
        donor = self.donors[0]
        self._set("Donor", donor.name, "mollie_customer_id", self.id_a)
        sdk = self._sdk_3251({})
        result = self._unowned_4011(donor)
        self.assertEqual(sdk.created, [result["customer_id"]])

    def test_a_replayed_key_that_returns_a_cancelled_subscription_is_refused(self):
        donor = self.donors[0]
        self._set("Donor", donor.name, "mollie_customer_id", self.id_a)
        sdk = self._sdk_3251({self.id_a: set()})
        first = self._unowned_4011(donor)
        sdk._customers[self.id_a].subscriptions.described[first["subscription_id"]] = ({}, "canceled")
        with self.assertRaises(MolliePaymentError):
            self._unowned_4011(donor)


class TestDonationGuardKeepsFailingOpen4011(Duplicate4011Base):
    """Ruling 1: the donation durable guard stays fail-open on a 503 (a first-time donor is not blocked)."""

    def test_a_503_listing_subscriptions_returns_none_and_logs(self):
        sdk = self._sdk_3251({self.id_a: set()})
        sdk.fail_customer(self.id_a, "Service Unavailable")
        customer = sdk.customers.get(self.id_a)
        with self.assertErrorLog("Donation Guard 4011"):
            found = pg._find_subscription_for_payment(customer, "tr_x", "Donation Guard 4011")
        self.assertIsNone(found)

    def test_control_a_live_match_is_still_adopted(self):
        sdk = self._sdk_3251({self.id_a: set()})
        subscriptions = sdk._customers[self.id_a].subscriptions
        subscriptions.held.add("sub_live4011")
        subscriptions.described["sub_live4011"] = ({"payment_id": "tr_x"}, "active")
        found = pg._find_subscription_for_payment(sdk.customers.get(self.id_a), "tr_x", "Donation Guard 4011")
        self.assertEqual(found.id, "sub_live4011")
