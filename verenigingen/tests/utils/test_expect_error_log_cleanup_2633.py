# -*- coding: utf-8 -*-
"""#2633: a test that provokes an Error Log row under ``expectErrorLog`` must not leave it behind.

``tabError Log`` is MyISAM, so the row survives the per-test rollback. The cleanup that
``expectErrorLog`` registers deletes only rows that (a) match the expected patterns and (b) were
created after THIS test started, and it runs after tearDown, i.e. after the automatic check has
seen them.

The inner case below is run through a real ``VereningingenTestCase`` lifecycle
(setUp -> body -> tearDown -> doCleanups); ``frappe.log_error`` is the real production write path.
"""

import os
import time
import unittest
from unittest.mock import patch

import frappe

from verenigingen.tests.utils.base import VereningingenTestCase
from verenigingen.tests.utils.error_log_guard import FAIL_ON_ERROR_LOG_ENV

EXPECTED = "ErrorLogLeak2633 expected"
UNEXPECTED = "ErrorLogLeak2633 unexpected"
OTHER_TITLE = "ErrorLogLeak2633 other title"


def _error_log_names_2633(title):
    return frappe.get_all("Error Log", filters={"method": title}, pluck="name")


def _run_inner_case_2633(body, tail=None):
    """Run ``body`` as a real VereningingenTestCase test; return the TestResult."""

    class Inner(VereningingenTestCase):
        def test_it(self):
            body(self)

        def tearDown(self):
            super().tearDown()
            if tail:
                tail(self)

    result = unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromTestCase(Inner).run(result)
    return result


class TestExpectErrorLogCleanup2633(VereningingenTestCase):
    def setUp(self):
        super().setUp()
        self.expectErrorLog(EXPECTED, UNEXPECTED)  # also removes what this file provokes

    def _preexisting_row(self):
        frappe.log_error(title=EXPECTED, message="written BEFORE the inner test started")
        time.sleep(0.02)
        return _error_log_names_2633(EXPECTED)  # includes the row just written

    def test_provoked_row_is_removed_and_preexisting_same_title_row_survives(self):
        before = self._preexisting_row()
        self.assertTrue(before)

        def body(case):
            case.expectErrorLog(EXPECTED)
            frappe.log_error(title=EXPECTED, message="provoked by the inner test")

        result = _run_inner_case_2633(body)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        # exactly the control row remains: the provoked one is gone, the older one is not
        self.assertEqual(set(_error_log_names_2633(EXPECTED)), set(before))

    def test_row_matched_only_by_its_body_is_removed(self):
        body_marker = "ErrorLogLeak2633 body-only marker"
        before = _error_log_names_2633(OTHER_TITLE)

        def body(case):
            case.expectErrorLog(body_marker)  # the pattern appears only in the message, not the title
            frappe.log_error(title=OTHER_TITLE, message=f"detail: {body_marker}")

        result = _run_inner_case_2633(body)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertEqual(set(_error_log_names_2633(OTHER_TITLE)), set(before))

    def test_unexpected_row_is_still_reported_by_the_guard_and_not_deleted(self):
        expected_before, unexpected_before = _error_log_names_2633(EXPECTED), _error_log_names_2633(UNEXPECTED)

        def body(case):
            case.expectErrorLog(EXPECTED)
            frappe.log_error(title=EXPECTED, message="expected")
            frappe.log_error(title=UNEXPECTED, message="not declared by the test")

        with patch.dict(os.environ, {FAIL_ON_ERROR_LOG_ENV: "1"}):
            result = _run_inner_case_2633(body)
        failing = "".join(msg for _, msg in result.errors + result.failures)
        self.assertIn(UNEXPECTED, failing)  # guard semantics unchanged
        self.assertNotIn(EXPECTED, failing)
        self.assertEqual(set(_error_log_names_2633(EXPECTED)), set(expected_before))
        # not declared -> not ours to delete: exactly one new row remains
        self.assertEqual(len(set(_error_log_names_2633(UNEXPECTED)) - set(unexpected_before)), 1)

    def test_row_is_still_visible_to_the_end_of_tearDown(self):
        seen = {}
        before = _error_log_names_2633(EXPECTED)

        def body(case):
            case.expectErrorLog(EXPECTED)
            frappe.log_error(title=EXPECTED, message="provoked")

        def tail(case):
            seen["new"] = len(set(_error_log_names_2633(EXPECTED)) - set(before))

        _run_inner_case_2633(body, tail)
        self.assertEqual(seen["new"], 1)  # deletion runs after tearDown, not before the guard
        self.assertEqual(set(_error_log_names_2633(EXPECTED)), set(before))
