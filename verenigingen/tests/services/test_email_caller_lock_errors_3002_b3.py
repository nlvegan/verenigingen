"""#3002 batch 3: callers of EmailService must not swallow a 1213/1205 in their own ``except Exception``.

Same rule and method as batches 1 and 2: one uniform ``except NON_RESUMABLE_DB_ERRORS: raise`` ahead of the
broad handler, ordinary errors keep today's handling. Batch 3 also guards the OUTER frames: a guard at the
sender is dead when a broad handler one or more frames up swallows the re-raised error again.

Faults are injected at the DRIVER (``frappe.db._cursor.execute`` raises ``OperationalError``) on the first
query the real ``EmailService`` issues (template SELECT / Email Queue INSERT), so every swallow layer between
the cursor and the entry point is live. ``state["hits"]`` proves the query ran. Control: an ordinary error
(1064) at the same query is still swallowed.

Live cases go through the OUTERMOST entry point of four chains:
  * ``process_agreement_form`` (whitelisted endpoint) -> confirmation sender
  * ``submit_contact_request`` (portal endpoint) -> secure insert -> ``after_insert`` -> ``notify_staff``
  * ``sync_member_subscriptions`` (whitelisted endpoint) -> status update -> change handler -> notifier
  * ``send_test_email`` (whitelisted endpoint, sender and entry are one frame)
plus ``PaymentAlertService.send_overpayment_alert`` (its real outermost frame is the ING webhook, whose
handler turns every exception into HTTP 500 by design).

Stated stubs: the recipient resolvers return a fixed recipient; the agreement-form steps before the
confirmation (rate limit, validation, donor lookup, agreement insert) are stubbed because the confirmation
is the frame under test (probe shortcut: the agreement is a SimpleNamespace); the Mollie subscription
service calls are stubbed (no network), and the member's ``subscription_status`` / ``mollie_customer_id``
are written with ``db.set_value`` to stand in for a synced member (probe shortcut).
"""

import ast
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import frappe

from verenigingen.tests.support.non_resumable_ast import (
    catches_bare_exception,
    reraises_non_resumable,
    reraises_unconditionally,
)
from verenigingen.tests.utils.base import VereningingenTestCase

TEMPLATE_SELECT_B3 = "from `tabemail template`"  # first query of send_templated_email
QUEUE_INSERT_B3 = "into `tabemail queue`"  # send_simple_email
EMAIL_SEND_NAMES_B3 = {"send_templated_email", "send_simple_email", "send_notification"}


@contextmanager
def _driver_error_on_3002_b3(fragment, code):
    cursor = frappe.db._cursor
    real_execute = cursor.execute
    state = {"hits": 0}

    def execute(query, *args, **kwargs):
        if fragment in (str(query) + " " + str(args)).lower():
            state["hits"] += 1
            raise frappe.db.OperationalError(code, f"injected {code}")
        return real_execute(query, *args, **kwargs)

    with mock.patch.object(cursor, "execute", execute):
        yield state


