"""#485: a swallowed failure in a test must not be logged through bare `frappe.logger()`.

`frappe.logger()` sits at ERROR under `bench run-tests` and writes only to rotating
files CI never uploads (see `verenigingen/tests/harness_logger.py`), so a test's
`except ...: frappe.logger().error(...)` leaves nothing in a red job log.

Two checks, one per failure mode:

* `ExceptHandlerLoggerRatchetTest` is a source ratchet over `verenigingen/tests/**`
  plus every `test_*.py` in the app. It is NOT covered by
  `test_harness_logger.HARNESS_FILES`, which is per file, opt-in and matches only
  argument-less calls anywhere in a file; nor by the teardown census, which counts
  `get_harness_logger` calls reachable from class teardown. This one is tree-wide and
  scoped to `except` handlers, the one place a logger call is the only record of a
  swallowed failure.
* `SwallowedFailureReachesStderrTest` drives a real test through its swallow path and
  reads stderr, because a source scan cannot show a message is actually visible.
"""

import ast
import contextlib
import io
import unittest
from pathlib import Path

import frappe

APP_PACKAGE = Path(frappe.get_app_path("verenigingen"))


def bare_logger_calls_in_except_handlers(source: str, filename: str = "<src>"):
    """Line numbers of `frappe.logger(...)` calls inside an `except` handler body."""
    found = set()
    for handler in ast.walk(ast.parse(source, filename=filename)):
        if not isinstance(handler, ast.ExceptHandler):
            continue
        for node in ast.walk(handler):
            func = getattr(node, "func", None)
            if (
                isinstance(node, ast.Call)
                and isinstance(func, ast.Attribute)
                and func.attr == "logger"
                and isinstance(func.value, ast.Name)
                and func.value.id == "frappe"
            ):
                found.add(node.lineno)
    return sorted(found)


def _all_test_files_for_485():
    files = set((APP_PACKAGE / "tests").rglob("*.py"))
    files |= set(APP_PACKAGE.rglob("test_*.py"))
    return sorted(files)


class ExceptHandlerLoggerRatchetTest(unittest.TestCase):
    def test_scanner_finds_a_bare_logger_in_an_except_handler(self):
        """Control: the scan sees the shape (and ignores the same call outside `except`)."""
        source = (
            "import frappe\n"
            "def f():\n"
            "    frappe.logger().info('progress')\n"
            "    try:\n"
            "        pass\n"
            "    except Exception as e:\n"
            "        frappe.logger('x').error(str(e))\n"
            "        frappe.logger().warning(str(e))\n"
        )
        self.assertEqual(bare_logger_calls_in_except_handlers(source), [7, 8])

    def test_no_bare_frappe_logger_inside_an_except_handler_under_tests(self):
        offenders = []
        for path in _all_test_files_for_485():
            if path == Path(__file__).resolve():
                continue  # carries the control source above as a string only
            for line in bare_logger_calls_in_except_handlers(path.read_text(), str(path)):
                offenders.append(f"{path.relative_to(APP_PACKAGE.parent)}:{line}")
        self.assertEqual(
            offenders,
            [],
            "`frappe.logger()` inside an `except` handler writes only to a log file CI never "
            "uploads (#485). Use `verenigingen.tests.harness_logger.get_harness_logger`:\n  "
            + "\n  ".join(offenders),
        )


class SwallowedFailureReachesStderrTest(unittest.TestCase):
    def test_chapter_assignment_helper_reports_the_exception_it_swallows(self):
        """Real flow: `_create_board_membership` in the chapter-assignment suite catches
        whatever its first step raises and returns None, so its `get_harness_logger` call
        is the only record. The carrier is that helper, called directly on an instance
        (no setUpClass fixtures needed). FAULT INJECTED: a chapter name that does not exist
        and carries a canary, so the real `frappe.get_doc("Chapter", ...)` raises
        DoesNotExist. The canary must reach stderr, not only logs/frappe.log.

        (Carrier changed from `test_approval_workflow_validation_errors` by #3711, which
        removed that test's swallow-all `except`.)
        """
        from verenigingen.tests.backend.comprehensive import test_chapter_assignment_comprehensive as module

        canary = f"canary-485-{frappe.generate_hash(length=8)}"
        carrier = module.TestChapterAssignmentComprehensive(
            "test_01_basic_assignment_no_existing_memberships"
        )
        captured = io.StringIO()
        with contextlib.redirect_stderr(captured):
            returned = carrier._create_board_membership("no-such-member", canary)

        self.assertIsNone(returned, "the helper must still swallow and return None")
        self.assertIn(canary, captured.getvalue())
