"""#3002 batch 2: callers of EmailService must not swallow a 1213/1205 in their own ``except Exception``.

Same rule and method as batch 1 (``test_email_caller_lock_errors_3002``): one uniform
``except NON_RESUMABLE_DB_ERRORS: raise`` ahead of the broad handler, ordinary errors keep today's handling.

Faults are injected at the DRIVER (``frappe.db._cursor.execute`` raises ``OperationalError``) on the first
query the real ``EmailService`` issues (template SELECT / Email Queue INSERT), so every swallow layer
between the cursor and the caller is live. ``state["hits"]`` proves the query ran. Control: an ordinary
error (1064) at the same query is still swallowed by the caller.

Stated stubs: the recipient resolvers (``resolve_admin_recipients`` / ``_governance_emails`` /
``get_financial_admin_emails``) return a fixed recipient so the test does not depend on site role data;
the expulsion entry is an unsaved ``new_doc`` with attributes set directly (probe shortcut, the method
only reads them).

Live cases cover four of the batch's sites (templated path, simple path, a doc method, and a handler
that is a bare ``except Exception: pass``). The static pin covers all of them.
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

TEMPLATE_SELECT_B2 = "from `tabemail template`"  # first query of send_templated_email
QUEUE_INSERT_B2 = "into `tabemail queue`"  # send_simple_email
EMAIL_SEND_NAMES_B2 = {"send_templated_email", "send_simple_email", "send_notification"}


@contextmanager
def _driver_error_on_3002_b2(fragment, code):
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


class TestEmailCallerLockErrors3002B2(VereningingenTestCase):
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
        with _driver_error_on_3002_b2(fragment, 1213) as state:
            with self.assertRaises(frappe.QueryDeadlockError):
                call()
        self.assertGreaterEqual(state["hits"], 1, "the injected query never ran")
        self.commit_mock.assert_not_called()

    def _assert_lock_timeout_propagates(self, call, method):
        """EmailService deliberately returns a failure for 1205 (#2996), so a 1205 can only reach the
        caller's handler from the caller's own work inside its ``try``. Modelled by raising the mapped
        QueryTimeoutError at the EmailService boundary (stub, stated)."""
        from verenigingen.services.communication.email_service import EmailService

        with mock.patch.object(EmailService, method, side_effect=frappe.QueryTimeoutError("1205")):
            with self.assertRaises(frappe.QueryTimeoutError):
                call()
        self.commit_mock.assert_not_called()

    def _assert_ordinary_swallowed(self, call, fragment):
        with _driver_error_on_3002_b2(fragment, 1064) as state:
            call()  # must not raise
        self.assertGreaterEqual(state["hits"], 1, "the injected query never ran")

    def _stub(self, target, **kwargs):
        patcher = mock.patch(target, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- payment plan request notification (templated send, single outer handler) -------

    def _plan_request_call(self):
        from verenigingen.api import payment_plan_management as mod

        suffix = frappe.generate_hash(length=6)
        member = self.create_test_member(
            first_name="Plan",
            last_name=f"Three{suffix}",
            email=f"plan-3002-{suffix}@example.org",
            contact_number="+31611111112",
        )
        self._stub(
            "verenigingen.api.payment_plan_management.resolve_admin_recipients",
            return_value=["p3002@test.invalid"],
        )
        plan = SimpleNamespace(
            member=member.name,
            name=f"PLAN-3002-{suffix}",
            total_amount=30.0,
            frequency="Monthly",
            number_of_installments=3,
            installment_amount=10.0,
            reason="3002",
        )
        return lambda: mod.send_payment_plan_request_notification(plan)

    def test_plan_request_propagates_deadlock_and_lock_timeout(self):
        call = self._plan_request_call()
        self._assert_deadlock_propagates(call, TEMPLATE_SELECT_B2)
        self._assert_lock_timeout_propagates(call, "send_templated_email")

    def test_plan_request_still_swallows_an_ordinary_error(self):
        self._assert_ordinary_swallowed(self._plan_request_call(), TEMPLATE_SELECT_B2)

    # --- audit alert notification (simple send, single outer handler) --------------------

    def _audit_alert_call(self):
        from verenigingen.utils.security import audit_logging as mod

        self._stub(
            "verenigingen.utils.security.audit_logging.resolve_admin_recipients",
            return_value=["a3002@test.invalid"],
        )
        logger = mod.SEPAAuditLogger.__new__(mod.SEPAAuditLogger)
        return lambda: logger._send_security_notification("3002 alert", "login_failed", 3)

    def test_audit_alert_propagates_deadlock_and_lock_timeout(self):
        call = self._audit_alert_call()
        self._assert_deadlock_propagates(call, QUEUE_INSERT_B2)
        self._assert_lock_timeout_propagates(call, "send_simple_email")

    def test_audit_alert_still_swallows_an_ordinary_error(self):
        self._assert_ordinary_swallowed(self._audit_alert_call(), QUEUE_INSERT_B2)

    # --- expulsion governance notification (doc method) ----------------------------------

    def _expulsion_call(self):
        from verenigingen.verenigingen.doctype.expulsion_report_entry.expulsion_report_entry import (
            ExpulsionReportEntry,
        )

        patcher = mock.patch.object(
            ExpulsionReportEntry, "_governance_emails", return_value=["g3002@test.invalid"]
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        entry = frappe.new_doc("Expulsion Report Entry")
        entry.name = "EXP-3002-UNSAVED"
        entry.member_name = "Three Thousand"
        entry.member_id = "MEM-3002"
        entry.expulsion_type = "Voluntary"
        entry.expulsion_date = frappe.utils.today()
        entry.initiated_by = "Administrator"
        entry.approved_by = "Administrator"
        return entry.notify_governance_team

    def test_expulsion_notice_propagates_deadlock_and_lock_timeout(self):
        call = self._expulsion_call()
        self._assert_deadlock_propagates(call, QUEUE_INSERT_B2)
        self._assert_lock_timeout_propagates(call, "send_simple_email")

    def test_expulsion_notice_still_swallows_an_ordinary_error(self):
        self._assert_ordinary_swallowed(self._expulsion_call(), QUEUE_INSERT_B2)

    # --- balance monitor emergency notification (handler is a bare `except Exception: pass`) --

    def _emergency_call(self):
        from verenigingen.verenigingen_payments.monitoring.balance_monitor import BalanceMonitor

        self._stub(
            "verenigingen.verenigingen_payments.api.sepa_batch_notifications.get_financial_admin_emails",
            return_value=["f3002@test.invalid"],
        )
        monitor = BalanceMonitor.__new__(BalanceMonitor)
        alert = {"message": "3002 negative", "type": "negative_balance", "severity": "critical", "currency": "EUR"}
        action = {"type": "pause"}
        return lambda: monitor._send_emergency_notification(alert, action)

    def test_emergency_notice_propagates_deadlock_and_lock_timeout(self):
        call = self._emergency_call()
        self._assert_deadlock_propagates(call, QUEUE_INSERT_B2)
        self._assert_lock_timeout_propagates(call, "send_simple_email")

    def test_emergency_notice_still_swallows_an_ordinary_error(self):
        self._assert_ordinary_swallowed(self._emergency_call(), QUEUE_INSERT_B2)


# ---------------------------------------------------------------------------------------------
# Static pin for the batch-2 sites. ``(path, function)`` -> every broad handler that encloses an
# EmailService send in that function must have a genuine NON_RESUMABLE re-raise ahead of it.
# ---------------------------------------------------------------------------------------------

APP_B2 = Path(__file__).resolve().parents[2]
BATCH_2_SITES_3002 = (
    ("api/payment_plan_management.py", "send_payment_plan_request_notification"),
    ("api/payment_processing.py", "send_payment_reminder_email"),
    ("api/payment_processing.py", "send_chapter_notification"),
    ("services/approval/contribution_amendment_approval_service.py", "send_approval_notification"),
    ("services/approval/contribution_amendment_approval_service.py", "send_rejection_notification"),
    ("services/volunteer/expense_handlers.py", "notify_expense_approvers"),
    ("utils/member_performance_optimizer.py", "process_member_post_creation"),
    ("utils/security/audit_logging.py", "_send_security_notification"),
    ("verenigingen/doctype/contribution_amendment_request/contribution_amendment_request.py", "handle_mollie_sync_failure"),
    ("verenigingen/doctype/critical_operation_rule/critical_operation_rule.py", "send_security_policy_change_digest"),
    ("verenigingen/doctype/expulsion_report_entry/expulsion_report_entry.py", "notify_governance_team"),
    ("verenigingen/doctype/expulsion_report_entry/expulsion_report_entry.py", "send_reversal_notification"),
    ("verenigingen_payments/mollie/events/amendment_events.py", "notify_administrators_of_sync_issue"),
    ("verenigingen_payments/core/security/mollie_security_manager.py", "_create_security_alert"),
    ("verenigingen_payments/monitoring/balance_monitor.py", "_send_emergency_notification"),
)


def _unguarded_email_handlers_3002_b2(source):
    """(function, line) of broad handlers around an email send that lack a preceding re-raise guard."""
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    found = set()
    for call in ast.walk(tree):
        func = getattr(call, "func", None)
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if not isinstance(call, ast.Call) or name not in EMAIL_SEND_NAMES_B2:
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
                            found.add((_enclosing_function_3002_b2(parents, handler), handler.lineno))
            node = parent
    return sorted(found)


def _enclosing_function_3002_b2(parents, node):
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node.name
    return None


class TestBatchTwoSitesAreGuarded3002(VereningingenTestCase):
    def test_every_batch_2_handler_reraises_non_resumable_errors(self):
        by_file = {}
        for path, function in BATCH_2_SITES_3002:
            by_file.setdefault(path, set()).add(function)
        for path, functions in by_file.items():
            source = (APP_B2 / path).read_text()
            unguarded = _unguarded_email_handlers_3002_b2(source)
            for function in functions:
                with self.subTest(path=path, function=function):
                    self.assertIn(f"def {function}(", source, "pinned function no longer exists")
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
        self.assertEqual(_unguarded_email_handlers_3002_b2(bad), [("f", 4)])
        self.assertEqual(_unguarded_email_handlers_3002_b2(good), [])
        self.assertEqual(_unguarded_email_handlers_3002_b2(wrong_order), [("f", 4)])
