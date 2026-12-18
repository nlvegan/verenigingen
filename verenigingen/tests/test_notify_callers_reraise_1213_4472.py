"""#4472: a caller of create_system_notification / notify_administrators must not swallow a 1213.

#4329 (maintainer ruling 2026-12-17, revised) makes the notification helpers re-raise a 1213 and swallow
only a 1205, because MariaDB has already rolled back the caller's WHOLE transaction on a deadlock and
swallowing it lets the caller commit half its state. 19 callers wrapped the helper in a broad
``except Exception`` that swallowed the re-raised 1213 one frame up. These tests drive each sampled
caller through its real code with a real driver-level 1213 / 1205 (``db_fault_below``, at MySQLdb's
cursor, so below frappe.db.sql and below every swallowing layer), fired on the first write made inside the
notification helpers.

Needs #4329's helper change (PR #4479): until that lands the helper itself swallows the 1213 and none of
the "propagates" tests can go green. The injector raises BEFORE the statement runs, so it proves
propagation, not the server-side rollback (a real two-connection deadlock showed that in #4329).

The ratchet half is an AST scan of the tree: every call to the helpers (and to the wrapper functions that
call them) inside a ``try`` whose broad handler would swallow must be preceded by a handler that re-raises
a lock error. ``complete_payment_service.py`` is the one allowed exception (open PR #4473 edits it).
"""

import ast
import os
from types import SimpleNamespace

import frappe

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase
from verenigingen.tests.services.event_application._db_fault_3758 import db_fault_below

HELPER_FRAMES_4472 = {"create_system_notification", "begin_event", "finish_event"}
USER_LOOKUP_4472 = r"FROM `tabUser`"  # the helper's recipient lookup (frappe.get_all("User"))
HELPER_CALLS_4472 = {"create_system_notification", "notify_administrators"}
# Functions that call the helpers inside their own handler-free body; a broad handler around THEM undoes
# the fix one frame higher (found by walking up from every fixed site).
WRAPPER_CALLS_4472 = {
    "_alert_staff_once",
    "_create_system_notification",
    "_deliver_notification",
    "alert_skipped_departments",
    "_notify_administrators_of_errors",
}
# Allowed to still swallow: the file is edited by open PR #4473, so it is left for after it.
LEFT_FOR_LATER_4472 = {"verenigingen/verenigingen_payments/mollie/services/complete_payment_service.py"}
LOCK_TYPES_4472 = ("NON_RESUMABLE_DB_ERRORS", "QueryDeadlockError")


def _call_name_4472(call):
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else None


def _is_broad_4472(handler):
    if handler.type is None:
        return True
    return ast.unparse(handler.type) in ("Exception", "BaseException")


def _reraises_lock_4472(handler):
    types = ast.unparse(handler.type) if handler.type else ""
    return any(name in types for name in LOCK_TYPES_4472) and any(
        isinstance(node, ast.Raise) and node.exc is None for node in ast.walk(handler)
    )


def swallowing_callers_4472(source, names):
    """Line numbers of calls to ``names`` that sit in a try whose broad handler is not preceded by a
    lock-error re-raise (checked per enclosing try, within the same function)."""
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found = []
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call) and _call_name_4472(n) in names):
        child = call
        while child in parents:
            parent = parents[child]
            if isinstance(parent, ast.Try) and child in parent.body:
                if _unguarded_broad_handler_4472(parent):
                    found.append(call.lineno)
                    break
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                break
            child = parent
    return found


def _unguarded_broad_handler_4472(try_node):
    guarded = False
    for handler in try_node.handlers:
        if _reraises_lock_4472(handler):
            guarded = True
        elif _is_broad_4472(handler) and not guarded:
            return not any(isinstance(n, ast.Raise) for n in ast.walk(handler))
    return False


def tree_violations_4472():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # .../verenigingen/verenigingen
    base = os.path.dirname(root)
    out = {}
    for folder, _dirs, files in os.walk(root):
        if "tests" in folder.split(os.sep):
            continue
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(folder, name)
            with open(path, encoding="utf-8") as handle:
                source = handle.read()
            if not any(n in source for n in HELPER_CALLS_4472 | WRAPPER_CALLS_4472):
                continue
            try:
                lines = swallowing_callers_4472(source, HELPER_CALLS_4472 | WRAPPER_CALLS_4472)
            except SyntaxError:
                continue
            if lines:
                out[os.path.relpath(path, base)] = lines
    return out