class TestEmailCallerLockErrors3002B3(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        from verenigingen.services.communication.email_service import EmailService

        self._account = mock.patch.object(EmailService, "_has_active_email_account", return_value=True)
        self._account.start()
        self.addCleanup(self._account.stop)
        self._commit = mock.patch.object(frappe.db, "commit")
        self.commit_mock = self._commit.start()
        self.addCleanup(self._commit.stop)

    def _assert_deadlock_propagates(self, call, fragment):
        with _driver_error_on_3002_b3(fragment, 1213) as state:
            with self.assertRaises(frappe.QueryDeadlockError):
                call()
        self.assertGreaterEqual(state["hits"], 1, "the injected query never ran")
        self.commit_mock.assert_not_called()

    def _assert_lock_timeout_propagates(self, call, method):
        """EmailService returns a failure for 1205 (#2996), so a 1205 only reaches a caller's handler from
        the caller's own work inside its ``try``. Modelled by raising the mapped QueryTimeoutError at the
        EmailService boundary (stub, stated)."""
        from verenigingen.services.communication.email_service import EmailService

        with mock.patch.object(EmailService, method, side_effect=frappe.QueryTimeoutError("1205")):
            with self.assertRaises(frappe.QueryTimeoutError):
                call()
        self.commit_mock.assert_not_called()

    def _assert_ordinary_swallowed(self, call, fragment):
        with _driver_error_on_3002_b3(fragment, 1064) as state:
            result = call()  # must not raise
        self.assertGreaterEqual(state["hits"], 1, "the injected query never ran")
        return result

    def _stub(self, target, **kwargs):
        patcher = mock.patch(target, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- agreement form endpoint -> submission confirmation ------------------------------

    def _agreement_form_call(self):
        from verenigingen.verenigingen.web_form.periodic_donation_agreement_form import (
            periodic_donation_agreement_form as mod,
        )

        donor = self.create_test_donor()
        agreement = SimpleNamespace(
            name="PDA-3002-UNSAVED",
            donor=donor.name,
            agreement_number="PDA-3002",
            annual_amount=120,
            payment_frequency="Monthly",
            payment_amount=10,
            start_date=frappe.utils.today(),
            end_date=None,
            agreement_type="Periodic",
            anbi_eligible=1,
        )
        base = "verenigingen.verenigingen.web_form.periodic_donation_agreement_form.periodic_donation_agreement_form"
        self._stub(f"{base}.check_rate_limit")
        self._stub(f"{base}.increment_rate_limit")
        self._stub(f"{base}.validate_agreement_form_data")
        self._stub(f"{base}.get_or_create_donor_for_user", return_value={"name": donor.name})
        self._stub(f"{base}.create_agreement_from_form", return_value=agreement)
        return lambda: mod.process_agreement_form({"anbi_tax_consent": 0})

    def test_agreement_form_propagates_deadlock_and_lock_timeout(self):
        call = self._agreement_form_call()
        self._assert_deadlock_propagates(call, QUEUE_INSERT_B3)
        self._assert_lock_timeout_propagates(call, "send_simple_email")

    def test_agreement_form_still_swallows_an_ordinary_error(self):
        result = self._assert_ordinary_swallowed(self._agreement_form_call(), QUEUE_INSERT_B3)
        self.assertTrue(result["success"])

    # --- member contact request portal endpoint -> after_insert -> notify_staff ----------

    def _contact_request_call(self):
        from verenigingen.templates.pages import contact_request as page
        from verenigingen.verenigingen.doctype.member_contact_request.member_contact_request import (
            MemberContactRequest,
        )

        member = self.create_test_member(
            first_name="Contact",
            last_name="Three" + frappe.generate_hash(length=6),
            email=f"contact-3002-{frappe.generate_hash(length=6)}@example.org",
            contact_number="+31611111113",
        )
        # probe shortcut: the controller only accepts an Active member
        frappe.db.set_value("Member", member.name, "membership_status", "Active")
        patcher = mock.patch.object(
            MemberContactRequest, "get_notification_recipients", return_value=["c3002@test.invalid"]
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self._stub(
            "verenigingen.templates.pages.contact_request.get_current_user_member_name",
            return_value=member.name,
        )
        previous_form = frappe.local.form_dict
        previous_response = frappe.local.response
        frappe.local.form_dict = frappe._dict(
            subject="3002 subject", message="3002 message", request_type="General Inquiry"
        )
        frappe.local.response = frappe._dict()

        def restore():
            frappe.local.form_dict = previous_form
            frappe.local.response = previous_response

        self.addCleanup(restore)

        def call():
            page.submit_contact_request()
            return frappe.local.response.get("message")

        return call

    def test_contact_request_propagates_deadlock_and_lock_timeout(self):
        call = self._contact_request_call()
        self._assert_deadlock_propagates(call, QUEUE_INSERT_B3)
        self._assert_lock_timeout_propagates(call, "send_simple_email")

    def test_contact_request_still_swallows_an_ordinary_error(self):
        message = self._assert_ordinary_swallowed(self._contact_request_call(), QUEUE_INSERT_B3)
        self.assertTrue(message["success"])

    # --- subscription sync endpoint -> status update -> change handler -> notifier --------

    def _subscription_sync_call(self):
        from verenigingen.verenigingen_payments.mollie.api import sync as mod

        member = self.create_test_member(
            first_name="Sync",
            last_name="Three" + frappe.generate_hash(length=6),
            email=f"sync-3002-{frappe.generate_hash(length=6)}@example.org",
            contact_number="+31611111114",
        )
        frappe.db.set_value(
            "Member",
            member.name,
            {"mollie_customer_id": "cst_3002", "subscription_status": "active"},
        )
        service = mock.MagicMock()
        service.list_member_subscriptions.return_value = [{"id": "sub_3002"}]
        service.get_subscription_status.return_value = {
            "id": "sub_3002",
            "customer_id": "cst_3002",
            "status": "canceled",
            "next_payment_date": None,
        }
        self._stub("verenigingen.verenigingen_payments.mollie.api.sync.SubscriptionService", return_value=service)
        return lambda: mod.sync_member_subscriptions(member.name)

    def test_subscription_sync_propagates_deadlock_and_lock_timeout(self):
        call = self._subscription_sync_call()
        self._assert_deadlock_propagates(call, TEMPLATE_SELECT_B3)
        self._assert_lock_timeout_propagates(call, "send_templated_email")

    def test_subscription_sync_still_swallows_an_ordinary_error(self):
        result = self._assert_ordinary_swallowed(self._subscription_sync_call(), TEMPLATE_SELECT_B3)
        self.assertEqual(result["status"], "success")

    # --- email configuration test button (sender is the whitelisted entry) ----------------

    def _test_email_call(self):
        from verenigingen.verenigingen.doctype.verenigingen_email_configuration import (
            verenigingen_email_configuration as mod,
        )

        return lambda: mod.send_test_email("t3002@example.org")

    def test_test_email_propagates_deadlock_and_lock_timeout(self):
        call = self._test_email_call()
        self._assert_deadlock_propagates(call, QUEUE_INSERT_B3)
        self._assert_lock_timeout_propagates(call, "send_simple_email")

    def test_test_email_still_swallows_an_ordinary_error(self):
        result = self._assert_ordinary_swallowed(self._test_email_call(), QUEUE_INSERT_B3)
        self.assertFalse(result["success"])

    # --- payment alert service --------------------------------------------------------------

    def _payment_alert_call(self):
        from verenigingen.verenigingen_payments.utils.payment_alert_service import PaymentAlertService

        service = PaymentAlertService()
        service._recipients_cache = ["pa3002@test.invalid"]
        return lambda: service.send_overpayment_alert(
            source="3002 gateway",
            transaction_id="TX-3002",
            reference_name="REF-3002",
            amount_paid=12.0,
            amount_due=10.0,
        )

    def test_payment_alert_propagates_deadlock_and_lock_timeout(self):
        call = self._payment_alert_call()
        self._assert_deadlock_propagates(call, QUEUE_INSERT_B3)
        self._assert_lock_timeout_propagates(call, "send_simple_email")

    def test_payment_alert_still_swallows_an_ordinary_error(self):
        self.assertFalse(self._assert_ordinary_swallowed(self._payment_alert_call(), QUEUE_INSERT_B3))


# ---------------------------------------------------------------------------------------------
# Static pin. ``(path, function, callees)``: every broad handler that encloses a call to one of
# ``callees`` inside ``function`` must have a genuine NON_RESUMABLE re-raise ahead of it. Senders
# name the EmailService methods; outer frames name the function one level down, so a guard that
# is dead because an outer frame swallows it again is pinned too. The function and at least one
# matching call must exist, so a rename fails closed.
# ---------------------------------------------------------------------------------------------

APP_B3 = Path(__file__).resolve().parents[2]
SENDERS_B3 = EMAIL_SEND_NAMES_B3
SITES_3002_B3 = (
    # senders (13)
    ("verenigingen/doctype/chapter/managers/base_manager.py", "send_notification", SENDERS_B3),
    ("verenigingen/doctype/member_contact_request/member_contact_request.py", "notify_staff", SENDERS_B3),
    (
        "verenigingen/doctype/member_contact_request/member_contact_request.py",
        "handle_assignment_change",
        SENDERS_B3,
    ),
    (
        "verenigingen/doctype/periodic_donation_agreement/periodic_donation_agreement.py",
        "send_agreement_confirmation",
        SENDERS_B3,
    ),
    (
        "verenigingen/doctype/periodic_donation_agreement/periodic_donation_agreement.py",
        "send_expiry_notification",
        SENDERS_B3,
    ),
    (
        "verenigingen/doctype/periodic_donation_agreement/periodic_donation_agreement.py",
        "send_cancellation_confirmation",
        SENDERS_B3,
    ),
    ("events/subscribers/team_subscribers.py", "_send_leadership_change_notification", SENDERS_B3),
    (
        "verenigingen/doctype/verenigingen_email_configuration/verenigingen_email_configuration.py",
        "send_test_email",
        SENDERS_B3,
    ),
    (
        "verenigingen/web_form/periodic_donation_agreement_form/periodic_donation_agreement_form.py",
        "send_agreement_submission_confirmation",
        SENDERS_B3,
    ),
    ("verenigingen_payments/api/dd_batch_scheduler.py", "send_batch_creation_notification", SENDERS_B3),
    ("verenigingen_payments/api/sepa_batch_notifications.py", "test_notification_system", SENDERS_B3),
    ("verenigingen_payments/mollie/api/sync.py", "_notify_subscription_status_change", SENDERS_B3),
    ("verenigingen_payments/utils/payment_alert_service.py", "_send_email_alert", SENDERS_B3),
    # outer frames (the guard at the sender is dead without these)
    (
        "verenigingen/web_form/periodic_donation_agreement_form/periodic_donation_agreement_form.py",
        "process_agreement_form",
        {"send_agreement_submission_confirmation", "create_agreement_from_form"},
    ),
    ("templates/pages/contact_request.py", "submit_contact_request", {"_create_member_contact_request"}),
    (
        "verenigingen_payments/mollie/api/sync.py",
        "_handle_subscription_status_change",
        {"_notify_subscription_status_change"},
    ),
    (
        "verenigingen_payments/mollie/api/sync.py",
        "_update_member_subscription_status",
        {"_handle_subscription_status_change"},
    ),
    (
        "verenigingen_payments/mollie/api/sync.py",
        "sync_member_subscriptions",
        {"_update_member_subscription_status"},
    ),
    (
        "events/subscribers/team_subscribers.py",
        "handle_leadership_notifications",
        {"_send_leadership_change_notification"},
    ),
    (
        "verenigingen_payments/api/dd_batch_scheduler.py",
        "run_batch_creation_now",
        {"send_batch_creation_notification"},
    ),
    (
        "verenigingen_payments/doctype/ing_checkout_transaction/ing_checkout_transaction.py",
        "_create_payment_entry_with_savepoint",
        {"handle_overpayment"},
    ),
)


def _call_name_3002_b3(call):
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)


def _unguarded_handlers_3002_b3(source, function, callees):
    """(handler line) list for ``function`` plus the number of matching calls found."""
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    unguarded, calls = set(), 0
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or fn.name != function:
            continue
        for call in ast.walk(fn):
            if not isinstance(call, ast.Call) or _call_name_3002_b3(call) not in callees:
                continue
            calls += 1
            node = call
            while node is not fn and node in parents:
                parent = parents[node]
                if isinstance(parent, ast.Try) and node in parent.body:
                    guarded = False
                    for handler in parent.handlers:
                        if reraises_non_resumable(handler):
                            guarded = True
                        elif catches_bare_exception(handler) and not guarded:
                            if not reraises_unconditionally(handler):
                                unguarded.add(handler.lineno)
                node = parent
    return sorted(unguarded), calls


class TestBatchThreeSitesAreGuarded3002(VereningingenTestCase):
    def test_every_batch_3_handler_reraises_non_resumable_errors(self):
        for path, function, callees in SITES_3002_B3:
            with self.subTest(path=path, function=function):
                source = (APP_B3 / path).read_text()
                self.assertIn(f"def {function}(", source, "pinned function no longer exists")
                unguarded, calls = _unguarded_handlers_3002_b3(source, function, callees)
                self.assertGreaterEqual(calls, 1, "no call to the pinned callee found in the function")
                self.assertEqual(
                    unguarded,
                    [],
                    "a broad handler has no `except NON_RESUMABLE_DB_ERRORS: raise` ahead of it",
                )

    def test_the_scanner_rejects_late_narrow_and_missing_guards_and_accepts_a_real_one(self):
        head = "def f(s):\n    try:\n        s.send_simple_email()\n"
        bad = head + "    except Exception:\n        pass\n"
        good = (
            head + "    except NON_RESUMABLE_DB_ERRORS:\n        raise\n    except Exception:\n        pass\n"
        )
        wrong_order = (
            head + "    except Exception:\n        pass\n    except NON_RESUMABLE_DB_ERRORS:\n        raise\n"
        )
        deadlock_only = (
            head + "    except frappe.QueryDeadlockError:\n        raise\n    except Exception:\n        pass\n"
        )
        send = {"send_simple_email"}
        self.assertEqual(_unguarded_handlers_3002_b3(bad, "f", send), ([4], 1))
        self.assertEqual(_unguarded_handlers_3002_b3(good, "f", send), ([], 1))
        self.assertEqual(_unguarded_handlers_3002_b3(wrong_order, "f", send), ([4], 1))
        self.assertEqual(_unguarded_handlers_3002_b3(deadlock_only, "f", send), ([6], 1))
        self.assertEqual(_unguarded_handlers_3002_b3(good, "f", {"gone"}), ([], 0))
