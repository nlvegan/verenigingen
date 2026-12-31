"""No code of the app may switch user in its own way (#4942, #4955).

``frappe.set_user`` replaces the session. If a request does that and puts back only the user, or
nothing, the session gets another token and the next action on the page fails. So a switch belongs
in ``with restoring_session_user():`` or in a function with ``@restores_session_user`` directly on it
(``utils/service_user.py``). The other places are listed here, each with the reason why it is safe.

This test only reads the source. It does not see a switch through ``getattr`` or in a Server Script,
nor whether a listed function got a new caller.
"""

import ast
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[2]
SHARED = "utils/service_user.py"

JOB = "a background job: no page is open. "
GUARD = "its `finally` closes restoring_session_user(); tested in test_session_kept_after_own_user_switch_4955"

# "file::function": (number of switches, reason)
ALLOWED = {
    "e_boekhouden/utils/security_helper.py::migration_context": (1, GUARD),
    "e_boekhouden/utils/security_helper.py::migration_transaction": (1, GUARD),
    "e_boekhouden/utils/security_helper.py::atomic_migration_operation": (1, GUARD),
    "e_boekhouden/utils/eboekhouden_improved_item_naming.py::migrate_existing_items": (
        1,
        "run by hand from the command line, once; no request or job calls it",
    ),
    "services/billing/bulk_invoice_generation_service.py::process_invoice_chunk": (
        1,
        JOB + "Queued by _process_parallel",
    ),
    "templates/pages/payment_success.py::get_context": (
        1,
        "only when the request has no user at all, so there is no session to keep",
    ),
    "verenigingen_payments/ing_checkout/utils/webhook_security.py::authenticate_webhook": (
        1,
        "its callers, handle_payment, handle_direct_debit and handle_mandate, have @restores_session_user",
    ),
    "verenigingen_payments/mollie/utils/webhook_security.py::authenticate_mollie_webhook": (
        1,
        "its callers, handle_payment_webhook and mollie_subscription_webhook, have @restores_session_user",
    ),
    "verenigingen_payments/ponto/api/webhook_handlers.py::import_transactions_job": (1, JOB + "Queued by the webhook"),
    "verenigingen_payments/ponto/api/webhook_handlers.py::process_executed_payment_job": (
        1,
        JOB + "Queued by the webhook",
    ),
}


def _is_called(node, name):
    node = node.func if isinstance(node, ast.Call) else node
    return getattr(node, "attr", getattr(node, "id", None)) == name


def _is_switch(node):
    if isinstance(node, ast.Attribute):
        if node.attr == "set_user":
            return True
        # session.user = ...
        return node.attr == "user" and isinstance(node.ctx, ast.Store) and _is_called(node.value, "session")
    return isinstance(node, ast.ImportFrom) and any(alias.name == "set_user" for alias in node.names)


def own_switches(source):
    """The function name and line of each switch outside the shared function."""
    found = []

    def visit(node, function, restored):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                visit(decorator, function, restored)
            # only the innermost decorator: above a security decorator it comes too late
            restored = bool(node.decorator_list) and _is_called(node.decorator_list[-1], "restores_session_user")
            for child in node.body:
                visit(child, node.name, restored)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            restored = restored or any(
                _is_called(item.context_expr, "restoring_session_user") for item in node.items
            )
        if _is_switch(node) and not restored:
            found.append((function, node.lineno))
        for child in ast.iter_child_nodes(node):
            visit(child, function, restored)

    visit(ast.parse(source), "<module>", False)
    return found


def _is_test(path):
    return "tests" in path.parts or path.name.startswith("test_")


class TestNoOwnUserSwitch4955(unittest.TestCase):
    def test_the_app_has_no_new_switch(self):
        lines, files = {}, 0
        for path in sorted(APP.rglob("*.py")):
            relative = path.relative_to(APP)
            if _is_test(relative) or relative.as_posix() == SHARED:
                continue
            files += 1
            for function, line in own_switches(path.read_text(encoding="utf-8")):
                lines.setdefault(f"{relative.as_posix()}::{function}", []).append(line)
        self.assertGreater(files, 500, "the scan must read the app")

        problems = [
            f"{place}, line {found}: use restoring_session_user / restores_session_user from {SHARED}"
            for place, found in lines.items()
            if len(found) > ALLOWED.get(place, (0,))[0]
        ]
        problems += [
            f"{place}: fewer switches than listed, change ALLOWED"
            for place, (count, _reason) in ALLOWED.items()
            if len(lines.get(place, [])) < count
        ]
        self.assertEqual(problems, [], "\n" + "\n".join(problems))

    def test_the_callers_that_the_list_names_restore_the_session(self):
        """The two functions that check a webhook leave the switch to their caller."""
        for name, expected in (
            ("authenticate_webhook", {"handle_payment", "handle_direct_debit", "handle_mandate"}),
            ("authenticate_mollie_webhook", {"handle_payment_webhook", "mollie_subscription_webhook"}),
        ):
            with self.subTest(function=name):
                self.assertEqual(self._callers(name), (expected, set()))

    def _callers(self, name):
        """(callers with the decorator, callers without), through helpers in the same file."""
        restored, plain = set(), set()
        for path in APP.rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if name not in source or _is_test(path.relative_to(APP)):
                continue
            functions = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef)]
            todo, seen = [name], set()
            while todo:
                called = todo.pop()
                for function in functions:
                    calls = (n for n in ast.walk(function) if isinstance(n, ast.Call))
                    if function.name in seen or not any(_is_called(call, called) for call in calls):
                        continue
                    seen.add(function.name)
                    if function.decorator_list and _is_called(function.decorator_list[-1], "restores_session_user"):
                        restored.add(function.name)
                    elif function.decorator_list or not function.name.startswith("_"):
                        plain.add(function.name)
                    else:
                        todo.append(function.name)
        return restored, plain

    def test_the_scan_sees_each_way_to_switch(self):
        for source in (
            "def f():\n    frappe.set_user('a')",
            "def f():\n    frappe.local.session.user = 'a'",
            "def f():\n    from frappe import set_user as other",
            "def f():\n    switch = frappe.set_user",
            "@restores_session_user\n@frappe.whitelist()\ndef f():\n    frappe.set_user('a')",
            "def f():\n    with restoring_session_user():\n        pass\n    frappe.set_user('a')",
            "def f():\n    with other():\n        frappe.set_user('a')",
            "with restoring_session_user():\n    def f():\n        frappe.set_user('a')",
        ):
            with self.subTest(source=source):
                self.assertEqual([function for function, _line in own_switches(source)], ["f"])

    def test_the_scan_accepts_the_shared_function(self):
        for source in (
            "def f():\n    with restoring_session_user():\n        frappe.set_user('a')",
            "@frappe.whitelist()\n@restores_session_user\ndef f():\n    frappe.set_user('a')",
            "def f():\n    return frappe.session.user",
            "def f():\n    doc.user = 'a'",
        ):
            with self.subTest(source=source):
                self.assertEqual(own_switches(source), [])
