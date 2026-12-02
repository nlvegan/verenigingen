"""#3002 batch 1: callers of EmailService must not swallow a 1213/1205 in their own ``except Exception``.

#2996 made ``EmailService`` raise a 1213, but every caller wrapped in a broad handler logged it and
carried on. Maintainer ruling (2026-12-02): one uniform rule, ``except NON_RESUMABLE_DB_ERRORS: raise``
ahead of the broad handler, ordinary errors keep today's handling.

Faults are injected at the DRIVER (``frappe.db._cursor.execute`` raises ``OperationalError``) on the
first query the real ``EmailService`` issues (template SELECT / Email Queue INSERT), so every swallow layer between the
cursor and the caller is live. ``state["hits"]`` proves the query ran. Control: an ordinary error
(1064) at the same query is still swallowed by the caller.

Stated stubs: ``resolve_admin_recipients`` / ``_get_notification_recipients`` return a fixed
recipient so the test does not depend on site role data; the contact-request row's
``assigned_to`` / ``follow_up_date`` are set directly (probe shortcut) to make it due.

The static test pins the batch-1 sites by (file, function) so a handler cannot regress, and carries a
planted-shape control so the scanner itself cannot go blind.
"""

import ast
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import frappe

from verenigingen.tests.support.non_resumable_ast import (
    catches_bare_exception,
    reraises_non_resumable,
    reraises_unconditionally,
)
from verenigingen.tests.utils.base import VereningingenTestCase

TEMPLATE_SELECT = "from `tabemail template`"  # first query of send_templated_email
QUEUE_INSERT = "into `tabemail queue`"  # send_simple_email
EMAIL_SEND_NAMES = {"send_templated_email", "send_simple_email", "send_notification"}


@contextmanager
def _driver_error_on_3002(fragment, code):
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