class TestNotifyCallersReraise1213Ratchet4472(EnhancedTestCase):
    SWALLOW = "def f():\n    try:\n        notify_administrators(subject='s')\n    except Exception:\n        pass\n"
    GUARDED = (
        "def f():\n    try:\n        notify_administrators(subject='s')\n"
        "    except NON_RESUMABLE_DB_ERRORS:\n        raise\n    except Exception:\n        pass\n"
    )
    WRONG_ORDER = (
        "def f():\n    try:\n        notify_administrators(subject='s')\n"
        "    except Exception:\n        pass\n    except NON_RESUMABLE_DB_ERRORS:\n        raise\n"
    )
    BARE = "def f():\n    try:\n        create_system_notification(1)\n    except:\n        pass\n"
    SWALLOWING_LOCK_CLAUSE = (
        "def f():\n    try:\n        notify_administrators(subject='s')\n"
        "    except NON_RESUMABLE_DB_ERRORS:\n        pass\n    except Exception:\n        pass\n"
    )

    def test_control_the_scanner_flags_a_broad_swallow_and_a_bare_except(self):
        self.assertEqual(swallowing_callers_4472(self.SWALLOW, HELPER_CALLS_4472), [3])
        self.assertEqual(swallowing_callers_4472(self.BARE, HELPER_CALLS_4472), [3])

    def test_control_the_scanner_accepts_a_lock_reraise_only_when_it_comes_first(self):
        self.assertEqual(swallowing_callers_4472(self.GUARDED, HELPER_CALLS_4472), [])
        self.assertEqual(swallowing_callers_4472(self.WRONG_ORDER, HELPER_CALLS_4472), [3])

    def test_control_a_lock_clause_that_does_not_reraise_is_not_a_guard(self):
        self.assertEqual(swallowing_callers_4472(self.SWALLOWING_LOCK_CLAUSE, HELPER_CALLS_4472), [3])

    def test_no_caller_in_the_tree_swallows_a_lock_error_except_the_one_left_for_4473(self):
        violations = tree_violations_4472()
        unexpected = {p: ln for p, ln in violations.items() if p not in LEFT_FOR_LATER_4472}
        self.assertEqual(unexpected, {}, "a broad except around a notification helper swallows a 1213 (#4472)")

    def test_control_the_allowlisted_file_really_still_swallows(self):
        # When #4473 lands and the file is fixed, delete the allowlist entry (this test then reddens).
        violations = tree_violations_4472()
        self.assertEqual(set(violations) & LEFT_FOR_LATER_4472, LEFT_FOR_LATER_4472)