class TestEmailCallerLockErrors3002(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        from verenigingen.services.communication.email_service import EmailService

        # a fresh template cache would otherwise hide the lookup
        self._account = mock.patch.object(EmailService, "_has_active_email_account", return_value=True)
        self._account.start()
        self.addCleanup(self._account.stop)
        self._commit = mock.patch.object(frappe.db, "commit")
        self.commit_mock = self._commit.start()
        self.addCleanup(self._commit.stop)

    def _assert_deadlock_propagates(self, call, fragment):
        with _driver_error_on_3002(fragment, 1213) as state:
            with self.assertRaises(frappe.QueryDeadlockError):
                call()
        self.assertGreaterEqual(state["hits"], 1, "the injected query never ran")
        self.commit_mock.assert_not_called()

    def _assert_lock_timeout_propagates(self, call, method):
        """EmailService deliberately returns a failure for 1205 (#2996), so a 1205 can only reach the
        caller's handler from the caller's own work inside its ``try``. Modelled by raising the
        mapped QueryTimeoutError at the EmailService boundary (stub, stated)."""
        from verenigingen.services.communication.email_service import EmailService

        with mock.patch.object(EmailService, method, side_effect=frappe.QueryTimeoutError("1205")):
            with self.assertRaises(frappe.QueryTimeoutError):
                call()
        self.commit_mock.assert_not_called()

    def _assert_ordinary_swallowed(self, call, fragment):
        with _driver_error_on_3002(fragment, 1064) as state:
            call()  # must not raise
        self.assertGreaterEqual(state["hits"], 1, "the injected query never ran")

    # --- dues schedule summary email (single outer handler) -----------------------------

    def _summary_call(self):
        from verenigingen.services.billing import dues_schedule_auto_creator as mod

        result = {"total_members": 1, "created_count": 1, "error_count": 0}
        patcher = mock.patch.object(mod, "resolve_admin_recipients", return_value=["a3002@test.invalid"])
        patcher.start()
        self.addCleanup(patcher.stop)
        return lambda: mod._send_summary_email(result)

    def test_summary_email_propagates_deadlock_and_lock_timeout(self):
        call = self._summary_call()
        self._assert_deadlock_propagates(call, TEMPLATE_SELECT)
        self._assert_lock_timeout_propagates(call, "send_templated_email")

    def test_summary_email_still_swallows_an_ordinary_error(self):
        self._assert_ordinary_swallowed(self._summary_call(), TEMPLATE_SELECT)

    # --- SEPA rollback notifications (per-recipient handler nested in an outer handler) --

    def _rollback_call(self):
        from datetime import datetime
        from decimal import Decimal

        from verenigingen.verenigingen_payments.utils import sepa_rollback_manager as mod

        manager = mod.SEPARollbackManager.__new__(mod.SEPARollbackManager)
        patcher = mock.patch.object(manager, "_get_notification_recipients", return_value=["r3002@test.invalid"])
        patcher.start()
        self.addCleanup(patcher.stop)
        operation = mod.RollbackOperation(
            operation_id="OP-3002",
            batch_name="BATCH-3002",
            reason=list(mod.RollbackReason)[0],
            scope=list(mod.RollbackScope)[0],
            initiated_by="Administrator",
            initiated_at=datetime.now(),
            affected_invoices=[],
            affected_members=[],
            total_amount=Decimal("1.00"),
        )
        return lambda: manager._send_rollback_notifications(operation, {"success": True})

    def test_rollback_notification_propagates_through_both_handlers(self):
        call = self._rollback_call()
        self._assert_deadlock_propagates(call, QUEUE_INSERT)
        self._assert_lock_timeout_propagates(call, "send_simple_email")

    def test_rollback_notification_still_swallows_an_ordinary_error(self):
        self._assert_ordinary_swallowed(self._rollback_call(), QUEUE_INSERT)

    # --- contact request follow-up reminders: per-item scheduler loop --------------------

    def _follow_up_call(self):
        from verenigingen.verenigingen.doctype.member_contact_request import (
            contact_request_automation as mod,
        )
        from verenigingen.verenigingen.doctype.member_contact_request.member_contact_request import (
            _create_member_contact_request,
        )
        from verenigingen.utils.constants import Roles

        suffix = frappe.generate_hash(length=6)
        member = self.create_test_member(
            first_name="Loop",
            last_name=f"Three{suffix}",
            email=f"member-3002-{suffix}@example.org",
            contact_number="+31611111111",
        )
        frappe.db.set_value("Member", member.name, "membership_status", "Active")
        portal = f"portal-3002-{suffix}@example.org"
        self.create_test_user(portal, roles=[Roles.VERENIGINGEN_MEMBER])
        frappe.db.set_value("Member", member.name, "user", portal, update_modified=False)
        prior = frappe.session.user
        frappe.set_user(portal)
        try:
            created = _create_member_contact_request(
                member=member.name, subject="Loop 3002", message="Please call", urgency="Normal"
            )
        finally:
            frappe.set_user(prior)
        request_name = created["contact_request"]
        self.track_doc("Member Contact Request", request_name)
        assignee = f"staff-3002-{suffix}@example.org"
        self.create_test_user(assignee, roles=[Roles.VERENIGINGEN_MEMBER])
        frappe.db.set_value(
            "Member Contact Request",
            request_name,
            {"assigned_to": assignee, "follow_up_date": frappe.utils.add_days(frappe.utils.today(), -1)},
            update_modified=False,
        )
        self.request_name = request_name
        return mod.send_follow_up_reminders

    def test_follow_up_loop_propagates_deadlock_and_lock_timeout(self):
        call = self._follow_up_call()
        self._assert_deadlock_propagates(call, QUEUE_INSERT)
        self._assert_lock_timeout_propagates(call, "send_simple_email")

    def test_follow_up_loop_still_swallows_an_ordinary_error(self):
        self._assert_ordinary_swallowed(self._follow_up_call(), QUEUE_INSERT)

    # --- OUTER entry points: the guard in the helper is dead unless these re-raise too ---------

    def test_contact_request_scheduler_entry_propagates_deadlock_and_lock_timeout(self):
        from verenigingen.verenigingen.doctype.member_contact_request import (
            contact_request_automation as mod,
        )

        self._follow_up_call()  # builds the due request; the entry point is the scheduler job
        self._assert_deadlock_propagates(mod.process_contact_request_automation, QUEUE_INSERT)
        self._assert_lock_timeout_propagates(mod.process_contact_request_automation, "send_simple_email")

    def test_contact_request_scheduler_entry_still_swallows_an_ordinary_error(self):
        from verenigingen.verenigingen.doctype.member_contact_request import (
            contact_request_automation as mod,
        )

        self._follow_up_call()
        self._assert_ordinary_swallowed(mod.process_contact_request_automation, QUEUE_INSERT)

    def _initiate_rollback_call(self):
        """Drives ``initiate_batch_rollback`` with its DB bookkeeping collaborators stubbed (stated:
        the ops tables and a real batch are not needed); notification sending is the real path."""
        from verenigingen.verenigingen_payments.utils import sepa_rollback_manager as mod

        manager = mod.SEPARollbackManager.__new__(mod.SEPARollbackManager)
        manager.operation_cache, manager.audit_entries = {}, []
        for name, value in (
            ("_get_batch_info", {"invoices": []}),
            ("_save_rollback_operation", None),
            ("_create_audit_entry", None),
            ("_execute_rollback_steps", {"success": True}),
            ("_generate_compensation_transactions", {}),
            ("_update_operation_status", None),
            ("_get_notification_recipients", ["r3002@test.invalid"]),
        ):
            patcher = mock.patch.object(manager, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return lambda: manager.initiate_batch_rollback(
            "BATCH-3002", list(mod.RollbackReason)[0], list(mod.RollbackScope)[0]
        )

    def test_initiate_batch_rollback_propagates_deadlock_and_lock_timeout(self):
        call = self._initiate_rollback_call()
        self._assert_deadlock_propagates(call, QUEUE_INSERT)
        self._assert_lock_timeout_propagates(call, "send_simple_email")

    def test_initiate_batch_rollback_still_swallows_an_ordinary_error(self):
        result = {}
        call = self._initiate_rollback_call()
        self._assert_ordinary_swallowed(lambda: result.update(call()), QUEUE_INSERT)
        self.assertTrue(result["success"], "an ordinary notification failure must not fail the rollback")


# ---------------------------------------------------------------------------------------------
# Static pin for the batch-1 sites. ``(path, function)`` -> every broad handler that encloses an
# EmailService send in that function must have a genuine NON_RESUMABLE re-raise ahead of it.
# ---------------------------------------------------------------------------------------------

APP = Path(__file__).resolve().parents[2]
BATCH_1_SITES_3002 = (
    ("verenigingen/doctype/membership/scheduler.py", "notify_about_orphaned_records"),
    ("verenigingen/doctype/membership/scheduler.py", "_send_renewal_reminders_impl"),
    ("verenigingen/doctype/member_contact_request/contact_request_automation.py", "send_follow_up_reminders"),
    ("verenigingen/doctype/member_contact_request/contact_request_automation.py", "auto_close_resolved_requests"),
    ("api/anbi_operations.py", "send_consent_requests"),
    ("api/periodic_donation_operations.py", "send_renewal_reminders"),
    ("verenigingen_payments/utils/sepa_alerting_system.py", "_send_email_notification"),
    ("verenigingen_payments/utils/sepa_alerting_system.py", "_escalate_alert"),
    ("verenigingen_payments/utils/sepa_rollback_manager.py", "_send_rollback_notifications"),
    ("verenigingen/doctype/donation/donation.py", "send_donation_confirmation_email"),
    ("verenigingen/doctype/donation/donation.py", "send_payment_confirmation_email"),
    ("services/billing/dues_schedule_auto_creator.py", "_send_summary_email"),
    ("verenigingen_payments/utils/payment_retry.py", "send_member_exhaustion_notification"),
    ("verenigingen_payments/doctype/payment_plan/payment_plan.py", "send_payment_confirmation"),
    ("verenigingen_payments/doctype/payment_plan/payment_plan.py", "send_overdue_notification"),
)


def _unguarded_email_handlers_3002(source):
    """Line numbers of broad handlers around an email send that lack a preceding re-raise guard."""
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    found = set()
    for call in ast.walk(tree):
        func = getattr(call, "func", None)
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if not isinstance(call, ast.Call) or name not in EMAIL_SEND_NAMES:
            continue
        node = call
        while node in parents:
            parent = parents[node]
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                break
            if isinstance(parent, ast.Try) and node in parent.body:
                guarded = False
                for handler in parent.handlers:
                    if reraises_non_resumable(handler):
                        guarded = True
                    elif catches_bare_exception(handler) and not guarded:
                        if not reraises_unconditionally(handler):
                            found.add((_enclosing_function_3002(parents, handler), handler.lineno))
            node = parent
    return sorted(found)


def _enclosing_function_3002(parents, node):
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node.name
    return None


def _functions_with_send_call_3002(source):
    """Names of functions whose body contains an EmailService send call."""
    names = set()
    for fn in ast.walk(ast.parse(source)):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for call in ast.walk(fn):
                func = getattr(call, "func", None)
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                if isinstance(call, ast.Call) and name in EMAIL_SEND_NAMES:
                    names.add(fn.name)
    return names


class TestBatchOneSitesAreGuarded3002(VereningingenTestCase):
    def test_every_listed_site_still_exists_and_still_sends(self):
        """A renamed or moved function would otherwise leave the pin vacuously green."""
        for path, function in BATCH_1_SITES_3002:
            with self.subTest(path=path, function=function):
                self.assertIn(function, _functions_with_send_call_3002((APP / path).read_text()))

    def test_the_existence_check_notices_a_rename(self):
        source = "def _send_summary_email_renamed(s):\n    s.send_templated_email()\n"
        self.assertNotIn("_send_summary_email", _functions_with_send_call_3002(source))
        self.assertIn("_send_summary_email_renamed", _functions_with_send_call_3002(source))

    def test_every_batch_1_handler_reraises_non_resumable_errors(self):
        by_file = {}
        for path, function in BATCH_1_SITES_3002:
            by_file.setdefault(path, set()).add(function)
        for path, functions in by_file.items():
            unguarded = _unguarded_email_handlers_3002((APP / path).read_text())
            for function in functions:
                with self.subTest(path=path, function=function):
                    self.assertEqual(
                        [line for name, line in unguarded if name == function],
                        [],
                        "a broad handler around an EmailService send has no "
                        "`except NON_RESUMABLE_DB_ERRORS: raise` ahead of it",
                    )

    def test_the_scanner_finds_a_planted_unguarded_handler_and_accepts_a_guarded_one(self):
        bad = "def f(s):\n    try:\n        s.send_simple_email()\n    except Exception:\n        pass\n"
        good = (
            "def f(s):\n    try:\n        s.send_simple_email()\n"
            "    except NON_RESUMABLE_DB_ERRORS:\n        raise\n    except Exception:\n        pass\n"
        )
        wrong_order = (
            "def f(s):\n    try:\n        s.send_simple_email()\n    except Exception:\n        pass\n"
            "    except NON_RESUMABLE_DB_ERRORS:\n        raise\n"
        )
        self.assertEqual(_unguarded_email_handlers_3002(bad), [("f", 4)])
        self.assertEqual(_unguarded_email_handlers_3002(good), [])
        self.assertEqual(_unguarded_email_handlers_3002(wrong_order), [("f", 4)])