class TestNotifyCallersReraise1213Behaviour4472(EnhancedTestCase):
    """Each caller, through its real code: a 1213 in the notification write escapes, a 1205 does not."""

    def setUp(self):
        super().setUp()
        suffix = frappe.generate_hash(length=8)
        email = f"notify4472-{suffix}@example.org".lower()
        self.create_test_user(email, roles=["System Manager"])
        self.suffix_4472 = suffix
        # the 1205 / ordinary-error halves provoke (and assert on) the callers' own Error Log rows
        self.expectErrorLog(
            "Notification Creation Error",
            "alert failed",
            "Alert Failed",
            "Staff Alert Event could not be recorded",
            "staff alert failed",
            "Expense Batch Notification Error",
            "Department approver skip alert failed",
            "Mollie Forward Payment Refused",
            "Mollie Webhook Payment Not Found",
            "Mollie Invoice Payment Not Booked",
        )

    def _assert_1213_escapes_4472(self, call):
        with db_fault_below(HELPER_FRAMES_4472, code=1213) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                call()
        self.assertTrue(fired, "control: the fault fired inside the notification write")

    def _assert_1205_is_swallowed_4472(self, call):
        # Only the Notification Log insert (the helper's per-recipient write), not begin_event's: the
        # helper swallows this one by ruling, so it must NOT reach the caller either.
        with db_fault_below({"create_system_notification"}, code=1205) as fired:
            call()
        self.assertTrue(fired, "control: the fault fired inside the notification write")

    def _assert_1213_lookup_escapes_4472(self, call):
        # The helper's recipient lookup is a READ outside its per-recipient handler, so a 1213 there
        # reaches the caller even without #4329's helper change.
        with db_fault_below({"create_system_notification"}, code=1213, write_only=False, match=USER_LOOKUP_4472) as fired:
            with self.assertRaises(frappe.QueryDeadlockError):
                call()
        self.assertTrue(fired, "control: the fault fired in the helper's recipient lookup")

    def _assert_ordinary_error_is_swallowed_4472(self, call):
        # Control against the plausible wrong fix (re-raise everything): an ORDINARY driver error (1264)
        # at the same read stays swallowed by the caller, as on develop.
        with db_fault_below({"create_system_notification"}, code=1264, write_only=False, match=USER_LOOKUP_4472) as fired:
            call()
        self.assertTrue(fired, "control: the ordinary error really reached the caller's handler")

    def _both_4472(self, call_factory):
        # a fresh call (fresh dedupe claim) per assertion
        self._assert_1213_escapes_4472(call_factory())
        self._assert_1213_lookup_escapes_4472(call_factory())
        self._assert_1205_is_swallowed_4472(call_factory())
        self._assert_ordinary_error_is_swallowed_4472(call_factory())

    def test_door_alert_membership_path(self):
        from verenigingen.services.member.application.door_alerts import alert_if_door_unusable

        def factory():
            door = SimpleNamespace(
                name=f"DOOR-4472-{frappe.generate_hash(length=8)}",
                title="t",
                slug="s",
                membership_type="m",
                form_shape="Regular",
                doctype="User",
            )
            return lambda: alert_if_door_unusable(door, [], [])

        saved = frappe.local.flags.get("commit")
        self.addCleanup(frappe.local.flags.update, {"commit": saved})
        self._both_4472(factory)

    def test_dues_schedule_failure_alert_billing_path(self):
        from verenigingen.services.billing.dues_schedule_creation_service import DuesScheduleCreationService

        def factory():
            return lambda: DuesScheduleCreationService()._create_failure_alert(
                "Assoc-Member-4472", "Assoc-Membership-4472", "boom", "unknown", 3
            )

        self._both_4472(factory)

    def test_member_roles_staff_alert_account_path(self):
        from verenigingen.services.member.account.member_user_account_service import MemberUserAccountService

        def factory():
            return lambda: MemberUserAccountService._alert_staff_member_roles_missing(
                f"nobody-{self.suffix_4472}@example.org"
            )

        self._both_4472(factory)

    def test_unknown_mollie_payment_ack_money_path_inner_and_outer_layer(self):
        from verenigingen.utils.security.client_ip import get_client_ip
        from verenigingen.verenigingen_payments.mollie.services.unknown_payment_ack import (
            _window_key,
            acknowledge_unknown_payment,
        )

        def factory():
            def run():
                frappe.cache.delete_value(_window_key(get_client_ip()))  # open the once-an-hour window
                acknowledge_unknown_payment("tr_4472unknown")

            return run

        self._both_4472(factory)

    def test_ambiguous_mollie_party_alert_money_path(self):
        from verenigingen.verenigingen_payments.mollie.domain.payment_classification import _alert_staff_once

        def factory():
            return lambda: _alert_staff_once(
                f"tr_amb4472{frappe.generate_hash(length=6)}", "member_id", "X", ["Member-A", "Member-B"]
            )

        self._both_4472(factory)

    def test_unbookable_sales_invoice_payment_alert_money_path(self):
        from verenigingen.verenigingen_payments.mollie.services.sales_invoice_payment_handler import (
            _report_unbookable,
        )

        def factory():
            return lambda: _report_unbookable(
                f"tr_inv4472{frappe.generate_hash(length=6)}", None, {"amount": None}, "no invoice"
            )

        self._both_4472(factory)

    def test_forward_refusal_alert_money_path(self):
        from verenigingen.verenigingen_payments.utils.mollie_idempotency_key import _report_forward_refusal

        def factory():
            return lambda: _report_forward_refusal(f"sub_4472{frappe.generate_hash(length=6)}", 12, "test")

        self._both_4472(factory)

    def test_sepa_system_notification_channel_inner_and_deliver_layers(self):
        from verenigingen.verenigingen_payments.utils.sepa_notification_manager import (
            NotificationChannel,
            SEPANotificationManager,
        )

        manager = SEPANotificationManager()
        user = frappe.get_all("User", filters={"name": ["like", "notify4472-%"]}, pluck="name")
        template = manager.templates["batch_success"]
        content = {"subject": f"s4472 {self.suffix_4472}", "message": "m"}

        def inner():
            return lambda: manager._create_system_notification(content, user, {})

        def deliver():
            return lambda: manager._deliver_notification(
                template, content, user, [NotificationChannel.SYSTEM_NOTIFICATION], {}, template.priority
            )

        self._both_4472(inner)
        self._both_4472(deliver)

    def test_expense_history_error_alert_volunteer_path(self):
        from verenigingen.services.volunteer.expense_history_batch_processor import (
            ExpenseHistoryBatchProcessor,
        )

        self._both_4472(lambda: lambda: ExpenseHistoryBatchProcessor()._notify_administrators_of_errors(2))

    def test_department_skip_alert_chapter_path(self):
        from verenigingen.utils.department_hierarchy import DepartmentHierarchyManager

        def factory():
            manager = DepartmentHierarchyManager()
            manager.skipped_departments = [
                {"company": manager.company, "department": f"Dept4472-{frappe.generate_hash(length=8)}"}
            ]
            return lambda: manager.alert_skipped_departments("ctx 4472")

        self._both_4472(factory)
